"""
V74 + V79A: Ensemble Kalman Filter (EnKF) for ASMAE state estimation.

V79A changes:
  - Hₜ-aware update when operator.H_matrix is available
  - Proxy mean-level update when H_matrix is None (flagged as proxy)
  - Deterministic seeded RNG (SHA-256, never Python hash())
  - Ensemble-space projection (no dense NxN state covariance)
  - enkf_mode in result: "ht_per_pixel" | "proxy_mean_level"
"""

from __future__ import annotations

import copy
import logging
import math
import random
import sys
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple, Callable
import numpy as np

from ..config import (
    ENSEMBLE_SIZE_CERTIFICATION,
    ENSEMBLE_SIZE_LARGE_PLOT,
    ENSEMBLE_SIZE_OFFLINE,
    ENSEMBLE_SIZE_SHADOW,
    ENSEMBLE_SIZE_STANDARD,
    IDX_BARE_SOIL,
    IDX_LAI,
    IDX_ROOT_ZONE_WATER,
    IDX_STRUCTURE,
    IDX_VIGOR,
    LARGE_PLOT_MICROZONE_THRESHOLD,
    N_STATES,
    STATE_BOUNDS,
    STATE_NAMES,
)
from ..state.descriptors import STATE_DESCRIPTORS, AssimilationPolicy

logger = logging.getLogger(__name__)

# Bounded node/zone chunk size so temporary (batch, n_targets, n_ens) float64
# assimilation buffers remain strictly bounded even at 67k+ microzones.
ENKF_NODE_BATCH_SIZE: int = 8192


def select_ensemble_size(mode: str, n_microzones: int) -> int:
    """Select ensemble size based on mode and plot size."""
    if mode in ("training_export",):
        return ENSEMBLE_SIZE_OFFLINE
    if mode in ("certification", "calibration", "reference_comparison"):
        return ENSEMBLE_SIZE_CERTIFICATION
    if n_microzones > LARGE_PLOT_MICROZONE_THRESHOLD:
        return ENSEMBLE_SIZE_LARGE_PLOT
    if mode == "shadow":
        return ENSEMBLE_SIZE_SHADOW
    return ENSEMBLE_SIZE_STANDARD


def _weather_for_day(weather_daily_series: Optional[dict], day: str) -> dict:
    # Never borrow a later day's forcing for an earlier process interval.
    if not isinstance(weather_daily_series, dict):
        return {}
    direct = weather_daily_series.get(day)
    if isinstance(direct, dict):
        return direct
    for key, value in weather_daily_series.items():
        if str(key)[:10] == day and isinstance(value, dict):
            return value
    return {}


def _management_events_for_segment(
    management_events: List[Any],
    segment_start: datetime,
    segment_end: datetime,
    process_day: str,
) -> List[Any]:
    """Select each management event for at most one elapsed-time segment."""
    selected: List[Any] = []
    completed_day = segment_end.date() > segment_start.date()
    for event in management_events or []:
        if isinstance(event, dict):
            raw = str(event.get("timestamp") or event.get("date") or "")
        elif hasattr(event, "effective_start"):
            start_val = getattr(event, "effective_start")
            raw = start_val.isoformat() if hasattr(start_val, "isoformat") else str(start_val or "")
        elif hasattr(event, "timestamp") or hasattr(event, "time"):
            raw = str(getattr(event, "timestamp", None) or getattr(event, "time", None) or "")
        else:
            continue
        if not raw:
            continue
        if len(raw) <= 10:
            if completed_day and raw[:10] == process_day:
                selected.append(event)
            continue
        try:
            event_time = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if segment_start.tzinfo is not None and event_time.tzinfo is None:
                event_time = event_time.replace(tzinfo=segment_start.tzinfo)
            elif segment_start.tzinfo is None and event_time.tzinfo is not None:
                event_time = event_time.replace(tzinfo=None)
        except ValueError:
            continue
        if segment_start < event_time <= segment_end:
            selected.append(event)
    return selected


def _forecast_elapsed_interval(
    ensemble: Any,
    previous_time: Any,
    current_time: Any,
    priors: dict,
    crop_context: dict,
    rng: random.Random,
    scenes: list,
    weather_daily_series: Optional[dict],
    soil_context: dict,
    management_events: List[dict],
) -> Tuple[Any, List[Dict[str, Any]]]:
    # Split exact elapsed time at day boundaries so forcing stays as-of.
    if not isinstance(previous_time, datetime) or not isinstance(current_time, datetime):
        return ensemble, []
    if previous_time.tzinfo is None and current_time.tzinfo is not None:
        current_time = current_time.replace(tzinfo=None)
    elif previous_time.tzinfo is not None and current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=previous_time.tzinfo)
    if current_time <= previous_time:
        return ensemble, []

    is_ndarray = isinstance(ensemble, np.ndarray)
    current_mod_forecast = getattr(sys.modules.get(__name__), "forecast_step", None)
    forecast_unpatched = (
        forecast_step is _REAL_FORECAST_STEP
        and current_mod_forecast is _REAL_FORECAST_STEP
    )

    convert_dict_once = (not is_ndarray) and isinstance(ensemble, dict) and bool(ensemble) and forecast_unpatched
    dict_node_ids: Optional[List[str]] = None
    work_ensemble: Any = ensemble
    if convert_dict_once:
        dict_node_ids = list(ensemble)
        work_ensemble = np.asarray([ensemble[node] for node in dict_node_ids], dtype=float)

    cursor = previous_time
    segments: List[Dict[str, Any]] = []
    while cursor < current_time:
        next_day = datetime.combine(
            cursor.date() + timedelta(days=1),
            time.min,
            tzinfo=cursor.tzinfo,
        )
        segment_end = min(current_time, next_day)
        delta_days = (segment_end - cursor).total_seconds() / 86400.0
        if delta_days <= 0.0:
            break
        process_day = cursor.date().isoformat()
        weather_day = _weather_for_day(weather_daily_series, process_day)
        segment_events = _management_events_for_segment(
            management_events, cursor, segment_end, process_day,
        )
        work_ensemble = forecast_step(
            work_ensemble, priors, crop_context, rng,
            scenes=scenes,
            weather_day=weather_day,
            soil_context=soil_context,
            management_events=segment_events,
            process_day=process_day,
            delta_days=delta_days,
        )
        segments.append({
            'process_day': process_day,
            'delta_days': round(delta_days, 9),
            'weather_available': bool(weather_day),
            'management_event_count': len(segment_events),
        })
        cursor = segment_end

    if convert_dict_once and dict_node_ids is not None:
        if isinstance(work_ensemble, np.ndarray):
            return {
                node_id: work_ensemble[position].tolist()
                for position, node_id in enumerate(dict_node_ids)
            }, segments
        return work_ensemble, segments
    return work_ensemble, segments


def _scene_has_pixel_obs(scene) -> bool:
    """V79B: Check if scene has real per-pixel observation arrays.

    Returns True only when at least one per-pixel observation has valid,
    finite support. Sensor identity or array length alone is not evidence.
    """
    from ..observation.pixel_extraction import extract_pixel_observations
    pixel_obs = extract_pixel_observations(scene)
    for pix in pixel_obs.values():
        if (
            pix.is_per_pixel
            and pix.n_pixels > 1
            and pix.n_valid > 0
            and math.isfinite(float(pix.mean))
        ):
            return True
    return False


def run_enkf(
    scenes: list,
    operators: list,
    graph: Any,
    priors: dict,
    resolution_m: int,
    mode: str = "shadow",
    crop_context: Optional[dict] = None,
    rng: Optional[random.Random] = None,
    expected_resolution_m: Optional[int] = None,
    weather_daily_series: Optional[dict] = None,
    soil_context: Optional[dict] = None,
    management_events: Optional[List[dict]] = None,
    initial_posterior: Optional[Dict[str, Any]] = None,
    deadline_check: Optional[Callable[[], None]] = None,
) -> dict:
    """Run Ensemble Kalman Filter on the scene stack.

    Args:
        scenes: List of ASMAESceneRuntime objects.
        operators: List of ObservationOperatorRuntime objects.
        graph: MicrozoneGraph from V71.
        priors: Dict of layer priors from V73.
        resolution_m: Selected resolution.
        mode: ASMAE mode.
        crop_context: Crop context dict.
        rng: Seeded Random instance (V79A: deterministic).
        expected_resolution_m: V922 — if set, assert all operators match.

    Returns:
        Dict with raster_maps, uncertainty_maps, state_timeline,
        enkf_mode ("ht_per_pixel" | "proxy_mean_level"), etc.
    """
    # V922: Chain integrity assertion — operators must match resolution
    if expected_resolution_m is not None:
        from ..chain_integrity import assert_operators_match_resolution
        assert_operators_match_resolution(
            operators, expected_resolution_m, stage_name="EnKF",
        )

    if rng is None:
        from ..deterministic import make_rng
        rng = make_rng("enkf_run", str(expected_resolution_m or "default"), "v1")

    # Determine microzone count from graph
    if hasattr(graph, "node_count"):
        n_microzones = graph.node_count
    elif isinstance(graph, dict):
        n_microzones = graph.get("node_count", 100)
    else:
        n_microzones = 100

    n_ensemble = select_ensemble_size(mode, n_microzones)

    logger.info(
        "V74 EnKF: %d microzones, %d ensemble, mode=%s, resolution=%dm",
        n_microzones, n_ensemble, mode, resolution_m,
    )

    # ── Initialize ensemble ─────────────────────────────────────────
    node_ids = _get_node_ids(graph)
    ensemble, memory_blend_weight = initialize_ensemble(
        node_ids=node_ids,
        n_ensemble=n_ensemble,
        priors=priors,
        crop_context=crop_context or {},
        rng=rng,
        scenes=scenes,
        initial_posterior=initial_posterior,
        return_array=True,
    )

    # ── Track Hₜ usage ──────────────────────────────────────────────
    any_ht_used = False
    all_proxy = True
    any_per_pixel_obs = False  # V79B: track real per-pixel vs scalar mean
    update_counts = {
        "ht_per_pixel": 0,
        "ht_geometry_with_mean_observation": 0,
        "proxy_mean_level": 0,
        "ht_failed_proxy_fallback": 0,
        "ht_update_excluded": 0,
    }
    has_enkf_proxy_fallback = False

    # ── Process each scene (forecast → update) ──────────────────────
    state_timeline: List[Dict[str, Any]] = []
    update_reports: List[Dict[str, Any]] = []
    graph_regularization_reports: List[Dict[str, Any]] = []

    bound_pairs = sorted(
        _pair_scenes_operators(scenes, operators),
        key=lambda pair: str(getattr(pair[0], 'acquisition_time', '') or ''),
    )
    previous_scene_time = None
    for t, (scene, op) in enumerate(bound_pairs):
        scene_time = getattr(scene, "acquisition_time", None)
        # Forecast step: propagate state forward over exact daily intervals.
        ensemble, forecast_segments = _forecast_elapsed_interval(
            ensemble=ensemble,
            previous_time=previous_scene_time,
            current_time=scene_time,
            priors=priors,
            crop_context=crop_context or {},
            rng=rng,
            scenes=scenes,
            weather_daily_series=weather_daily_series,
            soil_context=soil_context or {},
            management_events=management_events or [],
        )
        delta_days = sum(segment['delta_days'] for segment in forecast_segments)
        previous_scene_time = scene_time or previous_scene_time

        # Check if operator has real H_matrix
        h_matrix = getattr(op, "H_matrix", None)
        has_real_ht = h_matrix is not None
        update_mode = "proxy_mean_level"
        scene_reports = []
        scene_has_pixel_obs = False

        if has_real_ht:
            try:
                # V79A: Real Hₜ-aware update (ensemble-space projection)
                if not isinstance(ensemble, np.ndarray):
                    ensemble = np.asarray([ensemble[nid] for nid in node_ids], dtype=float)
                ensemble, scene_reports = update_step_ht(
                    ensemble, scene, op, rng, deadline_check=deadline_check, node_ids=node_ids,
                )
                accepted_reports = [
                    rep for rep in scene_reports
                    if isinstance(rep, dict) and rep.get("update_applied") is True
                ]
                if accepted_reports:
                    any_ht_used = True
                    all_proxy = False
                    scene_has_pixel_obs = _scene_has_pixel_obs(scene)
                    if scene_has_pixel_obs:
                        update_mode = "ht_per_pixel"
                    else:
                        update_mode = "ht_geometry_with_mean_observation"
                else:
                    update_mode = "ht_update_excluded"
                    has_enkf_proxy_fallback = True
            except Exception as e:
                # A deadline/lease fence is not a recoverable observation
                # failure.  Let it terminate the obsolete or over-budget run
                # instead of spending the rest of the scene stack before the
                # next outer deadline check notices it.
                if (
                    getattr(e, "worker_lease_lost", False)
                    or "BUDGET OVERRUN" in str(e)
                ):
                    raise
                logger.warning("H_t update failed; scene excluded: %s", e)
                scene_reports = [{
                    "mode": "ht_update_excluded",
                    "update_applied": False,
                    "failure_reason": str(e),
                }]
                update_mode = "ht_update_excluded"
                has_enkf_proxy_fallback = True
        else:
            # Proxy mean-level update (V74 original)
            ensemble, scene_reports = update_step_proxy(
                ensemble, scene, op, rng, node_ids=node_ids,
            )
            update_mode = "proxy_mean_level"

        # Unsupported or failed *individual* features are fail-closed and
        # remain in the evidence ledger, but they are not a proxy fallback.
        # Demote full EnKF credit only when a proxy update was actually
        # applied (or when the whole scene had no accepted H_t update above).
        if any(
            isinstance(rep, dict)
            and rep.get("update_applied") is True
            and "proxy" in str(rep.get("mode", ""))
            for rep in scene_reports
        ):
            has_enkf_proxy_fallback = True

        accepted_target_states = sorted({
            state
            for report in scene_reports
            if isinstance(report, dict) and report.get("update_applied") is True
            for state in (report.get("accepted_target_states") if report.get("accepted_target_states") is not None else report.get("target_states", []))
            if state in STATE_NAMES and state not in report.get("excluded_target_states", [])
        })
        if accepted_target_states:
            from ..graph.spatial_regularization import apply_ensemble_graph_regularization
            ensemble, graph_report = apply_ensemble_graph_regularization(
                ensemble, graph, accepted_target_states,
                deadline_check=deadline_check,
            )
            graph_report["scene_id"] = getattr(scene, "scene_id", f"scene_{t}")
            graph_regularization_reports.append(graph_report)

        # Check deadline between scene iterations
        if deadline_check is not None:
            deadline_check()

        # Clamp to physical bounds
        ensemble = clamp_ensemble(ensemble)

        # V79B: Check if scene had real per-pixel observations
        if has_real_ht and scene_has_pixel_obs and update_mode == "ht_per_pixel":
            any_per_pixel_obs = True

        # Increment count
        update_counts[update_mode] += 1

        # Record timeline
        snapshot = compute_ensemble_statistics(ensemble, node_ids)
        snapshot['elapsed_days_since_previous_scene'] = round(delta_days, 6)
        snapshot['forecast_segments'] = forecast_segments
        snapshot["scene_id"] = getattr(scene, "scene_id", f"scene_{t}")
        snapshot["update_mode"] = update_mode
        state_timeline.append(snapshot)

        # Add to overall update reports
        scene_runtime = scene.get("runtime", scene) if isinstance(scene, dict) else scene
        source_reality = str(getattr(scene_runtime, "source_reality", "unknown") or "unknown")
        real_provider_product = bool(getattr(scene_runtime, "real_provider_product", False))
        for rep in scene_reports:
            rep["scene_id"] = snapshot["scene_id"]
            rep["timestamp"] = str(getattr(scene, "acquisition_time", None) or getattr(getattr(scene, "runtime", None), "acquisition_time", ""))
            rep["source_reality"] = source_reality
            rep["real_provider_product"] = real_provider_product
            rep["production_observation"] = bool(
                rep.get("update_applied") is True
                and rep.get("evidence_kind") == "direct_observation"
                and real_provider_product
                and source_reality in {"real_raster", "real_provider_raster", "provider_observation"}
            )
            update_reports.append(rep)

    # ── Final state ─────────────────────────────────────────────────
    final_stats = compute_ensemble_statistics(ensemble, node_ids)

    # Determine overall EnKF mode
    if any_ht_used and any_per_pixel_obs and not all_proxy:
        enkf_mode = "ht_per_pixel"
    elif any_ht_used and not all_proxy:
        enkf_mode = "ht_geometry_with_mean_observation"
    else:
        enkf_mode = "proxy_mean_level"

    full_enkf_credit_allowed = (enkf_mode == "ht_per_pixel") and not has_enkf_proxy_fallback

    result = {
        "raster_maps": final_stats.get("means", {}),
        "uncertainty_maps": final_stats.get("sigmas", {}),
        "state_timeline": state_timeline,
        "ensemble_size": n_ensemble,
        "n_scenes_processed": len(state_timeline),
        "resolution_m": resolution_m,
        "enkf_mode": enkf_mode,
        "status": "success",
        "memory_blend_weight": memory_blend_weight,
        "enkf_update_mode_counts": update_counts,
        "has_enkf_proxy_fallback": has_enkf_proxy_fallback,
        "full_enkf_credit_allowed": full_enkf_credit_allowed,
        "update_report": update_reports,
        "graph_regularization_report": graph_regularization_reports,
        "graph_regularization_applied": any(
            report.get("applied") is True for report in graph_regularization_reports
        ),
        "process_model_inputs": {
            "weather": bool(weather_daily_series),
            "soil": bool(soil_context),
            "management": bool(management_events),
            "crop": bool(crop_context),
            "crop_mixture": bool(
                (crop_context or {}).get("crop_group_posterior")
            ),
            "crop_mixture_known_mass": (
                (crop_context or {}).get("crop_mixture_known_mass", 0.0)
            ),
            "crop_posterior_hash": (
                (crop_context or {}).get("crop_posterior_hash")
            ),
        },
        "initialization_proof": {
            "mode": "resilient_plot_posterior" if initial_posterior else "coarse_priors",
            "states": {
                state: {
                    "status": (initial_posterior or {}).get(state, {}).get("status"),
                    "support": (initial_posterior or {}).get(state, {}).get("support", []),
                }
                for state in STATE_NAMES
                if isinstance((initial_posterior or {}).get(state), dict)
                and isinstance((initial_posterior or {}).get(state, {}).get("mean"), (int, float))
            },
        },
    }

    logger.info(
        "V74 EnKF complete: %d scenes, mode=%s, enkf_mode=%s",
        len(state_timeline), mode, enkf_mode,
    )

    return result


# ── Learning Memory Blending & Observations ─────────────────────────────────

def has_observation_in_stack(scenes: List[Any], state_name: str) -> bool:
    state_to_obs = {
        "vigor": ["ndvi", "evi", "savi", "nbr", "vigor"],
        "lai": ["ndvi", "evi", "lai"],
        "chlorophyll": ["ndre", "reip", "chlorophyll"],
        "canopy_water": ["ndmi", "canopy_water"],
        "root_zone_water": ["ndwi", "sar_vv", "sar_vh", "root_zone_water"],
        "surface_wetness_event": ["ndwi", "sar_vv", "sar_ratio", "surface_wetness_event"],
        "structure": ["sar_vh", "sar_ratio", "structure"],
        "bare_soil_fraction": ["savi", "bsi", "nbr", "bare_soil_fraction"],
        "salinity_stress": ["ndsi", "salinity_stress"],
        "thermal_stress": ["cwsi", "thermal_stress"],
        "biotic_confounder_risk": ["biotic_anomaly", "biotic_confounder_risk"],
        "phenology_progress": ["phenology_index", "crop_stage", "phenology_progress"],
        "stress_memory": ["stress_memory_index", "stress_memory"],
    }
    obs_types = state_to_obs.get(state_name, [state_name])
    from ..observation.pixel_extraction import extract_pixel_observations

    for scene in (scenes or []):
        observations = extract_pixel_observations(scene)
        for obs_type in obs_types:
            observation = observations.get(obs_type)
            if (
                observation is not None
                and observation.n_valid > 0
                and math.isfinite(float(observation.mean))
            ):
                return True
    return False

def blend_learning_memory(
    ensemble: Any,
    priors: dict,
    crop_context: dict,
    scenes: Optional[List[Any]] = None,
) -> Tuple[Any, float]:
    """Blends the plot learning memory prior into the ensemble states."""
    lm_prior = priors.get("learning_memory", {})
    if not lm_prior or not lm_prior.get("usable_as_prior") or lm_prior.get("status") != "available":
        return ensemble, 0.0

    mdata = lm_prior.get("memory_data", {})
    if not mdata:
        return ensemble, 0.0

    status = mdata.get("memory_status", "candidate")
    status_caps = {
        "candidate": 0.10,
        "provisional": 0.20,
        "validated": 0.30,
        "certified_plot_memory": 0.50,
        "revoked": 0.0
    }
    cap = status_caps.get(status, 0.0)
    if cap <= 0.0:
        return ensemble, 0.0

    # Allowed V87 memory variables and their state mappings
    MEMORY_TO_STATE_MAP = {
        "canopy_water_response": "canopy_water",
        "salinity_persistence": "salinity_stress",
        "root_zone_water_tendency": "root_zone_water",
        "phenology_timing_offset": "phenology_progress",
        "recurring_stress_zone": "stress_memory",
    }

    is_ndarray = isinstance(ensemble, np.ndarray)
    max_blend_used = 0.0

    for mem_var, state_name in MEMORY_TO_STATE_MAP.items():
        var_data = mdata.get("variables", {}).get(mem_var)
        if not var_data:
            continue

        val = var_data.get("value")
        trust = var_data.get("trust", 0.0)
        confidence = var_data.get("confidence", 0.0)
        ev_count = var_data.get("evidence_count", 0)

        if val is None:
            continue

        try:
            state_idx = STATE_NAMES.index(state_name)
        except ValueError:
            continue

        evidence_factor = min(1.0, ev_count / 5.0)
        variable_factor = 1.0

        blend_weight = min(
            cap,
            trust * confidence * evidence_factor * variable_factor
        )

        # Real-time observations must always dominate after update.
        # Scale down prior weight to <= 0.1 if an active observation is present.
        if scenes and has_observation_in_stack(scenes, state_name):
            blend_weight = min(blend_weight, 0.1)

        # Keep track of max blend weight used for diagnostics
        max_blend_used = max(max_blend_used, blend_weight)

        if blend_weight > 0.0:
            if is_ndarray:
                if ensemble.size > 0:
                    ensemble[:, :, state_idx] = (
                        blend_weight * float(val)
                        + (1.0 - blend_weight) * ensemble[:, :, state_idx]
                    )
            else:
                for nid in ensemble:
                    for m in range(len(ensemble[nid])):
                        ensemble[nid][m][state_idx] = (
                            blend_weight * val
                            + (1.0 - blend_weight) * ensemble[nid][m][state_idx]
                        )

    # Geometry memory must be resolved before graph construction, never here.
    return ensemble, max_blend_used


# ── Ensemble Initialization ─────────────────────────────────────────────────


def initialize_ensemble(
    node_ids: List[str],
    n_ensemble: int,
    priors: dict,
    crop_context: dict,
    rng: random.Random,
    scenes: Optional[List[Any]] = None,
    initial_posterior: Optional[Dict[str, Any]] = None,
    return_array: bool = False,
) -> Tuple[Any, float]:
    """Initialize ensemble members for each microzone.

    Uses deterministic seeded RNG for reproducibility.
    """
    l2_prior = priors.get("layer2", {})
    growth_pos = l2_prior.get("growth_position", 0.5) if isinstance(l2_prior, dict) and l2_prior.get("usable_as_prior") else 0.5

    mixture_bounds = (
        crop_context.get("crop_mixture_bounds", {})
        if isinstance(crop_context, dict) else {}
    )
    mids = []
    lows = []
    highs = []
    spreads = []
    for name in STATE_NAMES:
        lo, hi = STATE_BOUNDS[name]
        mid = (lo + hi) / 2.0
        if name == "vigor":
            mid = 0.3 + 0.4 * growth_pos
        elif name == "lai":
            bounds = mixture_bounds.get("lai_bounds")
            if (
                isinstance(bounds, (list, tuple)) and len(bounds) == 2
                and all(isinstance(value, (int, float)) for value in bounds)
            ):
                mid = float(bounds[0]) + (float(bounds[1]) - float(bounds[0])) * growth_pos
            else:
                mid = 0.5 + 4.0 * growth_pos
        elif name == "chlorophyll":
            bounds = mixture_bounds.get("chlorophyll_bounds")
            if (
                isinstance(bounds, (list, tuple)) and len(bounds) == 2
                and all(isinstance(value, (int, float)) for value in bounds)
            ):
                mid = float(bounds[0]) + (float(bounds[1]) - float(bounds[0])) * growth_pos
            else:
                mid = 10 + 40 * growth_pos
        elif name == "bare_soil_fraction":
            mid = max(0.0, 0.8 - 0.7 * growth_pos)
        elif name == "phenology_progress":
            mid = growth_pos
        lows.append(float(lo))
        highs.append(float(hi))
        mids.append(float(mid))
        spreads.append(float(hi - lo) * 0.1)

    # One seed draw preserves deterministic orchestration while NumPy performs
    # the millions of independent Gaussian samples in native code.
    generator = np.random.default_rng(rng.getrandbits(128))
    shape = (len(node_ids), n_ensemble, N_STATES)
    values = generator.standard_normal(shape)
    values *= np.asarray(spreads, dtype=float)[None, None, :]
    values += np.asarray(mids, dtype=float)[None, None, :]
    np.clip(
        values,
        np.asarray(lows, dtype=float)[None, None, :],
        np.asarray(highs, dtype=float)[None, None, :],
        out=values,
    )
    for state_index, state_name in enumerate(STATE_NAMES):
        posterior = (initial_posterior or {}).get(state_name, {})
        if not isinstance(posterior, dict):
            continue
        mean = posterior.get("mean")
        sigma = posterior.get("sigma")
        if not isinstance(mean, (int, float)):
            continue
        if not isinstance(sigma, (int, float)) or sigma <= 0.0:
            sigma = (STATE_BOUNDS[state_name][1] - STATE_BOUNDS[state_name][0]) * 0.05
        lo, hi = STATE_BOUNDS[state_name]
        values[:, :, state_index] = np.clip(
            generator.normal(float(mean), float(sigma), size=shape[:2]),
            lo,
            hi,
        )

    if return_array:
        values, memory_blend_weight = blend_learning_memory(
            values, priors, crop_context, scenes=scenes,
        )
        return values, memory_blend_weight

    ensemble: Dict[str, List[List[float]]] = {
        node_id: values[position].tolist()
        for position, node_id in enumerate(node_ids)
    }

    # Blend plot learning memory prior
    ensemble, memory_blend_weight = blend_learning_memory(
        ensemble, priors, crop_context, scenes=scenes,
    )

    return ensemble, memory_blend_weight


def _sample_initial_state(
    growth_position: float,
    crop_context: dict,
    rng: random.Random,
) -> List[float]:
    """Sample one ensemble member's initial state with seeded RNG."""
    state = [0.0] * N_STATES
    mixture_bounds = (
        crop_context.get("crop_mixture_bounds", {})
        if isinstance(crop_context, dict) else {}
    )

    for i, name in enumerate(STATE_NAMES):
        lo, hi = STATE_BOUNDS[name]
        mid = (lo + hi) / 2.0

        if name == "vigor":
            mid = 0.3 + 0.4 * growth_position
        elif name == "lai":
            bounds = mixture_bounds.get("lai_bounds")
            if (
                isinstance(bounds, (list, tuple))
                and len(bounds) == 2
                and all(isinstance(value, (int, float)) for value in bounds)
            ):
                mid = float(bounds[0]) + (
                    float(bounds[1]) - float(bounds[0])
                ) * growth_position
            else:
                mid = 0.5 + 4.0 * growth_position
        elif name == "chlorophyll":
            bounds = mixture_bounds.get("chlorophyll_bounds")
            if (
                isinstance(bounds, (list, tuple))
                and len(bounds) == 2
                and all(isinstance(value, (int, float)) for value in bounds)
            ):
                mid = float(bounds[0]) + (
                    float(bounds[1]) - float(bounds[0])
                ) * growth_position
            else:
                mid = 10 + 40 * growth_position
        elif name == "bare_soil_fraction":
            mid = max(0.0, 0.8 - 0.7 * growth_position)
        elif name == "phenology_progress":
            mid = growth_position

        spread = (hi - lo) * 0.1
        val = mid + rng.gauss(0, spread)
        state[i] = max(lo, min(hi, val))

    return state


# ── Forecast Step ────────────────────────────────────────────────────────────


def _forecast_step_array(
    values_ndarray: np.ndarray,
    priors: dict,
    crop_context: dict,
    rng: random.Random,
    scenes: Optional[List[Any]] = None,
    weather_day: Optional[dict] = None,
    soil_context: Optional[dict] = None,
    management_events: Optional[List[dict]] = None,
    process_day: Optional[str] = None,
    delta_days: float = 1.0,
    per_node_rng_seeds: Optional[Sequence[int]] = None,
) -> np.ndarray:
    """Array-native forecast propagation over shape (n_nodes, n_ensemble, N_STATES)."""
    weather_day = weather_day or {}
    soil_context = soil_context or {}
    management_events = management_events or []
    delta_days = max(0.0, float(delta_days))
    values = np.array(values_ndarray, dtype=np.float64, copy=True)
    if delta_days <= 0.0 or values.size == 0:
        return values
    sqrt_delta_days = math.sqrt(delta_days)

    def number(mapping: Any, aliases: Tuple[str, ...]) -> Optional[float]:
        if not isinstance(mapping, dict):
            return None
        queue = [mapping]
        wanted = {alias.lower() for alias in aliases}
        while queue:
            current = queue.pop(0)
            for key, value in current.items():
                if str(key).lower() in wanted:
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        return float(value)
                    if isinstance(value, dict):
                        for scalar_key in ("value", "mean", "estimate", "current"):
                            scalar = value.get(scalar_key)
                            if isinstance(scalar, (int, float)) and not isinstance(scalar, bool):
                                return float(scalar)
                if isinstance(value, dict):
                    queue.append(value)
        return None

    rain = number(weather_day, ("precipitation_mm", "precipitation", "rainfall_mm", "rain"))
    et0 = number(weather_day, ("et0_mm", "et0", "evapotranspiration"))
    temp_max = number(weather_day, ("temp_max_c", "temp_max", "temperature_max", "tmax"))
    temp_mean = number(weather_day, ("temp_mean_c", "temp_mean", "temperature_mean", "tmean"))
    humidity = number(weather_day, ("humidity_mean_pct", "humidity", "relative_humidity", "rh"))
    radiation = number(weather_day, ("solar_radiation_mj_m2", "solar_radiation", "radiation"))
    irrigation = 0.0
    fertilization = 0.0
    for event in management_events or []:
        if hasattr(event, "forcing_type") or (hasattr(event, "event_type") and hasattr(event, "quantity")):
            status = getattr(event, "execution_status", getattr(event, "status", None))
            if status is not None:
                status_str = str(getattr(status, "value", status)).upper()
                if "CONFIRMED" not in status_str and "OBSERVED" not in status_str:
                    continue  # Ignore unconfirmed planned actions during physical transition
            start_dt = getattr(event, "effective_start", getattr(event, "timestamp", None))
            event_day = str(start_dt.isoformat() if hasattr(start_dt, "isoformat") else (start_dt or ""))[:10]
            if process_day and event_day and event_day != process_day:
                continue
            etype = str(getattr(event, "forcing_type", getattr(event, "event_type", ""))).lower()
            qty = float(event.quantity or 0.0)
            unit = str(getattr(event, "units", getattr(event, "unit", "mm")) or "mm").lower()
            if unit in ("m3_ha", "m3/ha"):
                qty_mm = qty * 0.1
            elif unit in ("l", "liters", "litre", "litres"):
                area_m2 = number(soil_context, ("area_m2", "plot_area_m2")) or 10000.0
                qty_mm = qty / area_m2
            else:
                qty_mm = qty

            if "irrig" in etype or "water" in etype:
                irrigation += qty_mm
            elif "fert" in etype or "nutrient" in etype:
                fertilization += qty

        elif isinstance(event, dict):
            status = event.get("status")
            if status:
                status_str = str(getattr(status, "value", status)).upper()
                if (
                    "CONFIRMED" not in status_str
                    and "OBSERVED" not in status_str
                    and status_str not in ("OK", "APPLIED", "EXECUTED")
                ):
                    continue  # Ignore unconfirmed planned actions
            event_day = str(event.get("date") or event.get("timestamp") or "")[:10]
            if process_day and event_day and event_day != process_day:
                continue
            event_type = str(event.get("type") or event.get("event_type") or "").lower()
            if "irrig" in event_type:
                unit = str(event.get("unit") or "mm").lower()
                amt = number(event, ("amount_mm", "water_mm", "irrigation_mm", "amount", "quantity")) or 0.0
                if unit in ("m3_ha", "m3/ha"):
                    amt *= 0.1
                elif unit in ("l", "liters", "litre", "litres"):
                    area_m2 = number(soil_context, ("area_m2", "plot_area_m2")) or 10000.0
                    amt /= area_m2
                irrigation += amt
            if "fert" in event_type or "nutrient" in event_type:
                fertilization += number(event, ("amount_kg_ha", "nitrogen_kg_ha", "amount", "quantity")) or 0.0

    field_capacity = number(soil_context, ("field_capacity", "theta_fc"))
    wilting_point = number(soil_context, ("wilting_point", "theta_wp"))
    rooting_depth = number(soil_context, ("rooting_depth_m", "root_depth_m", "rooting_depth"))
    drainage_fraction = number(soil_context, ("drainage_fraction", "drainage_coefficient"))
    runoff_fraction = number(soil_context, ("runoff_fraction", "runoff_coefficient"))
    soil_salinity = number(soil_context, ("electrical_conductivity", "salinity", "ec_ds_m"))
    crop_coefficient = number(crop_context, ("crop_coefficient", "kc")) or 1.0
    optimal_temperature = number(crop_context, ("t_opt", "optimal_temperature")) or 25.0
    maximum_temperature = max(number(crop_context, ("t_max", "maximum_temperature")) or 40.0, optimal_temperature + 1.0)
    base_temperature = number(crop_context, ("t_base", "base_temperature")) or 5.0

    has_water_drivers = isinstance(rain, (int, float)) and isinstance(et0, (int, float))

    def _prior_float(val: Any) -> Optional[float]:
        if isinstance(val, bool) or val is None:
            return None
        try:
            out = float(val)
            return out if math.isfinite(out) else None
        except (TypeError, ValueError):
            return None

    priors_map = priors if isinstance(priors, dict) else {}
    l2_prior = priors_map.get("layer2") if isinstance(priors_map.get("layer2"), dict) else {}
    l3_prior = priors_map.get("layer3") if isinstance(priors_map.get("layer3"), dict) else {}
    l4_prior = priors_map.get("layer4") if isinstance(priors_map.get("layer4"), dict) else {}
    l5_prior = priors_map.get("layer5") if isinstance(priors_map.get("layer5"), dict) else {}
    l7_prior = priors_map.get("layer7") if isinstance(priors_map.get("layer7"), dict) else {}

    l3_et0 = _prior_float(l3_prior.get("et0")) if l3_prior.get("usable_as_prior") else None
    et0_eff = float(et0) if isinstance(et0, (int, float)) else (float(l3_et0) if l3_et0 is not None else 0.0)
    if l3_et0 is not None and not isinstance(et0, (int, float)):
        has_water_drivers = True

    effective_rain = float(rain or 0.0) * (1.0 - max(0.0, min(1.0, runoff_fraction or 0.0)))
    atmospheric_demand = crop_coefficient * et0_eff

    l2_growth_pos = _prior_float(l2_prior.get("growth_position")) if l2_prior.get("usable_as_prior") else None
    l2_expected_vigor = _prior_float(l2_prior.get("expected_vigor")) if l2_prior.get("usable_as_prior") else None
    l2_expected_lai = _prior_float(l2_prior.get("expected_lai")) if l2_prior.get("usable_as_prior") else None
    l2_stage = str(l2_prior.get("phenology_stage") or "").lower() if l2_prior.get("usable_as_prior") else ""
    l3_water_lim = _prior_float(l3_prior.get("water_limitation_probability")) if l3_prior.get("usable_as_prior") else None
    l7_unc_scale = _prior_float(l7_prior.get("forecast_uncertainty")) if l7_prior.get("usable_as_prior") else None
    shock_unc_mult = max(1.0, min(1.35, float(l7_unc_scale))) if l7_unc_scale is not None else 1.0
    is_clim_proj = str(weather_day.get("source_role") or "") == "causal_doy_climatology_projection"

    # Physical soil hydrology parameters: Delta theta_v = flux_mm / root_depth_mm
    root_depth_mm = max(100.0, (rooting_depth or 0.4) * 1000.0)
    theta_fc_val = field_capacity or 0.35
    theta_wp_val = wilting_point or 0.12
    theta_sat_val = number(soil_context, ("saturation", "theta_sat")) or (theta_fc_val + 0.10)
    theta_sat_val = min(1.0, max(theta_fc_val + 0.02, theta_sat_val))

    # Volumetric water content increments
    delta_theta_rain = (effective_rain * delta_days) / root_depth_mm
    delta_theta_irrig = irrigation / root_depth_mm

    # FAO-56 Transpiration reduction (Ks factor)
    p_depletion = 0.5
    theta_p = theta_fc_val - p_depletion * (theta_fc_val - theta_wp_val)
    paw_range = max(1e-4, theta_p - theta_wp_val)

    # Relative available water balance metrics for salinity and stress memory
    daily_water_balance = (
        effective_rain - atmospheric_demand
        if (rain is not None or et0 is not None) else 0.0
    )
    paw_capacity_mm = root_depth_mm * max(theta_fc_val - theta_wp_val, 0.05)
    storage_mm = max(25.0, paw_capacity_mm)
    normalized_daily_water_delta = daily_water_balance / storage_mm

    missing_driver_scale = (1.0 if has_water_drivers else 1.8) * shock_unc_mult

    node_generators: Optional[List[np.random.Generator]] = None
    if per_node_rng_seeds is not None:
        if len(per_node_rng_seeds) != values.shape[0]:
            raise ValueError("per_node_rng_seeds length must equal n_nodes")
        node_generators = [np.random.default_rng(int(s)) for s in per_node_rng_seeds]

    def _centered_normal(gen: Any, sigma_val: float, shp: Tuple[int, int]) -> Any:
        if sigma_val <= 0.0:
            return np.zeros(shp, dtype=float)
        if node_generators is not None:
            draws = np.empty(shp, dtype=float)
            for node_idx, n_gen in enumerate(node_generators):
                draws[node_idx, :] = n_gen.normal(0.0, sigma_val, shp[1])
        else:
            draws = gen.normal(0.0, sigma_val, shp)
        if shp[1] > 1:
            draws = draws - np.mean(draws, axis=1, keepdims=True)
            draws = draws * math.sqrt(shp[1] / float(shp[1] - 1))
        return draws

    generator = np.random.default_rng(rng.getrandbits(128))
    member_shape = values.shape[:2]
    for i, name in enumerate(STATE_NAMES):
        lo, hi = STATE_BOUNDS[name]
        current = values[:, :, i]
        if name == "surface_wetness_event":
            wetting = effective_rain * delta_days + irrigation
            if is_clim_proj and irrigation <= 0.0:
                # Expected daily climatological rainfall is mean drizzle, not a discrete storm pulse
                rain_pulse = min(0.30, max(0.0, wetting / 45.0)) if wetting > 0.0 else 0.0
            else:
                rain_pulse = min(1.0, max(0.0, wetting / 20.0)) if wetting > 0.0 else 0.0
            updated = current * (0.65 ** delta_days) + rain_pulse + _centered_normal(
                generator, 0.04 * missing_driver_scale * sqrt_delta_days, member_shape,
            )
        elif name == "root_zone_water":
            # Actual ET based on FAO-56 moisture stress factor Ks
            ks_factor = np.clip((current - theta_wp_val) / paw_range, 0.0, 1.0)
            actual_et_mm = atmospheric_demand * ks_factor * delta_days
            delta_theta_et = actual_et_mm / root_depth_mm

            # Gravity drainage strictly occurs above Field Capacity theta_FC
            excess_water = np.maximum(0.0, current - theta_fc_val)
            drainage_coeff = max(0.0, min(1.0, drainage_fraction if drainage_fraction is not None else 0.5))
            drainage_rate = excess_water * drainage_coeff * delta_days

            l3_rzw_prior = _prior_float(l3_prior.get("root_zone_water_prior")) if l3_prior.get("usable_as_prior") else None
            rzw_nudge = 0.04 * min(5.0, delta_days) * (l3_rzw_prior - current) if l3_rzw_prior is not None else 0.0

            updated = (
                current
                + delta_theta_rain
                + delta_theta_irrig
                - delta_theta_et
                - drainage_rate
                + rzw_nudge
                + _centered_normal(generator, 0.01 * missing_driver_scale * sqrt_delta_days, member_shape)
            )
            # Clip to physical soil bounds [theta_wp * 0.5, theta_sat]
            updated = np.clip(updated, max(0.01, theta_wp_val * 0.5), theta_sat_val)
        elif name == "canopy_water":
            rzw_cur = values[:, :, IDX_ROOT_ZONE_WATER]
            vigor_cur = values[:, :, IDX_VIGOR]
            ks_factor = np.clip((rzw_cur - theta_wp_val) / paw_range, 0.0, 1.0)
            actual_et_mm = atmospheric_demand * ks_factor * delta_days
            delta_theta_et = actual_et_mm / root_depth_mm
            water_impulse = delta_theta_rain + delta_theta_irrig - delta_theta_et
            # Biophysical equilibrium tracks canopy greenness and soil water availability
            cw_eq = np.clip(0.12 + 0.50 * vigor_cur * (0.40 + 0.60 * ks_factor), 0.05, 0.90)
            relax = 0.92 ** delta_days
            updated = (
                current * relax
                + (1.0 - relax) * cw_eq
                + 0.45 * water_impulse
                + _centered_normal(generator, 0.015 * missing_driver_scale * sqrt_delta_days, member_shape)
            )
        elif name == "thermal_stress":
            heat = max(0.0, min(1.0, (float(temp_max) - optimal_temperature) / (maximum_temperature - optimal_temperature))) if isinstance(temp_max, (int, float)) else current
            decay = 0.8 ** delta_days
            updated = decay * current + (1.0 - decay) * heat + _centered_normal(
                generator, 0.02 * (1.0 if temp_max is not None else 1.8) * sqrt_delta_days, member_shape,
            )
        elif name == "phenology_progress" and (temp_mean is not None or l2_growth_pos is not None):
            degree_day_progress = (
                max(0.0, temp_mean - base_temperature) / 1800.0
                if temp_mean is not None else 0.0
            )
            l2_nudge = (
                0.08 * min(5.0, delta_days) * (l2_growth_pos - current)
                if l2_growth_pos is not None else 0.0
            )
            updated = current + degree_day_progress * delta_days + l2_nudge + _centered_normal(
                generator, 0.005 * sqrt_delta_days, member_shape,
            )
        elif name == "biotic_confounder_risk" and humidity is not None and temp_mean is not None:
            humidity_pressure = max(0.0, min(1.0, (humidity - 60.0) / 35.0))
            temperature_pressure = max(0.0, 1.0 - abs(temp_mean - 24.0) / 16.0)
            l5_suit = _prior_float(l5_prior.get("weather_disease_suitability"))
            pressure = max(humidity_pressure * temperature_pressure, float(l5_suit or 0.0))
            decay = 0.85 ** delta_days
            updated = decay * current + (1.0 - decay) * pressure
        elif name == "salinity_stress" and soil_salinity is not None:
            baseline = max(0.0, min(1.0, soil_salinity / 8.0))
            leaching = max(0.0, daily_water_balance * delta_days + irrigation) / max(storage_mm, 1.0)
            decay = 0.9 ** delta_days
            updated = decay * current + (1.0 - decay) * max(0.0, baseline - leaching)
        elif name == "chlorophyll" and fertilization > 0.0:
            updated = current + min(3.0, fertilization / 20.0) + _centered_normal(
                generator, 0.5 * sqrt_delta_days, member_shape,
            )
        elif name == "vigor" and (radiation is not None or l3_water_lim is not None):
            radiation_factor = max(0.0, min(1.0, radiation / 25.0)) if radiation is not None else 0.52
            water_lim_val = float(l3_water_lim) if l3_water_lim is not None else 0.35
            ks_growth = max(0.0, 1.0 - water_lim_val)
            # Differential physiological growth/senescence forcing with carrying-capacity headroom
            headroom = np.maximum(0.05, 1.0 - np.clip(current / 0.92, 0.0, 1.0))
            l3_growth_delta = (
                delta_days * (0.0024 * ks_growth * radiation_factor * headroom - 0.003 * max(0.0, water_lim_val - 0.65))
                if l3_water_lim is not None else 0.0
            )
            net_rad_delta = (
                delta_days * (0.0065 * radiation_factor * headroom - 0.008 * max(0.0, -normalized_daily_water_delta))
                if radiation is not None else 0.0
            )
            sigma_v = (0.015 if l3_water_lim is not None else 0.028) * missing_driver_scale
            updated = current + net_rad_delta + l3_growth_delta + _centered_normal(
                generator, sigma_v * sqrt_delta_days, member_shape,
            )
        elif name == "lai" and l3_water_lim is not None:
            water_lim_val = float(l3_water_lim)
            headroom_lai = np.maximum(0.05, 1.0 - np.clip(current / 5.5, 0.0, 1.0))
            l3_lai_delta = delta_days * (0.0055 * max(0.0, 0.5 - water_lim_val) * headroom_lai - 0.0075 * max(0.0, water_lim_val - 0.7))
            updated = current + l3_lai_delta + _centered_normal(
                generator, (hi - lo) * 0.013 * missing_driver_scale * sqrt_delta_days, member_shape,
            )
        elif name == "structure":
            lai_cur = values[:, :, IDX_LAI]
            vigor_cur = values[:, :, IDX_VIGOR]
            struct_eq = np.clip(
                0.22 + 0.45 * np.minimum(1.0, np.maximum(0.0, lai_cur) / 5.0) + 0.15 * np.clip(vigor_cur, 0.0, 1.0),
                0.15, 0.88,
            )
            relax_s = 0.985 ** delta_days
            updated = current * relax_s + (1.0 - relax_s) * struct_eq + _centered_normal(
                generator, (hi - lo) * 0.010 * missing_driver_scale * sqrt_delta_days, member_shape,
            )
        elif name == "stress_memory":
            heat_signal = max(0.0, min(1.0, (float(temp_max) - optimal_temperature) / (maximum_temperature - optimal_temperature))) if temp_max is not None else 0.0
            water_signal = max(0.0, -normalized_daily_water_delta * 5.0, float(l3_water_lim or 0.0))
            decay = 0.97 ** delta_days
            updated = decay * current + (1.0 - decay) * max(heat_signal, water_signal)
        else:
            sigma_q = (hi - lo) * 0.016 * missing_driver_scale
            updated = current + _centered_normal(
                generator, sigma_q * sqrt_delta_days, member_shape,
            )
        values[:, :, i] = np.clip(updated, lo, hi)

    return values


def forecast_step(
    ensemble: Any,
    priors: dict,
    crop_context: dict,
    rng: random.Random,
    scenes: Optional[List[Any]] = None,
    weather_day: Optional[dict] = None,
    soil_context: Optional[dict] = None,
    management_events: Optional[List[dict]] = None,
    process_day: Optional[str] = None,
    delta_days: float = 1.0,
    per_node_rng_seeds: Optional[Sequence[int]] = None,
) -> Any:
    """Forecast with weather, soil, irrigation, crop, and management drivers."""
    delta_days = max(0.0, float(delta_days))
    if delta_days <= 0.0:
        return ensemble

    if isinstance(ensemble, np.ndarray):
        return _forecast_step_array(
            ensemble, priors, crop_context, rng,
            scenes=scenes,
            weather_day=weather_day,
            soil_context=soil_context,
            management_events=management_events,
            process_day=process_day,
            delta_days=delta_days,
            per_node_rng_seeds=per_node_rng_seeds,
        )

    if not ensemble:
        return {}

    node_ids = list(ensemble)
    values = np.asarray([ensemble[node] for node in node_ids], dtype=float)
    updated = _forecast_step_array(
        values, priors, crop_context, rng,
        scenes=scenes,
        weather_day=weather_day,
        soil_context=soil_context,
        management_events=management_events,
        process_day=process_day,
        delta_days=delta_days,
        per_node_rng_seeds=per_node_rng_seeds,
    )
    return {
        node_id: updated[position].tolist()
        for position, node_id in enumerate(node_ids)
    }


_REAL_FORECAST_STEP = forecast_step


# ── Update Step: Hₜ-Aware (V79A) ────────────────────────────────────────────


def _state_variance_summary(
    ensemble: Any,
    state_indices: List[int],
) -> Dict[str, float]:
    """Return average within-node ensemble variance for named states, isolating
    epistemic uncertainty from between-node spatial heterogeneity."""
    result: Dict[str, float] = {}
    if ensemble is None or len(ensemble) == 0:
        return result
    import numpy as np

    if isinstance(ensemble, np.ndarray):
        values = ensemble
    elif isinstance(ensemble, dict):
        values = np.asarray(list(ensemble.values()), dtype=float)
    else:
        values = np.asarray(ensemble, dtype=float)
    if values.ndim != 3 or values.shape[1] == 0:
        return result
    for state_index in state_indices:
        if state_index < 0 or state_index >= values.shape[2]:
            continue
        state_name = STATE_NAMES[state_index] if state_index < len(STATE_NAMES) else f"state_{state_index}"
        result[state_name] = float(np.mean(np.var(values[:, :, state_index], axis=1)))
    return result


def _state_mean_summary(
    ensemble: Any,
    state_indices: List[int],
) -> Dict[str, float]:
    """Return average within-node ensemble mean for named states."""
    result: Dict[str, float] = {}
    if ensemble is None or len(ensemble) == 0:
        return result
    import numpy as np

    if isinstance(ensemble, np.ndarray):
        values = ensemble
    elif isinstance(ensemble, dict):
        values = np.asarray(list(ensemble.values()), dtype=float)
    else:
        values = np.asarray(ensemble, dtype=float)
    if values.ndim != 3 or values.shape[1] == 0:
        return result
    for state_index in state_indices:
        if state_index < 0 or state_index >= values.shape[2]:
            continue
        state_name = STATE_NAMES[state_index] if state_index < len(STATE_NAMES) else f"state_{state_index}"
        result[state_name] = float(np.mean(values[:, :, state_index]))
    return result


def _legacy_order_dependent_update_step_ht(
    ensemble: Dict[str, List[List[float]]],
    scene: Any,
    operator: Any,
    rng: random.Random,
) -> Tuple[Dict[str, List[List[float]]], List[Dict[str, Any]]]:
    """V79B: Hₜ-aware EnKF update with real per-pixel observations.

    Uses per-pixel observation vectors (not scalar means):
      y_obs = real pixel observation vector from scene bands
      y_pred = H_t @ h(X_f) (projected ensemble predictions)
      Update via ensemble-space inversion (no dense NxN covariance)
    """
    from ..observation.s2_forward_model import predict_observation
    from ..observation.s1_sar_model import predict_sar_observation
    from ..observation.observation_noise import compute_observation_noise
    from ..observation.index_state_mapping import (
        INDEX_STATE_REGISTRY, validate_forbidden_state_update,
    )
    from ..observation.pixel_extraction import extract_pixel_observations

    # V79B: Extract per-pixel observations
    pixel_obs = extract_pixel_observations(scene)
    if not pixel_obs:
        return ensemble, []

    h_matrix = operator.H_matrix
    node_ids = list(ensemble.keys())
    n_nodes = len(node_ids)
    reports = []

    for obs_name, pix_obs in pixel_obs.items():
        mapping = INDEX_STATE_REGISTRY.get(obs_name)
        if mapping is None:
            continue
        target_indices = [
            state_index for state_index in mapping.target_state_indices
            if 0 <= state_index < len(STATE_NAMES)
            and not validate_forbidden_state_update(obs_name, state_index)
        ]
        target_states = [STATE_NAMES[state_index] for state_index in target_indices]

        sigma_obs = compute_observation_noise(
            obs_name,
            crop_stage=str(getattr(scene, "crop_stage", "") or ""),
            cloud_fraction=float(getattr(scene, "cloud_fraction", 0.0) or 0.0),
            valid_support_fraction=float(getattr(scene, "valid_fraction", 1.0) or 0.0),
            registration_uncertainty_m=float(getattr(scene, "registration_uncertainty_m", 0.0) or 0.0),
            temporal_aggregation_days=float(getattr(scene, "temporal_aggregation_days", 1.0) or 1.0),
        )
        r_var = sigma_obs * sigma_obs

        n_ens = len(next(iter(ensemble.values()), []))
        if n_ens == 0:
            continue

        # Compute predicted obs per member per microzone
        h_pred = []
        for nid in node_ids:
            members = ensemble[nid]
            preds = []
            for member in members:
                if mapping.sensor == "S1":
                    pred = predict_sar_observation(obs_name, member)
                else:
                    pred = predict_observation(obs_name, member)
                if pred is None:
                    preds = []
                    break
                preds.append(pred)
            if not preds:
                break
            h_pred.append(preds)

        if len(h_pred) != len(node_ids):
            reports.append({
                "obs_name": obs_name,
                "sensor": mapping.sensor,
                "mode": "excluded_missing_forward_model",
                "update_applied": False,
                "target_states": target_states,
                "failure_reason": "missing_forward_model",
            })
            continue

        try:
            import numpy as np
            h_pred_array = np.array(h_pred)  # (n_nodes, n_ens)

            if hasattr(h_matrix, 'shape') and h_matrix.shape[1] == n_nodes:
                # Project: (n_pixels, n_nodes) @ (n_nodes, n_ens) = (n_pixels, n_ens)
                y_pred_pixel = h_matrix @ h_pred_array  # (n_pixels, n_ens)

                n_pixels_ht = y_pred_pixel.shape[0]

                # V79B: Use real per-pixel observation vector
                if pix_obs.is_per_pixel and pix_obs.n_pixels == n_pixels_ht:
                    y_obs_pixel = np.array(pix_obs.values[:n_pixels_ht])
                    valid_mask = np.array(pix_obs.valid_mask[:n_pixels_ht])
                elif pix_obs.is_per_pixel and pix_obs.n_pixels > 1:
                    # Resample pixel obs to match Hₜ pixel count
                    import math
                    stride = max(1, pix_obs.n_pixels // n_pixels_ht)
                    y_obs_pixel = np.array(pix_obs.values[::stride][:n_pixels_ht])
                    valid_mask = np.array(pix_obs.valid_mask[::stride][:n_pixels_ht])
                    # Pad if short
                    if len(y_obs_pixel) < n_pixels_ht:
                        pad = n_pixels_ht - len(y_obs_pixel)
                        y_obs_pixel = np.concatenate([y_obs_pixel, np.full(pad, pix_obs.mean)])
                        valid_mask = np.concatenate([valid_mask, np.zeros(pad, dtype=bool)])
                else:
                    # Scalar fallback — not true per-pixel
                    y_obs_pixel = np.full(n_pixels_ht, pix_obs.mean)
                    valid_mask = np.ones(n_pixels_ht, dtype=bool)

                # Apply valid mask
                valid_idx = np.where(valid_mask)[0]
                if len(valid_idx) == 0:
                    reports.append({
                        "obs_name": obs_name,
                        "sensor": mapping.sensor,
                        "mode": "excluded_no_valid_pixels",
                        "update_applied": False,
                        "target_states": target_states,
                        "failure_reason": "no_valid_pixels",
                    })
                    continue

                y_obs_valid = y_obs_pixel[valid_idx]
                y_pred_valid = y_pred_pixel[valid_idx]  # (n_valid, n_ens)

                # Ensemble mean of predicted pixel obs
                y_pred_mean = np.mean(y_pred_valid, axis=1)  # (n_valid,)

                # Innovation in pixel space
                innovation_pixel = y_obs_valid - y_pred_mean  # (n_valid,)

                # Anomalies in observation space
                Y_anomaly = y_pred_valid - y_pred_mean[:, None]  # (n_valid, n_ens)

                # Ensemble-space covariance:
                # C = Y^T Y / (N-1) + R*I  (n_ens x n_ens)
                C = Y_anomaly.T @ Y_anomaly / max(n_ens - 1, 1)
                C += r_var * np.eye(n_ens)

                try:
                    C_inv = np.linalg.inv(C)
                except np.linalg.LinAlgError:
                    reports.append({
                        "obs_name": obs_name,
                        "sensor": mapping.sensor,
                        "mode": "excluded_singular_observation_covariance",
                        "update_applied": False,
                        "target_states": target_states,
                        "failure_reason": "singular_observation_covariance",
                    })
                    continue

                # Innovation projected into ensemble space
                innov_ens = Y_anomaly.T @ innovation_pixel / max(n_ens - 1, 1)

                # Update coefficients
                alpha = C_inv @ innov_ens  # (n_ens,)
                prior_variance = _state_variance_summary(ensemble, target_indices)

                # Update each microzone's ensemble
                for ni, nid in enumerate(node_ids):
                    members = ensemble[nid]
                    state_mean = [sum(m[s] for m in members) / n_ens for s in range(N_STATES)]

                    for j, member in enumerate(members):
                        for s_idx in range(N_STATES):
                            if validate_forbidden_state_update(obs_name, s_idx):
                                continue
                            if s_idx not in mapping.target_state_indices:
                                continue

                            update = 0.0
                            for k in range(n_ens):
                                other_anomaly = members[k][s_idx] - state_mean[s_idx]
                                update += alpha[k] * other_anomaly
                            update /= max(n_ens - 1, 1)

                            member[s_idx] += update + rng.gauss(0, sigma_obs * 0.1)

                posterior_variance = _state_variance_summary(ensemble, target_indices)
                information_gain = {
                    state: max(0.0, prior - posterior_variance.get(state, prior))
                    for state, prior in prior_variance.items()
                }
                information_gain_fraction = {
                    state: (gain / prior if prior > 1e-12 else 0.0)
                    for state, gain in information_gain.items()
                    for prior in [prior_variance[state]]
                }

                reports.append({
                    "obs_name": obs_name,
                    "sensor": mapping.sensor,
                    "obs_mean": float(pix_obs.mean),
                    "pred_mean": float(np.mean(y_pred_valid)) if len(valid_idx) > 0 else float(pix_obs.mean),
                    "innovation_mean": float(np.mean(innovation_pixel)) if len(valid_idx) > 0 else 0.0,
                    "n_pixels": int(len(valid_idx)),
                    "sigma_obs": float(sigma_obs),
                    "mode": "ht_per_pixel" if pix_obs.is_per_pixel else "ht_geometry_with_mean_observation",
                    "update_applied": True,
                    "target_states": target_states,
                    "evidence_kind": "direct_observation" if pix_obs.is_per_pixel else "indirect_observation",
                    "prior_variance": prior_variance,
                    "posterior_variance": posterior_variance,
                    "information_gain": information_gain,
                    "information_gain_fraction": information_gain_fraction,
                    "kalman_gain_summary": {
                        "kind": "ensemble_space_update_coefficient",
                        "l2_norm": float(np.linalg.norm(alpha)),
                    },
                })
                continue

        except (ImportError, Exception) as e:
            logger.debug("H_t projection failed for %s; observation excluded: %s", obs_name, e)

        # Fallback: proxy mean-level update
        reports.append({
            "obs_name": obs_name,
            "sensor": mapping.sensor,
            "obs_mean": float(pix_obs.mean),
            "pred_mean": None,
            "innovation_mean": None,
            "n_pixels": 0,
            "sigma_obs": float(sigma_obs),
            "mode": "excluded_ht_projection_failure",
            "update_applied": False,
            "target_states": target_states,
            "failure_reason": "ht_projection_failure",
        })

    return ensemble, reports


# ── Update Step: Proxy Mean-Level (Original V74) ─────────────────────────────


def _etkf_target_update(
    ensemble: Dict[str, List[List[float]]],
    node_ids: List[str],
    target_indices: List[int],
    predicted_observations: Any,
    observed_values: Any,
    observation_variance: float,
) -> Dict[str, List[List[float]]]:
    import numpy as np

    n_ensemble = len(next(iter(ensemble.values()), []))
    if n_ensemble < 2 or not target_indices:
        return ensemble
    state_rows = []
    bindings = []
    for node_id in node_ids:
        members = ensemble[node_id]
        for state_index in target_indices:
            state_rows.append([float(member[state_index]) for member in members])
            bindings.append((node_id, state_index))
    forecast = np.asarray(state_rows, dtype=float)
    forecast_mean = np.mean(forecast, axis=1)
    state_anomalies = forecast - forecast_mean[:, None]

    y_forecast = np.asarray(predicted_observations, dtype=float)
    y_observed = np.asarray(observed_values, dtype=float)
    y_mean = np.mean(y_forecast, axis=1)
    y_anomalies = y_forecast - y_mean[:, None]
    innovation = y_observed - y_mean
    inverse_r = 1.0 / max(float(observation_variance), 1e-12)

    ensemble_system = (
        (n_ensemble - 1) * np.eye(n_ensemble)
        + inverse_r * (y_anomalies.T @ y_anomalies)
    )
    eigenvalues, eigenvectors = np.linalg.eigh(ensemble_system)
    eigenvalues = np.maximum(eigenvalues, 1e-12)
    inverse_system = (
        eigenvectors @ np.diag(1.0 / eigenvalues) @ eigenvectors.T
    )
    mean_weights = inverse_system @ (
        inverse_r * y_anomalies.T @ innovation
    )
    analysis_mean = forecast_mean + state_anomalies @ mean_weights
    transform = (
        eigenvectors
        @ np.diag(np.sqrt((n_ensemble - 1) / eigenvalues))
        @ eigenvectors.T
    )
    analysis = analysis_mean[:, None] + state_anomalies @ transform

    # Commit only after the complete analysis has been calculated from the
    # frozen forecast. No member can influence a later member's anomalies.
    for row, (node_id, state_index) in enumerate(bindings):
        for member_index in range(n_ensemble):
            ensemble[node_id][member_index][state_index] = float(
                analysis[row, member_index]
            )
    return ensemble


def _batch_scalar_etkf_target_update(
    ensemble: Any,
    node_ids: List[str],
    target_indices: List[int],
    predicted_observations: Any,
    observed_values: Any,
    observation_variance: float,
    node_positions: Any,
    batch_size: Optional[int] = None,
) -> Any:
    """Apply independent scalar ETKF updates without per-zone eigensolves.

    The local H_t contract collapses correlated pixels to one weighted scalar
    observation per microzone.  For that rank-one observation, the ETKF
    transform has a closed form: only the ensemble-anomaly direction parallel
    to the predicted observation is contracted.  Batching that exact transform
    avoids thousands of identical-size ``eigh`` calls on large plots while
    preserving the result of :func:`_etkf_target_update` for every zone.

    When ``positions.size > batch_size`` (default ``ENKF_NODE_BATCH_SIZE``),
    zones are processed in bounded slices so temporary ``(B, n_targets, n_ens)``
    arrays remain strictly bounded in memory.
    """
    import numpy as np

    positions = np.asarray(node_positions, dtype=int).reshape(-1)
    is_array = isinstance(ensemble, np.ndarray)
    if is_array:
        n_ensemble = ensemble.shape[1]
    else:
        n_ensemble = len(next(iter(ensemble.values()), []))
    if n_ensemble < 2 or not target_indices or positions.size == 0:
        return ensemble

    predicted = np.asarray(predicted_observations, dtype=float)
    observed = np.asarray(observed_values, dtype=float).reshape(-1)
    if predicted.shape != (positions.size, n_ensemble):
        raise ValueError("batched_scalar_etkf_prediction_shape_mismatch")
    if observed.shape != (positions.size,):
        raise ValueError("batched_scalar_etkf_observation_shape_mismatch")

    effective_batch = ENKF_NODE_BATCH_SIZE if batch_size is None else max(1, int(batch_size))
    inverse_r = 1.0 / max(float(observation_variance), 1e-12)

    # Guard against hypothetical duplicate node_positions across chunks while
    # avoiding any full-ensemble copy on normal unique/sorted active_positions.
    source_ensemble: Any = ensemble
    if positions.size > effective_batch:
        strictly_increasing = bool(np.all(positions[1:] > positions[:-1]))
        if not strictly_increasing and np.unique(positions).size != positions.size:
            source_ensemble = ensemble.copy() if is_array else copy.deepcopy(ensemble)

    for chunk_start in range(0, positions.size, effective_batch):
        chunk_end = min(chunk_start + effective_batch, positions.size)
        pos_chunk = positions[chunk_start:chunk_end]
        pred_chunk = predicted[chunk_start:chunk_end]
        obs_chunk = observed[chunk_start:chunk_end]

        if is_array:
            forecast = source_ensemble[pos_chunk][:, :, target_indices].transpose(0, 2, 1)
        else:
            forecast = np.asarray(
                [
                    [
                        [
                            float(source_ensemble[node_ids[position]][member][state_index])
                            for member in range(n_ensemble)
                        ]
                        for state_index in target_indices
                    ]
                    for position in pos_chunk
                ],
                dtype=float,
            )
        forecast_mean = np.mean(forecast, axis=2)
        state_anomalies = forecast - forecast_mean[:, :, None]
        predicted_mean = np.mean(pred_chunk, axis=1)
        observation_anomalies = pred_chunk - predicted_mean[:, None]
        innovation = obs_chunk - predicted_mean

        anomaly_energy = np.einsum(
            "zn,zn->z", observation_anomalies, observation_anomalies,
        )
        cross_anomaly = np.einsum(
            "ztn,zn->zt", state_anomalies, observation_anomalies,
        )
        denominator = (n_ensemble - 1) + inverse_r * anomaly_energy
        analysis_mean = forecast_mean + (
            cross_anomaly
            * (inverse_r * innovation / denominator)[:, None]
        )

        contraction = np.sqrt((n_ensemble - 1) / denominator)
        projection_scale = np.zeros_like(anomaly_energy)
        nonzero = anomaly_energy > 1e-15
        projection_scale[nonzero] = (
            contraction[nonzero] - 1.0
        ) / anomaly_energy[nonzero]
        analysis_anomalies = state_anomalies + (
            projection_scale[:, None, None]
            * cross_anomaly[:, :, None]
            * observation_anomalies[:, None, :]
        )
        analysis = analysis_mean[:, :, None] + analysis_anomalies

        # Publish only after the chunk analysis has been calculated from the
        # frozen forecast, retaining ensemble-member order equivariance.
        if is_array:
            analysis_t = analysis.transpose(0, 2, 1)
            for t_off, s_idx in enumerate(target_indices):
                ensemble[pos_chunk, :, s_idx] = analysis_t[:, :, t_off]
        else:
            for zone_offset, position in enumerate(pos_chunk):
                node_id = node_ids[int(position)]
                for target_offset, state_index in enumerate(target_indices):
                    for member_index in range(n_ensemble):
                        ensemble[node_id][member_index][state_index] = float(
                            analysis[zone_offset, target_offset, member_index]
                        )
    return ensemble


def _predict_observation_array_core(
    observation_name: str,
    values: np.ndarray,
    sensor: str,
):
    indices = {name: index for index, name in enumerate(STATE_NAMES)}
    name = str(observation_name or "").lower()
    sensor_name = str(sensor or "").upper()

    if sensor_name == "S1":
        surface_wetness = values[..., indices["surface_wetness_event"]]
        root_zone_water = values[..., indices["root_zone_water"]]
        structure = values[..., indices["structure"]]
        bare_soil = values[..., indices["bare_soil_fraction"]]
        if name == "sar_vv":
            has_req = np.isfinite(surface_wetness) | np.isfinite(root_zone_water)
            struct_val = np.where(np.isfinite(structure), structure, 0.4)
            sw_val = np.where(np.isfinite(surface_wetness), surface_wetness, 0.1)
            rzw_val = np.where(np.isfinite(root_zone_water), root_zone_water, 0.2)
            bare_val = np.where(np.isfinite(bare_soil), bare_soil, 0.3)
            prediction = np.where(
                has_req,
                0.35 * struct_val
                + 0.25 * sw_val
                + 0.2 * rzw_val
                + 0.1 * bare_val
                + 0.05,
                np.nan,
            )
        elif name == "sar_vh":
            prediction = 0.6 * structure + 0.2 * surface_wetness + 0.1
        elif name == "sar_ratio":
            prediction = 0.65 * structure + 0.10 * surface_wetness + 0.05
        elif name == "delta_sar":
            prediction = 0.5 * surface_wetness + 0.3 * bare_soil
        else:
            return None
        return np.clip(prediction, 0.0, 1.0)

    vigor = values[..., indices["vigor"]]
    lai = values[..., indices["lai"]]
    chlorophyll = values[..., indices["chlorophyll"]]
    canopy_water = values[..., indices["canopy_water"]]
    root_zone_water = values[..., indices["root_zone_water"]]
    surface_wetness = values[..., indices["surface_wetness_event"]]
    bare_soil = values[..., indices["bare_soil_fraction"]]
    if name == "ndvi":
        prediction = (
            0.7 * vigor + 0.2 * np.minimum(lai / 5.0, 1.0)
            - 0.3 * bare_soil + 0.1
        )
    elif name == "evi":
        prediction = (
            0.35 * vigor + 0.15 * np.minimum(lai / 6.0, 1.0)
            - 0.20 * bare_soil + 0.05
        )
    elif name == "ndre":
        prediction = (
            0.30 * np.minimum(chlorophyll / 60.0, 1.0)
            + 0.15 * np.minimum(lai / 5.0, 1.0)
            - 0.15 * bare_soil + 0.05
        )
    elif name == "ndmi":
        cw_eff = np.where(np.isfinite(canopy_water), canopy_water, root_zone_water)
        lai_norm = np.where(np.isfinite(lai), np.minimum(lai / 5.0, 1.0), 0.5)
        prediction = 0.6 * cw_eff + 0.2 * lai_norm + 0.05
    elif name == "ndwi":
        prediction = (
            -0.65 * vigor - 0.20 * bare_soil + 0.6 * surface_wetness - 0.05
        )
    elif name == "bsi":
        prediction = 0.6 * bare_soil - 0.3 * vigor
    elif name == "ndsi":
        salinity = values[..., indices["salinity_stress"]]
        prediction = 0.55 * salinity + 0.35 * bare_soil - 0.20 * vigor
    elif name == "cwsi":
        pred_ndvi = np.clip(
            0.7 * vigor + 0.2 * np.minimum(lai / 5.0, 1.0)
            - 0.3 * bare_soil + 0.1,
            -1.0,
            1.0,
        )
        pred_ndmi = np.clip(
            0.6 * canopy_water + 0.2 * np.minimum(lai / 5.0, 1.0) + 0.05,
            -1.0,
            1.0,
        )
        denom = np.maximum(pred_ndvi, 0.05)
        prediction = 1.0 - (pred_ndmi + 0.2) / denom
        return np.clip(prediction, 0.0, 1.0)
    elif name == "phenology_index":
        pheno = values[..., indices["phenology_progress"]]
        pheno_finite = np.isfinite(pheno)
        pheno_clamped = np.clip(np.where(pheno_finite, pheno, 0.0), 0.0, 1.0)
        sin_pheno = np.sin(math.pi * pheno_clamped)
        pheno_signal = 0.25 * pheno_clamped + 0.15 * sin_pheno
        chl_norm = np.where(
            np.isfinite(chlorophyll),
            np.minimum(chlorophyll / 60.0, 1.0),
            np.minimum(1.0, 1.2 * sin_pheno),
        )
        lai_norm = np.where(
            np.isfinite(lai),
            np.minimum(lai / 5.0, 1.0),
            np.minimum(1.0, sin_pheno),
        )
        bare_norm = np.where(
            np.isfinite(bare_soil),
            bare_soil,
            np.maximum(0.0, 1.0 - lai_norm),
        )
        ndre_base = 0.30 * chl_norm + 0.15 * lai_norm - 0.15 * bare_norm + 0.05
        prediction = np.where(
            pheno_finite,
            0.60 * ndre_base + 0.40 * (pheno_signal + 0.05),
            np.nan,
        )
    elif name == "stress_memory_index":
        memory = values[..., indices["stress_memory"]]
        salinity = values[..., indices["salinity_stress"]]
        sal_val = np.where(np.isfinite(salinity), salinity, 0.0)
        prediction = 0.65 * memory + 0.35 * sal_val
        return np.clip(prediction, 0.0, 1.0)
    elif name == "biotic_anomaly":
        biotic = values[..., indices["biotic_confounder_risk"]]
        prediction = 0.75 * biotic - 0.25 * vigor
        return np.clip(prediction, 0.0, 1.0)
    else:
        return None
    return np.clip(prediction, -1.0, 1.0)


def _predict_observation_array(
    observation_name: str,
    states: Any,
    sensor: str,
    batch_size: Optional[int] = None,
):
    """Evaluate the scalar forward-model equations over a state cube.

    ``states`` has shape ``(..., N_STATES)``.  This is deliberately kept in
    this assimilation module so the hot path does not perform a Python call
    for every zone/member pair.  The equations and clipping are identical to
    the authoritative S1/S2 scalar forward models, evaluated in bounded chunks
    along axis 0 when ``n_nodes > ENKF_NODE_BATCH_SIZE``.
    """
    import numpy as np

    values = np.asarray(states, dtype=float)
    if values.ndim < 2 or values.shape[-1] < N_STATES:
        raise ValueError("forward_model_state_cube_shape_mismatch")

    effective_batch = ENKF_NODE_BATCH_SIZE if batch_size is None else max(1, int(batch_size))
    if values.shape[0] <= effective_batch:
        return _predict_observation_array_core(observation_name, values, sensor)

    first_chunk = _predict_observation_array_core(
        observation_name, values[:effective_batch], sensor,
    )
    if first_chunk is None:
        return None
    output = np.empty(values.shape[:-1], dtype=float)
    output[:effective_batch] = first_chunk
    for chunk_start in range(effective_batch, values.shape[0], effective_batch):
        chunk_end = min(chunk_start + effective_batch, values.shape[0])
        output[chunk_start:chunk_end] = _predict_observation_array_core(
            observation_name, values[chunk_start:chunk_end], sensor,
        )
    return output


def update_step_ht(
    ensemble: Any,
    scene: Any,
    operator: Any,
    rng: random.Random,
    deadline_check: Optional[Callable[[], None]] = None,
    node_ids: Optional[List[str]] = None,
) -> Tuple[Any, List[Dict[str, Any]]]:
    import numpy as np

    from ..observation.index_state_mapping import (
        INDEX_STATE_REGISTRY, validate_forbidden_state_update,
    )
    from ..observation.observation_noise import compute_observation_noise
    from ..observation.pixel_extraction import extract_pixel_observations

    if str(getattr(operator, 'scene_id', '')) != str(getattr(scene, 'scene_id', '')):
        raise ValueError('scene_operator_identity_mismatch')
    scene_support = str(getattr(scene, 'valid_support_hash', '') or '')
    if not scene_support or scene_support != str(getattr(operator, 'valid_support_hash', '') or ''):
        raise ValueError('scene_operator_support_mismatch')
    h_matrix = getattr(operator, 'H_matrix', None)
    if h_matrix is None:
        raise ValueError('missing_h_matrix')

    observations = extract_pixel_observations(scene)
    is_ndarray = isinstance(ensemble, np.ndarray)
    if is_ndarray:
        state_cube = ensemble
        n_nodes = state_cube.shape[0]
        n_ensemble = state_cube.shape[1]
        if node_ids is None:
            node_ids = getattr(operator, 'node_ids', None) or [f"mz_{i}" for i in range(n_nodes)]
    else:
        if node_ids is None:
            node_ids = list(ensemble.keys())
        n_nodes = len(node_ids)
        n_ensemble = len(next(iter(ensemble.values()), []))
        state_cube = np.asarray(
            [ensemble[node_id] for node_id in node_ids], dtype=float,
        )
    reports: List[Dict[str, Any]] = []
    cached_valid_indices = None
    cached_local_support_t = None
    cached_support_sums = None
    cached_active_positions = None
    cached_active_sums = None
    for obs_name in sorted(observations):
        if deadline_check is not None:
            deadline_check()
        pixel_observation = observations[obs_name]
        mapping = INDEX_STATE_REGISTRY.get(obs_name)
        if mapping is None:
            continue
        from ..state.descriptors import STATE_DESCRIPTORS, AssimilationPolicy
        target_indices = [
            index for index in mapping.target_state_indices
            if 0 <= index < len(STATE_NAMES)
            and not validate_forbidden_state_update(obs_name, index)
            and STATE_DESCRIPTORS[index].assimilation_policy != AssimilationPolicy.NOT_ASSIMILATED
        ]
        target_states = [STATE_NAMES[index] for index in target_indices]
        if not target_indices:
            reports.append({
                'obs_name': obs_name,
                'sensor': mapping.sensor,
                'mode': 'excluded_forbidden_or_not_assimilated',
                'update_applied': False,
                'target_states': [STATE_NAMES[i] for i in mapping.target_state_indices if 0 <= i < len(STATE_NAMES)],
                'failure_reason': 'forbidden_or_not_assimilated',
            })
            continue
        if not pixel_observation.is_per_pixel or pixel_observation.n_pixels != h_matrix.shape[0]:
            reports.append({
                'obs_name': obs_name,
                'sensor': mapping.sensor,
                'mode': 'excluded_pixel_geometry_mismatch',
                'update_applied': False,
                'target_states': target_states,
                'failure_reason': 'observation_vector_must_exactly_match_h_rows',
            })
            continue

        zone_predictions = _predict_observation_array(
            obs_name, state_cube, mapping.sensor,
        )
        if zone_predictions is None or not np.all(np.isfinite(zone_predictions)):
            reports.append({
                'obs_name': obs_name,
                'sensor': mapping.sensor,
                'mode': 'excluded_missing_forward_model',
                'update_applied': False,
                'target_states': target_states,
                'failure_reason': 'missing_forward_model',
            })
            continue

        zone_predictions = np.asarray(zone_predictions, dtype=float)
        if h_matrix.shape[1] != n_nodes:
            raise ValueError('h_matrix_node_count_mismatch')
        pixel_predictions = np.asarray(h_matrix @ zone_predictions, dtype=float)
        observed = np.asarray(pixel_observation.values, dtype=float)
        valid = np.asarray(pixel_observation.valid_mask, dtype=bool)
        valid &= np.isfinite(observed)
        valid &= np.all(np.isfinite(pixel_predictions), axis=1)
        valid_indices = np.flatnonzero(valid)
        if valid_indices.size == 0:
            reports.append({
                'obs_name': obs_name,
                'sensor': mapping.sensor,
                'mode': 'excluded_no_valid_pixels',
                'update_applied': False,
                'target_states': target_states,
                'failure_reason': 'no_valid_pixels',
            })
            continue

        sigma_observation = compute_observation_noise(
            obs_name,
            crop_stage=str(getattr(scene, 'crop_stage', '') or ''),
            cloud_fraction=float(getattr(scene, 'cloud_fraction', 0.0) or 0.0),
            valid_support_fraction=float(getattr(scene, 'valid_fraction', 0.0) or 0.0),
            registration_uncertainty_m=float(
                getattr(operator, 'registration_uncertainty_m', 0.0) or 0.0
            ),
            temporal_aggregation_days=float(
                getattr(scene, 'temporal_aggregation_days', 1.0) or 1.0
            ),
        )
        valid_predictions = pixel_predictions[valid_indices, :]
        valid_observed = observed[valid_indices]
        prediction_mean = np.mean(valid_predictions, axis=1)
        innovation = valid_observed - prediction_mean
        # Local deterministic ETKF: each zone is conditioned only by pixels
        # whose immutable H_t support overlaps that zone. Pixels are collapsed
        # to one H-weighted observation per zone, avoiding the false precision
        # of treating adjacent raster pixels as independent measurements.
        # Aggregate every zone's immutable H_t support in two sparse/dense
        # matrix products, then apply the exact scalar ETKF transform in one
        # batch. This is mathematically identical to the former per-zone loop
        # but bounded for interactive worker execution.
        if (
            cached_valid_indices is not None
            and valid_indices.size == cached_valid_indices.size
            and np.array_equal(valid_indices, cached_valid_indices)
        ):
            local_support_t = cached_local_support_t
            support_sums = cached_support_sums
            active_positions = cached_active_positions
            active_sums = cached_active_sums
        else:
            local_support = h_matrix[valid_indices, :]
            if hasattr(local_support, "maximum") and hasattr(local_support, "tocsr"):
                local_support = local_support.maximum(0.0).tocsr()
                support_sums = np.asarray(local_support.sum(axis=0)).reshape(-1)
                local_support_t = local_support.T.tocsr()
            else:
                local_support = np.maximum(np.asarray(local_support, dtype=float), 0.0)
                support_sums = np.sum(local_support, axis=0)
                local_support_t = local_support.T
            active_positions = np.flatnonzero(support_sums > 1e-12)
            active_sums = support_sums[active_positions]
            cached_valid_indices = valid_indices
            cached_local_support_t = local_support_t
            cached_support_sums = support_sums
            cached_active_positions = active_positions
            cached_active_sums = active_sums

        localized_updates = int(active_positions.size)
        if localized_updates == 0:
            reports.append({
                'obs_name': obs_name,
                'sensor': mapping.sensor,
                'mode': 'excluded_zero_localized_support',
                'update_applied': False,
                'target_states': target_states,
                'failure_reason': 'zero_localized_support',
            })
            continue

        weighted_observed = np.asarray(
            local_support_t @ valid_observed, dtype=float,
        ).reshape(-1)
        # Construct predictions in consistent observation space (H-weighted support matching local_observed)
        # to guarantee that zero innovation produces zero mean adjustment.
        weighted_predictions = np.asarray(
            local_support_t @ valid_predictions, dtype=float,
        )
        local_predictions = (
            weighted_predictions[active_positions, :] / active_sums[:, None]
        )
        local_observed = (
            weighted_observed[active_positions] / active_sums
        )
        step_prior_targets = state_cube[:, :, target_indices].copy()
        state_cube = _batch_scalar_etkf_target_update(
            state_cube,
            node_ids,
            target_indices,
            local_predictions,
            local_observed,
            sigma_observation * sigma_observation,
            active_positions,
        )
        if deadline_check is not None:
            deadline_check()

        # Qualify actual per-state influence
        per_state_influence: Dict[str, Dict[str, Any]] = {}
        prior_variance: Dict[str, float] = {}
        posterior_variance: Dict[str, float] = {}
        has_actual_influence = False
        for t_off, state_index in enumerate(target_indices):
            state_name = STATE_NAMES[state_index]
            desc = STATE_DESCRIPTORS[state_index]
            scale = (desc.bounds[1] - desc.bounds[0]) if (desc.bounds and desc.bounds[1] > desc.bounds[0]) else 1.0

            # Per-node spatial evaluation to prevent opposite local innovations cancelling in the global mean
            step_prior_node_means = np.mean(step_prior_targets[:, :, t_off], axis=1)
            post_node_means = np.mean(state_cube[:, :, state_index], axis=1)
            max_node_delta_mean = float(np.max(np.abs(post_node_means - step_prior_node_means)))

            step_prior_node_vars = np.var(step_prior_targets[:, :, t_off], axis=1)
            post_node_vars = np.var(state_cube[:, :, state_index], axis=1)
            max_node_var_red = float(np.max(np.maximum(0.0, step_prior_node_vars - post_node_vars)))

            prior_var_val = float(np.mean(step_prior_node_vars))
            prior_variance[state_name] = prior_var_val

            tol_mean = 1e-5 * scale
            tol_var = 1e-7 * (scale ** 2)
            state_influenced = (max_node_delta_mean > tol_mean) or (max_node_var_red > tol_var)
            if state_influenced:
                has_actual_influence = True
                posterior_variance[state_name] = float(np.mean(post_node_vars))
            else:
                posterior_variance[state_name] = prior_var_val
            per_state_influence[state_name] = {
                'delta_mean': float(max_node_delta_mean),
                'variance_reduction': float(max_node_var_red),
                'state_influenced': state_influenced,
            }

        if not has_actual_influence:
            state_cube[:, :, target_indices] = step_prior_targets
            reports.append({
                'obs_name': obs_name,
                'sensor': mapping.sensor,
                'mode': 'excluded_negligible_influence',
                'update_applied': False,
                'target_states': target_states,
                'failure_reason': 'negligible_influence',
                'per_state_influence': per_state_influence,
            })
            continue

        # Roll back uninfluenced target states in mixed accepted/excluded updates
        for t_off, state_index in enumerate(target_indices):
            state_name = STATE_NAMES[state_index]
            if not per_state_influence[state_name]['state_influenced']:
                state_cube[:, :, state_index] = step_prior_targets[:, :, t_off]

        information_gain = {
            state: max(0.0, prior - posterior_variance.get(state, prior))
            for state, prior in prior_variance.items()
        }

        # Determine directness from measurement/operator receipt and descriptor policy
        is_receipt_direct = bool(
            getattr(operator, 'is_direct_measurement', False)
            or getattr(pixel_observation, 'is_direct_measurement', False)
        )
        target_descs = [STATE_DESCRIPTORS[idx] for idx in target_indices]
        allows_direct = all(d.assimilation_policy == AssimilationPolicy.DIRECT_OBSERVATION for d in target_descs)
        if is_receipt_direct and allows_direct:
            evidence_kind = 'direct_observation'
        else:
            evidence_kind = 'indirect_observation'

        reports.append({
            'obs_name': obs_name,
            'sensor': mapping.sensor,
            'obs_mean': float(np.mean(valid_observed)),
            'pred_mean': float(np.mean(prediction_mean)),
            'innovation_mean': float(np.mean(innovation)),
            'n_pixels': int(valid_indices.size),
            'sigma_obs': float(sigma_observation),
            'mode': 'ht_per_pixel_ensrf',
            'update_applied': True,
            'target_states': target_states,
            'accepted_target_states': [s for s in target_states if per_state_influence.get(s, {}).get('state_influenced', False)],
            'excluded_target_states': [s for s in target_states if not per_state_influence.get(s, {}).get('state_influenced', False)],
            'evidence_kind': evidence_kind,
            'prior_variance': prior_variance,
            'posterior_variance': posterior_variance,
            'information_gain': information_gain,
            'information_gain_fraction': {
                state: gain / prior_variance[state] if prior_variance[state] > 1e-12 else 0.0
                for state, gain in information_gain.items()
            },
            'kalman_gain_summary': {
                'kind': 'localized_deterministic_etkf_support_aggregate',
                'ensemble_size': n_ensemble,
                'localized_zone_updates': localized_updates,
                'correlated_pixel_policy': 'one_weighted_observation_per_zone',
            },
            'per_state_influence': per_state_influence,
        })

    if is_ndarray:
        return state_cube, reports
    for position, node_id in enumerate(node_ids):
        ensemble[node_id] = state_cube[position].tolist()
    return ensemble, reports


def update_step_proxy(
    ensemble: Any,
    scene: Any,
    operator: Any,
    rng: random.Random,
    node_ids: Optional[List[str]] = None,
) -> Tuple[Any, List[Dict[str, Any]]]:
    """V74 original: Proxy mean-level update (no Hₜ).

    Each microzone is updated independently using global scene means.
    Flagged as proxy_mean_level.
    """
    from ..observation.observation_noise import compute_observation_noise
    from ..observation.index_state_mapping import (
        INDEX_STATE_REGISTRY, validate_forbidden_state_update,
    )

    available_obs = _extract_observations_from_scene(scene)
    if not available_obs:
        return ensemble, []

    is_ndarray = isinstance(ensemble, np.ndarray)
    if is_ndarray:
        state_cube = ensemble
        n_nodes = state_cube.shape[0]
        n_ens = state_cube.shape[1]
        if node_ids is None:
            node_ids = getattr(operator, "node_ids", None) or [f"mz_{i}" for i in range(n_nodes)]
    else:
        if node_ids is None:
            node_ids = list(ensemble.keys())
        n_nodes = len(node_ids)
        if n_nodes == 0:
            return ensemble, []
        n_ens = len(next(iter(ensemble.values()), []))
        if n_ens == 0:
            return ensemble, []
        state_cube = np.asarray([ensemble[nid] for nid in node_ids], dtype=float)

    if n_nodes == 0 or n_ens == 0:
        return ensemble, []

    reports = []
    any_updated = False

    for obs_name, obs_value in available_obs.items():
        mapping = INDEX_STATE_REGISTRY.get(obs_name)
        if mapping is None:
            continue
        target_indices = [
            state_index for state_index in mapping.target_state_indices
            if 0 <= state_index < len(STATE_NAMES)
            and not validate_forbidden_state_update(obs_name, state_index)
            and STATE_DESCRIPTORS[state_index].assimilation_policy != AssimilationPolicy.NOT_ASSIMILATED
        ]
        if not target_indices:
            reports.append({
                "obs_name": obs_name,
                "sensor": mapping.sensor,
                "mode": "excluded_forbidden_state",
                "update_applied": False,
                "target_states": [STATE_NAMES[s] for s in mapping.target_state_indices if 0 <= s < len(STATE_NAMES)],
                "failure_reason": "not_assimilated_policy",
            })
            continue

        target_states = [STATE_NAMES[state_index] for state_index in target_indices]
        sigma_obs = compute_observation_noise(
            obs_name,
            crop_stage=str(getattr(scene, "crop_stage", "") or ""),
            cloud_fraction=float(getattr(scene, "cloud_fraction", 0.0) or 0.0),
            valid_support_fraction=float(getattr(scene, "valid_fraction", 1.0) or 0.0),
            registration_uncertainty_m=float(getattr(scene, "registration_uncertainty_m", 0.0) or 0.0),
            temporal_aggregation_days=float(getattr(scene, "temporal_aggregation_days", 1.0) or 1.0),
        )
        r_var = sigma_obs * sigma_obs

        predicted_all = _predict_observation_array(
            obs_name, state_cube, mapping.sensor,
        )
        if predicted_all is None or not np.all(np.isfinite(predicted_all)):
            reports.append({
                "obs_name": obs_name,
                "sensor": mapping.sensor,
                "mode": "excluded_missing_forward_model",
                "update_applied": False,
                "target_states": target_states,
                "failure_reason": "missing_forward_model",
            })
            continue
        pred_mean = float(np.mean(predicted_all))

        prior_variance = _state_variance_summary(state_cube, target_indices)
        step_prior_targets = state_cube[:, :, target_indices].copy()
        _proxy_update_single_obs(
            state_cube,
            node_ids,
            obs_name,
            obs_value,
            mapping,
            sigma_obs,
            r_var,
            rng,
            target_indices=target_indices,
            precomputed_predictions=predicted_all,
        )

        # Qualify actual per-state influence
        per_state_influence: Dict[str, Dict[str, Any]] = {}
        has_actual_influence = False
        for t_off, state_index in enumerate(target_indices):
            state_name = STATE_NAMES[state_index]
            desc = STATE_DESCRIPTORS[state_index]
            scale = (desc.bounds[1] - desc.bounds[0]) if (desc.bounds and desc.bounds[1] > desc.bounds[0]) else 1.0

            # Per-node spatial evaluation for proxy update
            step_prior_node_means = np.mean(step_prior_targets[:, :, t_off], axis=1)
            post_node_means = np.mean(state_cube[:, :, state_index], axis=1)
            max_node_delta_mean = float(np.max(np.abs(post_node_means - step_prior_node_means)))

            step_prior_node_vars = np.var(step_prior_targets[:, :, t_off], axis=1)
            post_node_vars = np.var(state_cube[:, :, state_index], axis=1)
            max_node_var_red = float(np.max(np.maximum(0.0, step_prior_node_vars - post_node_vars)))

            tol_mean = 1e-5 * scale
            tol_var = 1e-7 * (scale ** 2)
            state_influenced = (max_node_delta_mean > tol_mean) or (max_node_var_red > tol_var)
            if state_influenced:
                has_actual_influence = True
            per_state_influence[state_name] = {
                'delta_mean': float(max_node_delta_mean),
                'variance_reduction': float(max_node_var_red),
                'state_influenced': state_influenced,
            }

        if not has_actual_influence:
            state_cube[:, :, target_indices] = step_prior_targets
            reports.append({
                'obs_name': obs_name,
                'sensor': mapping.sensor,
                'mode': 'excluded_negligible_influence',
                'update_applied': False,
                'target_states': target_states,
                'failure_reason': 'negligible_influence',
                'per_state_influence': per_state_influence,
            })
            continue

        any_updated = True
        # Roll back uninfluenced target states in mixed accepted/excluded updates
        for t_off, state_index in enumerate(target_indices):
            state_name = STATE_NAMES[state_index]
            if not per_state_influence[state_name]['state_influenced']:
                state_cube[:, :, state_index] = step_prior_targets[:, :, t_off]

        # Recompute posterior summaries to reflect the committed states in ensemble
        posterior_variance = _state_variance_summary(state_cube, target_indices)

        reports.append({
            "obs_name": obs_name,
            "sensor": mapping.sensor,
            "obs_mean": float(obs_value),
            "pred_mean": float(pred_mean),
            "innovation_mean": float(obs_value - pred_mean),
            "n_pixels": 1,
            "sigma_obs": float(sigma_obs),
            "mode": "proxy_mean_level",
            "update_applied": True,
            "target_states": target_states,
            "accepted_target_states": [s for s in target_states if per_state_influence.get(s, {}).get('state_influenced', False)],
            "excluded_target_states": [s for s in target_states if not per_state_influence.get(s, {}).get('state_influenced', False)],
            "evidence_kind": "proxy_observation",
            "prior_variance": prior_variance,
            "posterior_variance": posterior_variance,
            "per_state_influence": per_state_influence,
            "information_gain": {
                state: max(0.0, prior - posterior_variance.get(state, prior))
                for state, prior in prior_variance.items()
            },
        })

    if is_ndarray:
        return state_cube, reports
    if any_updated:
        for position, node_id in enumerate(node_ids):
            ensemble[node_id] = state_cube[position].tolist()
    return ensemble, reports


def _legacy_stochastic_proxy_update_single_obs(
    ensemble, node_ids, obs_name, obs_value,
    mapping, sigma_obs, r_var, rng,
):
    """Proxy update for a single observation across all microzones."""
    from ..observation.s2_forward_model import predict_observation
    from ..observation.s1_sar_model import predict_sar_observation
    from ..observation.index_state_mapping import validate_forbidden_state_update

    for nid in node_ids:
        members = ensemble[nid]
        n_ens = len(members)
        if n_ens == 0:
            continue

        # Predicted obs per member
        pred_obs = []
        for member in members:
            if mapping.sensor == "S1":
                pred = predict_sar_observation(obs_name, member)
            else:
                pred = predict_observation(obs_name, member)
            pred_obs.append(pred if pred is not None else obs_value)

        pred_mean = sum(pred_obs) / n_ens
        pred_var = sum((p - pred_mean) ** 2 for p in pred_obs) / max(n_ens - 1, 1)

        if pred_var < 1e-10:
            continue

        for s_idx in range(N_STATES):
            if validate_forbidden_state_update(obs_name, s_idx):
                continue
            if s_idx not in mapping.target_state_indices:
                continue

            state_mean = sum(m[s_idx] for m in members) / n_ens
            cross_cov = sum(
                (m[s_idx] - state_mean) * (pred_obs[j] - pred_mean)
                for j, m in enumerate(members)
            ) / max(n_ens - 1, 1)

            k_gain = cross_cov / (pred_var + r_var)

            for j, member in enumerate(members):
                member_innovation = (obs_value + rng.gauss(0, sigma_obs)) - pred_obs[j]
                member[s_idx] += k_gain * member_innovation


# ── Bounds Enforcement ───────────────────────────────────────────────────────


def _proxy_update_single_obs(
    ensemble, node_ids, obs_name, obs_value,
    mapping, sigma_obs, r_var, rng, target_indices=None,
    precomputed_predictions=None,
    batch_size: Optional[int] = None,
):
    from ..observation.index_state_mapping import validate_forbidden_state_update

    raw_targets = mapping.target_state_indices if target_indices is None else target_indices
    valid_targets = [
        s for s in raw_targets
        if 0 <= s < len(STATE_NAMES)
        and not validate_forbidden_state_update(obs_name, s)
        and STATE_DESCRIPTORS[s].assimilation_policy != AssimilationPolicy.NOT_ASSIMILATED
    ]
    if not valid_targets or not node_ids:
        return

    is_ndarray = isinstance(ensemble, np.ndarray)
    if is_ndarray:
        state_cube = ensemble
        n_nodes = state_cube.shape[0]
        n_ensemble = state_cube.shape[1]
    else:
        n_nodes = len(node_ids)
        if n_nodes == 0:
            return
        member_counts = {len(ensemble[nid]) for nid in node_ids if nid in ensemble}
        if len(member_counts) != 1:
            # Ragged dict fallback
            from ..observation.s1_sar_model import predict_sar_observation
            from ..observation.s2_forward_model import predict_observation
            for node_id in node_ids:
                members = ensemble.get(node_id, [])
                n_ens = len(members)
                if n_ens < 2:
                    continue
                predicted = []
                for member in members:
                    value = (
                        predict_sar_observation(obs_name, member)
                        if mapping.sensor == 'S1'
                        else predict_observation(obs_name, member)
                    )
                    if value is None or not math.isfinite(float(value)):
                        predicted = []
                        break
                    predicted.append(float(value))
                if not predicted:
                    continue
                prediction_mean = sum(predicted) / n_ens
                prediction_anomalies = [value - prediction_mean for value in predicted]
                prediction_variance = sum(value * value for value in prediction_anomalies) / (n_ens - 1)
                total_variance = prediction_variance + r_var
                if prediction_variance < 1e-12 or total_variance <= 0.0:
                    continue
                shrink = 1.0 / (1.0 + math.sqrt(max(r_var, 0.0) / total_variance))
                for state_index in valid_targets:
                    state_values = [float(member[state_index]) for member in members]
                    state_mean = sum(state_values) / n_ens
                    state_anomalies = [value - state_mean for value in state_values]
                    covariance = sum(
                        state_anomalies[index] * prediction_anomalies[index]
                        for index in range(n_ens)
                    ) / (n_ens - 1)
                    gain = covariance / total_variance
                    analysis_mean = state_mean + gain * (float(obs_value) - prediction_mean)
                    for index in range(n_ens):
                        members[index][state_index] = (
                            analysis_mean + state_anomalies[index]
                            - shrink * gain * prediction_anomalies[index]
                        )
            return
        n_ensemble = next(iter(member_counts))
        if n_ensemble < 2:
            return
        state_cube = np.asarray([ensemble[nid] for nid in node_ids], dtype=float)

    if n_nodes == 0 or n_ensemble < 2:
        return

    effective_batch = ENKF_NODE_BATCH_SIZE if batch_size is None else max(1, int(batch_size))
    obs_float = float(obs_value)
    r_var_float = float(r_var)
    denom_ens = float(n_ensemble - 1)

    for chunk_start in range(0, n_nodes, effective_batch):
        chunk_end = min(chunk_start + effective_batch, n_nodes)
        if precomputed_predictions is not None:
            pred_chunk = np.asarray(precomputed_predictions[chunk_start:chunk_end], dtype=float)
        else:
            pred_chunk = _predict_observation_array(
                obs_name,
                state_cube[chunk_start:chunk_end],
                mapping.sensor,
                batch_size=effective_batch,
            )
            if pred_chunk is None:
                return

        finite_mask = np.all(np.isfinite(pred_chunk), axis=1)
        pred_mean = np.mean(pred_chunk, axis=1)
        pred_anom = pred_chunk - pred_mean[:, None]
        pred_var = np.sum(pred_anom * pred_anom, axis=1) / denom_ens
        total_var = pred_var + r_var_float
        active_mask = finite_mask & (pred_var >= 1e-12) & (total_var > 0.0)
        local_active = np.flatnonzero(active_mask)
        if local_active.size == 0:
            continue

        global_active = local_active + chunk_start
        p_mean = pred_mean[local_active]
        p_anom = pred_anom[local_active]
        t_var = total_var[local_active]
        shrink = 1.0 / (1.0 + np.sqrt(max(r_var_float, 0.0) / t_var))

        states_sel = state_cube[global_active][:, :, valid_targets]
        s_mean = np.mean(states_sel, axis=1)
        s_anom = states_sel - s_mean[:, None, :]
        cov = np.einsum("nmt,nm->nt", s_anom, p_anom) / denom_ens
        gain = cov / t_var[:, None]
        analysis_mean = s_mean + gain * (obs_float - p_mean)[:, None]
        analysis_vals = (
            analysis_mean[:, None, :]
            + s_anom
            - (shrink[:, None] * gain)[:, None, :] * p_anom[:, :, None]
        )

        if is_ndarray:
            for t_off, s_idx in enumerate(valid_targets):
                state_cube[global_active, :, s_idx] = analysis_vals[:, :, t_off]
        else:
            for z_off, pos in enumerate(global_active):
                members = ensemble[node_ids[int(pos)]]
                for t_off, s_idx in enumerate(valid_targets):
                    col_vals = analysis_vals[z_off, :, t_off].tolist()
                    for m_idx in range(n_ensemble):
                        members[m_idx][s_idx] = col_vals[m_idx]


_STATE_LOWS = np.array([STATE_BOUNDS[name][0] for name in STATE_NAMES], dtype=float)
_STATE_HIGHS = np.array([STATE_BOUNDS[name][1] for name in STATE_NAMES], dtype=float)


def clamp_ensemble(
    ensemble: Any,
) -> Any:
    """Clamp all ensemble members to physical bounds."""
    if isinstance(ensemble, np.ndarray):
        np.clip(ensemble, _STATE_LOWS, _STATE_HIGHS, out=ensemble)
        return ensemble
    for nid, members in ensemble.items():
        for member in members:
            for i, name in enumerate(STATE_NAMES):
                lo, hi = STATE_BOUNDS[name]
                member[i] = max(lo, min(hi, member[i]))
    return ensemble


# ── Statistics ───────────────────────────────────────────────────────────────


def compute_ensemble_statistics(
    ensemble: Any,
    node_ids: List[str],
) -> dict:
    """Compute means and standard deviations for each state per microzone."""
    if not node_ids:
        return {"means": {}, "sigmas": {}}

    if isinstance(ensemble, np.ndarray):
        if ensemble.shape[0] == 0:
            return {"means": {}, "sigmas": {}}
        if ensemble.shape[1] == 0:
            return {
                "means": {nid: [0.0] * N_STATES for nid in node_ids},
                "sigmas": {nid: [0.1] * N_STATES for nid in node_ids},
            }
        m_vals = np.mean(ensemble, axis=1)
        s_vals = np.std(ensemble, axis=1, ddof=1) if ensemble.shape[1] > 1 else np.zeros_like(m_vals)
        means = dict(zip(node_ids, m_vals.tolist()))
        sigmas = dict(zip(node_ids, s_vals.tolist()))
        return {"means": means, "sigmas": sigmas}

    if isinstance(ensemble, dict) and ensemble:
        first_members = ensemble.get(node_ids[0])
        if isinstance(first_members, list) and first_members:
            n_ens = len(first_members)
            try:
                arr = np.asarray([ensemble[nid] for nid in node_ids], dtype=float)
                if arr.ndim == 3 and arr.shape == (len(node_ids), n_ens, N_STATES):
                    m_vals = np.mean(arr, axis=1)
                    s_vals = np.std(arr, axis=1, ddof=1) if n_ens > 1 else np.zeros_like(m_vals)
                    return {
                        "means": dict(zip(node_ids, m_vals.tolist())),
                        "sigmas": dict(zip(node_ids, s_vals.tolist())),
                    }
            except (KeyError, TypeError, ValueError):
                pass

    means: Dict[str, List[float]] = {}
    sigmas: Dict[str, List[float]] = {}

    for nid in node_ids:
        members = ensemble.get(nid, [])
        n = len(members)
        if n == 0:
            means[nid] = [0.0] * N_STATES
            sigmas[nid] = [0.1] * N_STATES
            continue

        m_vals = [0.0] * N_STATES
        for member in members:
            for s in range(N_STATES):
                m_vals[s] += member[s]
        m_vals = [v / n for v in m_vals]

        s_vals = [0.0] * N_STATES
        for member in members:
            for s in range(N_STATES):
                s_vals[s] += (member[s] - m_vals[s]) ** 2
        s_vals = [math.sqrt(v / max(n - 1, 1)) if n > 1 else 0.0 for v in s_vals]

        means[nid] = [float(v) for v in m_vals]
        sigmas[nid] = [float(v) for v in s_vals]

    return {"means": means, "sigmas": sigmas}


# ── Helpers ──────────────────────────────────────────────────────────────────


def _get_node_ids(graph: Any) -> List[str]:
    """Extract ordered node IDs from graph."""
    if hasattr(graph, "node_ids_ordered"):
        return graph.node_ids_ordered()
    if isinstance(graph, dict):
        n_rows = graph.get("n_rows", 3)
        n_cols = graph.get("n_cols", 3)
        return [f"mz_{r:03d}_{c:03d}" for r in range(n_rows) for c in range(n_cols)]
    return ["mz_000_000"]


def _pair_scenes_operators(
    scenes: list, operators: list,
) -> List[Tuple[Any, Any]]:
    """Pair scenes with their operators."""
    from ..chain_integrity import assert_scene_operator_binding

    assert_scene_operator_binding(scenes or [], operators or [], stage_name='EnKF')
    return list(zip(scenes, operators))


def _extract_observations_from_scene(scene: Any) -> Dict[str, float]:
    """Extract index observations from a scene."""
    from ..observation.pixel_extraction import extract_pixel_observations

    pixel_observations = extract_pixel_observations(scene)
    return {
        name: float(observation.mean)
        for name, observation in pixel_observations.items()
        if observation.n_valid > 0 and math.isfinite(float(observation.mean))
    }


def _dict_reference_update_ht(
    ensemble: Dict[str, List[List[float]]],
    scene: Any,
    operator: Any,
    node_ids: List[str],
) -> Tuple[Dict[str, List[List[float]]], List[str]]:
    """Scalar/dict reference H_t update using per-member forward models and per-zone eigh ETKF."""
    from ..observation.index_state_mapping import (
        INDEX_STATE_REGISTRY,
        validate_forbidden_state_update,
    )
    from ..observation.observation_noise import compute_observation_noise
    from ..observation.pixel_extraction import extract_pixel_observations
    from ..observation.s1_sar_model import predict_sar_observation
    from ..observation.s2_forward_model import predict_observation

    observations = extract_pixel_observations(scene)
    h_matrix = operator.H_matrix
    n_nodes = len(node_ids)
    n_ensemble = len(ensemble[node_ids[0]]) if n_nodes > 0 else 0
    accepted_states: set[str] = set()

    for obs_name in sorted(observations):
        pixel_obs = observations[obs_name]
        mapping = INDEX_STATE_REGISTRY.get(obs_name)
        if mapping is None:
            continue
        target_indices = [
            idx for idx in mapping.target_state_indices
            if 0 <= idx < len(STATE_NAMES)
            and not validate_forbidden_state_update(obs_name, idx)
            and STATE_DESCRIPTORS[idx].assimilation_policy != AssimilationPolicy.NOT_ASSIMILATED
        ]
        if not target_indices:
            continue
        if not pixel_obs.is_per_pixel or pixel_obs.n_pixels != h_matrix.shape[0]:
            continue

        zone_pred_rows: List[List[float]] = []
        valid_forward = True
        for nid in node_ids:
            row_preds: List[float] = []
            for member in ensemble[nid]:
                val = (
                    predict_sar_observation(obs_name, member)
                    if mapping.sensor == "S1"
                    else predict_observation(obs_name, member)
                )
                if val is None or not math.isfinite(float(val)):
                    valid_forward = False
                    break
                row_preds.append(float(val))
            if not valid_forward:
                break
            zone_pred_rows.append(row_preds)
        if not valid_forward:
            continue

        zone_predictions = np.asarray(zone_pred_rows, dtype=float)
        pixel_predictions = np.asarray(h_matrix @ zone_predictions, dtype=float)
        observed = np.asarray(pixel_obs.values, dtype=float)
        valid = (
            np.asarray(pixel_obs.valid_mask, dtype=bool)
            & np.isfinite(observed)
            & np.all(np.isfinite(pixel_predictions), axis=1)
        )
        valid_indices = np.flatnonzero(valid)
        if valid_indices.size == 0:
            continue

        sigma_obs = compute_observation_noise(
            obs_name,
            crop_stage=str(getattr(scene, "crop_stage", "") or ""),
            cloud_fraction=float(getattr(scene, "cloud_fraction", 0.0) or 0.0),
            valid_support_fraction=float(getattr(scene, "valid_fraction", 0.0) or 0.0),
            registration_uncertainty_m=float(getattr(operator, "registration_uncertainty_m", 0.0) or 0.0),
            temporal_aggregation_days=float(getattr(scene, "temporal_aggregation_days", 1.0) or 1.0),
        )
        local_support = h_matrix[valid_indices, :]
        if hasattr(local_support, "maximum") and hasattr(local_support, "tocsr"):
            local_support = local_support.maximum(0.0).tocsr()
            support_sums = np.asarray(local_support.sum(axis=0)).reshape(-1)
            local_support_t = local_support.T.tocsr()
        else:
            local_support = np.maximum(np.asarray(local_support, dtype=float), 0.0)
            support_sums = np.sum(local_support, axis=0)
            local_support_t = local_support.T

        active_positions = np.flatnonzero(support_sums > 1e-12)
        if active_positions.size == 0:
            continue
        active_sums = support_sums[active_positions]
        valid_predictions = pixel_predictions[valid_indices, :]
        valid_observed = observed[valid_indices]
        weighted_observed = np.asarray(local_support_t @ valid_observed, dtype=float).reshape(-1)
        weighted_predictions = np.asarray(local_support_t @ valid_predictions, dtype=float)
        local_predictions = weighted_predictions[active_positions, :] / active_sums[:, None]
        local_observed = weighted_observed[active_positions] / active_sums

        prior_snapshot = {
            nid: [[ensemble[nid][m][s] for s in target_indices] for m in range(n_ensemble)]
            for nid in node_ids
        }
        r_var = sigma_obs * sigma_obs
        for z_idx, pos in enumerate(active_positions):
            nid = node_ids[int(pos)]
            _etkf_target_update(
                ensemble,
                [nid],
                target_indices,
                local_predictions[z_idx : z_idx + 1],
                local_observed[z_idx : z_idx + 1],
                r_var,
            )

        influenced_flags: Dict[int, bool] = {}
        any_influenced = False
        for t_off, s_idx in enumerate(target_indices):
            desc = STATE_DESCRIPTORS[s_idx]
            scale = (desc.bounds[1] - desc.bounds[0]) if (desc.bounds and desc.bounds[1] > desc.bounds[0]) else 1.0
            max_dm = 0.0
            max_vr = 0.0
            for nid in node_ids:
                p_vals = [prior_snapshot[nid][m][t_off] for m in range(n_ensemble)]
                q_vals = [ensemble[nid][m][s_idx] for m in range(n_ensemble)]
                p_mean = sum(p_vals) / n_ensemble
                q_mean = sum(q_vals) / n_ensemble
                p_var = sum((v - p_mean) ** 2 for v in p_vals) / n_ensemble
                q_var = sum((v - q_mean) ** 2 for v in q_vals) / n_ensemble
                max_dm = max(max_dm, abs(q_mean - p_mean))
                max_vr = max(max_vr, max(0.0, p_var - q_var))
            influenced = (max_dm > 1e-5 * scale) or (max_vr > 1e-7 * (scale ** 2))
            influenced_flags[s_idx] = influenced
            if influenced:
                any_influenced = True

        if not any_influenced:
            for nid in node_ids:
                for m in range(n_ensemble):
                    for t_off, s_idx in enumerate(target_indices):
                        ensemble[nid][m][s_idx] = prior_snapshot[nid][m][t_off]
            continue

        for t_off, s_idx in enumerate(target_indices):
            if influenced_flags[s_idx]:
                accepted_states.add(STATE_NAMES[s_idx])
            else:
                for nid in node_ids:
                    for m in range(n_ensemble):
                        ensemble[nid][m][s_idx] = prior_snapshot[nid][m][t_off]

    return ensemble, sorted(accepted_states)


def _dict_reference_update_proxy(
    ensemble: Dict[str, List[List[float]]],
    scene: Any,
    node_ids: List[str],
) -> Tuple[Dict[str, List[List[float]]], List[str]]:
    """Scalar/dict reference proxy update using per-member forward models and Python loops."""
    from ..observation.index_state_mapping import (
        INDEX_STATE_REGISTRY,
        validate_forbidden_state_update,
    )
    from ..observation.observation_noise import compute_observation_noise
    from ..observation.s1_sar_model import predict_sar_observation
    from ..observation.s2_forward_model import predict_observation

    available_obs = _extract_observations_from_scene(scene)
    n_nodes = len(node_ids)
    n_ensemble = len(ensemble[node_ids[0]]) if n_nodes > 0 else 0
    accepted_states: set[str] = set()

    for obs_name, obs_value in available_obs.items():
        mapping = INDEX_STATE_REGISTRY.get(obs_name)
        if mapping is None:
            continue
        target_indices = [
            idx for idx in mapping.target_state_indices
            if 0 <= idx < len(STATE_NAMES)
            and not validate_forbidden_state_update(obs_name, idx)
            and STATE_DESCRIPTORS[idx].assimilation_policy != AssimilationPolicy.NOT_ASSIMILATED
        ]
        if not target_indices or n_ensemble < 2:
            continue

        sigma_obs = compute_observation_noise(
            obs_name,
            crop_stage=str(getattr(scene, "crop_stage", "") or ""),
            cloud_fraction=float(getattr(scene, "cloud_fraction", 0.0) or 0.0),
            valid_support_fraction=float(getattr(scene, "valid_fraction", 1.0) or 0.0),
            registration_uncertainty_m=float(getattr(scene, "registration_uncertainty_m", 0.0) or 0.0),
            temporal_aggregation_days=float(getattr(scene, "temporal_aggregation_days", 1.0) or 1.0),
        )
        r_var = sigma_obs * sigma_obs

        node_preds: Dict[str, List[float]] = {}
        valid_forward = True
        for nid in node_ids:
            preds: List[float] = []
            for member in ensemble[nid]:
                val = (
                    predict_sar_observation(obs_name, member)
                    if mapping.sensor == "S1"
                    else predict_observation(obs_name, member)
                )
                if val is None or not math.isfinite(float(val)):
                    valid_forward = False
                    break
                preds.append(float(val))
            if not valid_forward:
                break
            node_preds[nid] = preds
        if not valid_forward:
            continue

        prior_snapshot = {
            nid: [[ensemble[nid][m][s] for s in target_indices] for m in range(n_ensemble)]
            for nid in node_ids
        }

        for nid in node_ids:
            members = ensemble[nid]
            predicted = node_preds[nid]
            prediction_mean = sum(predicted) / n_ensemble
            prediction_anomalies = [v - prediction_mean for v in predicted]
            prediction_variance = sum(v * v for v in prediction_anomalies) / (n_ensemble - 1)
            total_variance = prediction_variance + r_var
            if prediction_variance < 1e-12 or total_variance <= 0.0:
                continue
            shrink = 1.0 / (1.0 + math.sqrt(max(r_var, 0.0) / total_variance))
            for s_idx in target_indices:
                state_values = [float(member[s_idx]) for member in members]
                state_mean = sum(state_values) / n_ensemble
                state_anomalies = [v - state_mean for v in state_values]
                covariance = sum(
                    state_anomalies[idx] * prediction_anomalies[idx]
                    for idx in range(n_ensemble)
                ) / (n_ensemble - 1)
                gain = covariance / total_variance
                analysis_mean = state_mean + gain * (float(obs_value) - prediction_mean)
                for idx in range(n_ensemble):
                    members[idx][s_idx] = (
                        analysis_mean + state_anomalies[idx]
                        - shrink * gain * prediction_anomalies[idx]
                    )

        influenced_flags: Dict[int, bool] = {}
        any_influenced = False
        for t_off, s_idx in enumerate(target_indices):
            desc = STATE_DESCRIPTORS[s_idx]
            scale = (desc.bounds[1] - desc.bounds[0]) if (desc.bounds and desc.bounds[1] > desc.bounds[0]) else 1.0
            max_dm = 0.0
            max_vr = 0.0
            for nid in node_ids:
                p_vals = [prior_snapshot[nid][m][t_off] for m in range(n_ensemble)]
                q_vals = [ensemble[nid][m][s_idx] for m in range(n_ensemble)]
                p_mean = sum(p_vals) / n_ensemble
                q_mean = sum(q_vals) / n_ensemble
                p_var = sum((v - p_mean) ** 2 for v in p_vals) / n_ensemble
                q_var = sum((v - q_mean) ** 2 for v in q_vals) / n_ensemble
                max_dm = max(max_dm, abs(q_mean - p_mean))
                max_vr = max(max_vr, max(0.0, p_var - q_var))
            influenced = (max_dm > 1e-5 * scale) or (max_vr > 1e-7 * (scale ** 2))
            influenced_flags[s_idx] = influenced
            if influenced:
                any_influenced = True

        if not any_influenced:
            for nid in node_ids:
                for m in range(n_ensemble):
                    for t_off, s_idx in enumerate(target_indices):
                        ensemble[nid][m][s_idx] = prior_snapshot[nid][m][t_off]
            continue

        for t_off, s_idx in enumerate(target_indices):
            if influenced_flags[s_idx]:
                accepted_states.add(STATE_NAMES[s_idx])
            else:
                for nid in node_ids:
                    for m in range(n_ensemble):
                        ensemble[nid][m][s_idx] = prior_snapshot[nid][m][t_off]

    return ensemble, sorted(accepted_states)


def _dict_reference_statistics(
    ensemble: Dict[str, List[List[float]]],
    node_ids: List[str],
) -> Dict[str, Dict[str, List[float]]]:
    """Pure-Python per-node ensemble mean and sample std for reference benchmarking."""
    means: Dict[str, List[float]] = {}
    sigmas: Dict[str, List[float]] = {}
    for nid in node_ids:
        members = ensemble[nid]
        n = len(members)
        m_vals = [sum(member[s] for member in members) / n for s in range(N_STATES)]
        s_vals = [
            math.sqrt(sum((member[s] - m_vals[s]) ** 2 for member in members) / max(n - 1, 1))
            if n > 1 else 0.0
            for s in range(N_STATES)
        ]
        means[nid] = m_vals
        sigmas[nid] = s_vals
    return {"means": means, "sigmas": sigmas}


def benchmark_enkf_scaling(
    plot_shapes: Tuple[Tuple[int, int], ...] = ((10, 10), (32, 32), (100, 100)),
    ensemble_sizes: Tuple[int, ...] = (15, 30),
    include_dict_reference_max_nodes: int = 400,
) -> Dict[str, Any]:
    """Benchmark array-native chunked EnKF runtime, peak heap delta, and dict equivalence.

    Measures:
      - Wall-clock runtime (ms) for ``ht_per_pixel`` and ``proxy_mean_level`` modes
        across ``plot_shapes`` and ``ensemble_sizes``.
      - Peak Python+NumPy heap delta via ``tracemalloc``.
      - Numerical equivalence (``max_abs_mean_diff``, ``max_abs_sigma_diff``) against
        the scalar/dict reference implementation on plots with
        ``n_nodes <= include_dict_reference_max_nodes``.
      - Adaptive ensemble size selection across ``shadow``, ``standard``,
        ``certification``, and ``n_microzones > LARGE_PLOT_MICROZONE_THRESHOLD``.
    """
    import time as _time
    import tracemalloc
    from datetime import timezone
    from types import SimpleNamespace
    from scipy import sparse

    from ..geometry.support_contract import build_scene_valid_support

    def _build_bench_scenes(n_rows: int, n_cols: int, t0: datetime) -> List[Any]:
        gen = np.random.default_rng(1000 + n_rows * 131 + n_cols)
        b04 = np.full((n_rows, n_cols), 0.12, dtype=float) + gen.uniform(-0.005, 0.005, (n_rows, n_cols))
        b08 = np.full((n_rows, n_cols), 0.12 * (1.0 + 0.58) / (1.0 - 0.58), dtype=float)
        s2 = SimpleNamespace(
            scene_id=f"bench_s2_{n_rows}x{n_cols}",
            sensor="S2",
            acquisition_time=t0,
            crs="EPSG:32631",
            transform=(500000.0, 10.0, 0.0, 4000000.0, 0.0, -10.0),
            width=n_cols,
            height=n_rows,
            source_reality="real_raster",
            real_provider_product=True,
            cloud_fraction=0.05,
            valid_fraction=1.0,
            crop_stage="vegetative",
            temporal_aggregation_days=1.0,
            bands={
                "B04": b04,
                "B08": b08,
                "B05": np.full((n_rows, n_cols), 0.15, dtype=float),
                "B06": np.full((n_rows, n_cols), 0.25, dtype=float),
                "B8A": np.full((n_rows, n_cols), 0.35, dtype=float),
                "B11": np.full((n_rows, n_cols), 0.20, dtype=float),
                "B12": np.full((n_rows, n_cols), 0.14, dtype=float),
                "NDWI": np.full((n_rows, n_cols), -0.35, dtype=float),
                "BSI": np.full((n_rows, n_cols), -0.10, dtype=float),
            },
            masks={"SCL": np.full((n_rows, n_cols), 4), "DATAMASK": np.ones((n_rows, n_cols))},
            valid_support=None,
            valid_support_hash="",
        )
        build_scene_valid_support(s2)

        s1 = SimpleNamespace(
            scene_id=f"bench_s1_{n_rows}x{n_cols}",
            sensor="S1",
            acquisition_time=t0 + timedelta(days=2),
            crs="EPSG:32631",
            transform=(500000.0, 10.0, 0.0, 4000000.0, 0.0, -10.0),
            width=n_cols,
            height=n_rows,
            source_reality="real_raster",
            real_provider_product=True,
            cloud_fraction=0.0,
            valid_fraction=1.0,
            crop_stage="vegetative",
            temporal_aggregation_days=1.0,
            bands={
                "sar_vv": np.full((n_rows, n_cols), 0.35, dtype=float),
                "sar_vh": np.full((n_rows, n_cols), 0.42, dtype=float),
                "sar_ratio": np.full((n_rows, n_cols), 0.38, dtype=float),
            },
            masks={"DATAMASK": np.ones((n_rows, n_cols))},
            valid_support=None,
            valid_support_hash="",
        )
        build_scene_valid_support(s1)
        return [s2, s1]

    def _run_vectorized_pass(
        scenes: List[Any],
        ops: List[Any],
        node_ids: List[str],
        n_ens: int,
        priors: dict,
        crop: dict,
        weather: dict,
        soil: dict,
        seed: int,
        use_ht: bool,
    ) -> Dict[str, Any]:
        rng_local = random.Random(seed)
        ens, _ = initialize_ensemble(
            node_ids=node_ids,
            n_ensemble=n_ens,
            priors=priors,
            crop_context=crop,
            rng=rng_local,
            scenes=scenes,
            return_array=True,
        )
        prev_t = None
        for scene, op in zip(scenes, ops):
            scene_t = getattr(scene, "acquisition_time", None)
            ens, _ = _forecast_elapsed_interval(
                ensemble=ens,
                previous_time=prev_t,
                current_time=scene_t,
                priors=priors,
                crop_context=crop,
                rng=rng_local,
                scenes=scenes,
                weather_daily_series=weather,
                soil_context=soil,
                management_events=[],
            )
            prev_t = scene_t or prev_t
            if use_ht:
                ens, _ = update_step_ht(ens, scene, op, rng_local, node_ids=node_ids)
            else:
                ens, _ = update_step_proxy(ens, scene, op, rng_local, node_ids=node_ids)
            ens = clamp_ensemble(ens)
        return compute_ensemble_statistics(ens, node_ids)

    def _run_dict_reference_pass(
        scenes: List[Any],
        ops: List[Any],
        node_ids: List[str],
        n_ens: int,
        priors: dict,
        crop: dict,
        weather: dict,
        soil: dict,
        seed: int,
        use_ht: bool,
    ) -> Dict[str, Any]:
        rng_local = random.Random(seed)
        ens, _ = initialize_ensemble(
            node_ids=node_ids,
            n_ensemble=n_ens,
            priors=priors,
            crop_context=crop,
            rng=rng_local,
            scenes=scenes,
            return_array=False,
        )
        prev_t = None
        for scene, op in zip(scenes, ops):
            scene_t = getattr(scene, "acquisition_time", None)
            if isinstance(prev_t, datetime) and isinstance(scene_t, datetime) and scene_t > prev_t:
                cursor = prev_t
                while cursor < scene_t:
                    next_day = datetime.combine(
                        cursor.date() + timedelta(days=1),
                        time.min,
                        tzinfo=cursor.tzinfo,
                    )
                    seg_end = min(scene_t, next_day)
                    delta_days = (seg_end - cursor).total_seconds() / 86400.0
                    if delta_days <= 0.0:
                        break
                    p_day = cursor.date().isoformat()
                    ens = forecast_step(
                        ens,
                        priors,
                        crop,
                        rng_local,
                        scenes=scenes,
                        weather_day=_weather_for_day(weather, p_day),
                        soil_context=soil,
                        management_events=[],
                        process_day=p_day,
                        delta_days=delta_days,
                    )
                    cursor = seg_end
            prev_t = scene_t or prev_t
            if use_ht:
                ens, _ = _dict_reference_update_ht(ens, scene, op, node_ids)
            else:
                ens, _ = _dict_reference_update_proxy(ens, scene, node_ids)
            ens = clamp_ensemble(ens)
        return _dict_reference_statistics(ens, node_ids)

    t0 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    weather = {
        (t0 + timedelta(days=d)).date().isoformat(): {
            "precipitation_mm": 2.5 if d == 1 else 0.0,
            "et0_mm": 4.0,
            "temp_max_c": 30.0,
            "temp_mean_c": 21.5,
            "humidity_mean_pct": 62.0,
            "solar_radiation_mj_m2": 20.0,
        }
        for d in range(4)
    }
    soil = {"field_capacity": 0.33, "wilting_point": 0.14, "rooting_depth_m": 0.45}
    crop = {"crop_coefficient": 1.0}
    priors = {"layer2": {"usable_as_prior": True, "growth_position": 0.55}}

    # Warm up imports and sparse/NumPy kernels once on a tiny 2x2 plot so first
    # benchmark row reflects steady-state runtime rather than module import cost.
    warm_nodes = [f"mz_{r:03d}_{c:03d}" for r in range(2) for c in range(2)]
    warm_scenes = _build_bench_scenes(2, 2, t0)
    warm_ops = [
        SimpleNamespace(
            scene_id=s.scene_id,
            source_crs=s.crs,
            valid_support_hash=s.valid_support_hash,
            target_resolution_m=10,
            H_matrix=sparse.eye(4, format="csr", dtype=float),
            node_ids=warm_nodes,
            registration_uncertainty_m=0.0,
        )
        for s in warm_scenes
    ]
    _run_vectorized_pass(warm_scenes, warm_ops, warm_nodes, 4, priors, crop, weather, soil, 7, True)
    _run_dict_reference_pass(warm_scenes, warm_ops, warm_nodes, 4, priors, crop, weather, soil, 7, True)

    benchmarks: List[Dict[str, Any]] = []
    for n_rows, n_cols in plot_shapes:
        n_nodes = int(n_rows) * int(n_cols)
        node_ids = [f"mz_{r:03d}_{c:03d}" for r in range(int(n_rows)) for c in range(int(n_cols))]
        scenes = _build_bench_scenes(int(n_rows), int(n_cols), t0)
        ops_ht = [
            SimpleNamespace(
                scene_id=s.scene_id,
                source_crs=s.crs,
                valid_support_hash=s.valid_support_hash,
                target_resolution_m=10,
                H_matrix=sparse.eye(n_nodes, format="csr", dtype=float),
                node_ids=node_ids,
                registration_uncertainty_m=0.0,
            )
            for s in scenes
        ]
        ops_proxy = [
            SimpleNamespace(
                scene_id=s.scene_id,
                source_crs=s.crs,
                valid_support_hash=s.valid_support_hash,
                target_resolution_m=10,
                H_matrix=None,
            )
            for s in scenes
        ]

        for n_ens in ensemble_sizes:
            n_ens_int = int(n_ens)
            for mode_name, ops, use_ht in (
                ("ht_per_pixel", ops_ht, True),
                ("proxy_mean_level", ops_proxy, False),
            ):
                seed = 3100 + n_nodes * 7 + n_ens_int * 3 + (1 if use_ht else 2)

                # 1. Uninstrumented wall-clock pass (no tracemalloc hook overhead)
                start_ns = _time.perf_counter_ns()
                vec_stats = _run_vectorized_pass(
                    scenes, ops, node_ids, n_ens_int, priors, crop, weather, soil, seed, use_ht,
                )
                elapsed_ms = (_time.perf_counter_ns() - start_ns) / 1_000_000.0

                # 2. Dedicated tracemalloc peak-heap delta pass
                was_tracing = tracemalloc.is_tracing()
                if not was_tracing:
                    tracemalloc.start()
                tracemalloc.reset_peak()
                base_bytes, _ = tracemalloc.get_traced_memory()
                _run_vectorized_pass(
                    scenes, ops, node_ids, n_ens_int, priors, crop, weather, soil, seed, use_ht,
                )
                _, peak_bytes = tracemalloc.get_traced_memory()
                if not was_tracing:
                    tracemalloc.stop()
                peak_delta_bytes = max(0, int(peak_bytes - base_bytes))

                compared = n_nodes <= int(include_dict_reference_max_nodes)
                ref_ms: Optional[float] = None
                speedup: Optional[float] = None
                max_mean_diff: Optional[float] = None
                max_sigma_diff: Optional[float] = None

                if compared:
                    ref_start_ns = _time.perf_counter_ns()
                    ref_stats = _run_dict_reference_pass(
                        scenes, ops, node_ids, n_ens_int, priors, crop, weather, soil, seed, use_ht,
                    )
                    ref_ms = (_time.perf_counter_ns() - ref_start_ns) / 1_000_000.0
                    speedup = ref_ms / max(elapsed_ms, 1e-6)
                    vec_means = np.asarray([vec_stats["means"][nid] for nid in node_ids], dtype=float)
                    ref_means = np.asarray([ref_stats["means"][nid] for nid in node_ids], dtype=float)
                    vec_sigmas = np.asarray([vec_stats["sigmas"][nid] for nid in node_ids], dtype=float)
                    ref_sigmas = np.asarray([ref_stats["sigmas"][nid] for nid in node_ids], dtype=float)
                    max_mean_diff = float(np.max(np.abs(vec_means - ref_means)))
                    max_sigma_diff = float(np.max(np.abs(vec_sigmas - ref_sigmas)))

                benchmarks.append({
                    "plot_shape": [int(n_rows), int(n_cols)],
                    "n_nodes": n_nodes,
                    "n_ensemble": n_ens_int,
                    "mode": mode_name,
                    "chunked": bool(n_nodes > ENKF_NODE_BATCH_SIZE),
                    "wall_time_ms": round(elapsed_ms, 4),
                    "peak_heap_delta_bytes": peak_delta_bytes,
                    "peak_heap_delta_mb": round(peak_delta_bytes / (1024.0 * 1024.0), 4),
                    "dict_reference_compared": compared,
                    "dict_reference_wall_time_ms": round(ref_ms, 4) if ref_ms is not None else None,
                    "speedup_vs_dict_reference": round(speedup, 4) if speedup is not None else None,
                    "max_abs_mean_diff": max_mean_diff,
                    "max_abs_sigma_diff": max_sigma_diff,
                })

    small_n = min(100, LARGE_PLOT_MICROZONE_THRESHOLD)
    large_n = LARGE_PLOT_MICROZONE_THRESHOLD + 5000
    adaptive_modes = ("shadow", "standard", "certification", "training_export")
    adaptive_selection = {
        "small_plot_n_microzones": small_n,
        "large_plot_n_microzones": large_n,
        "by_mode": {
            m: {
                "small_plot": select_ensemble_size(m, small_n),
                "large_plot": select_ensemble_size(m, large_n),
            }
            for m in adaptive_modes
        },
        "by_plot_shape": {
            f"{int(r)}x{int(c)}": {
                "n_microzones": int(r) * int(c),
                "exceeds_large_plot_threshold": (int(r) * int(c)) > LARGE_PLOT_MICROZONE_THRESHOLD,
                "shadow": select_ensemble_size("shadow", int(r) * int(c)),
                "standard": select_ensemble_size("standard", int(r) * int(c)),
                "certification": select_ensemble_size("certification", int(r) * int(c)),
            }
            for r, c in plot_shapes
        },
    }

    return {
        "node_batch_size": ENKF_NODE_BATCH_SIZE,
        "large_plot_microzone_threshold": LARGE_PLOT_MICROZONE_THRESHOLD,
        "include_dict_reference_max_nodes": int(include_dict_reference_max_nodes),
        "adaptive_ensemble_selection": adaptive_selection,
        "benchmarks": benchmarks,
    }


def _get_process_rss_mb() -> Tuple[float, str]:
    """Return actual OS process working-set RSS in MiB and measurement source.

    Uses psutil if available, Windows ``GetProcessMemoryInfo`` via ctypes on
    Win32, ``/proc/self/statm`` on Linux, and ``resource.getrusage`` fallback
    on other POSIX platforms (never relying solely on ``tracemalloc``).
    """
    try:
        import psutil  # type: ignore

        rss_bytes = int(psutil.Process().memory_info().rss)
        return rss_bytes / (1024.0 * 1024.0), "psutil"
    except Exception:
        pass

    if sys.platform == "win32":
        try:
            import ctypes
            import ctypes.wintypes as wt

            class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wt.DWORD),
                    ("PageFaultCount", wt.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = wt.HANDLE
            get_mem = getattr(k32, "K32GetProcessMemoryInfo", None)
            if get_mem is None:
                psapi = ctypes.WinDLL("psapi", use_last_error=True)
                get_mem = psapi.GetProcessMemoryInfo
            get_mem.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wt.DWORD]
            get_mem.restype = wt.BOOL

            counters = _PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
            handle = k32.GetCurrentProcess()
            if get_mem(handle, ctypes.byref(counters), counters.cb):
                return float(counters.WorkingSetSize) / (1024.0 * 1024.0), "win32_GetProcessMemoryInfo"
        except Exception:
            pass

    try:
        import os as _os

        with open("/proc/self/statm", "r", encoding="utf-8") as fh:
            parts = fh.read().split()
        if len(parts) >= 2:
            rss_pages = int(parts[1])
            page_size = int(_os.sysconf("SC_PAGE_SIZE"))
            return (rss_pages * page_size) / (1024.0 * 1024.0), "proc_statm"
    except Exception:
        pass

    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF)
        scale = 1.0 if sys.platform == "darwin" else 1024.0
        return (float(usage.ru_maxrss) * scale) / (1024.0 * 1024.0), "resource_rusage"
    except Exception:
        return 0.0, "unavailable"


def benchmark_enkf_production_workloads(
    *,
    n_ensemble: int = 20,
    include_100k: bool = False,
    include_500k_stress: bool = False,
    concurrent_plots: int = 4,
    concurrent_plot_shape: Tuple[int, int] = (25, 40),
) -> Dict[str, Any]:
    """Benchmark production-scale EnKF workloads from 100 up to 100k–500k spatial nodes.

    Tiers:
      - ``100`` nodes ``(10, 10)``: dict-reference numerical equivalence & speedup.
      - ``400`` nodes ``(20, 20)``: dict-reference equivalence ``< 1e-12`` & speedup.
      - ``10,000`` nodes ``(100, 100)``: intermediate chunked scaling.
      - ``67,614`` nodes ``(354, 191)``: comprehensive production parcel workload.
      - ``100,000`` nodes ``(250, 400)``: large parcel workload (when ``include_100k=True``).
      - ``500,000`` nodes ``(500, 1000)``: bounded-memory streaming-tile stress tier
        using ``ENKF_NODE_BATCH_SIZE = 8192`` without materializing Python node dicts
        (when ``include_500k_stress=True``).

    Measures per tier:
      - ``forecast_step_ms``: state propagation latency.
      - ``assimilation_update_ms``: observation assimilation latency for both
        ``ht_per_pixel`` (sparse operator) and ``proxy_mean_level``.
      - ``serialization_stats_ms``: posterior mean/sigma reduction + JSON serialization overhead.
      - ``process_rss_mb``: actual OS working-set RSS (not only ``tracemalloc``).
      - ``peak_heap_delta_mb``: ``tracemalloc`` peak heap delta.
      - ``concurrent_plot_throughput_plots_per_sec``: multi-threaded throughput
        running ``concurrent_plots`` plots on ``1,000``-node grids concurrently.
    """
    import concurrent.futures
    import gc
    import json
    import time as _time
    import tracemalloc
    from datetime import timezone
    from types import SimpleNamespace
    from scipy import sparse

    from ..geometry.support_contract import build_scene_valid_support

    n_ens_int = max(2, int(n_ensemble))
    t0 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    weather_day = {
        "precipitation_mm": 2.5,
        "et0_mm": 4.0,
        "temp_max_c": 30.0,
        "temp_mean_c": 21.5,
        "humidity_mean_pct": 62.0,
        "solar_radiation_mj_m2": 20.0,
    }
    soil = {"field_capacity": 0.33, "wilting_point": 0.14, "rooting_depth_m": 0.45}
    crop = {"crop_coefficient": 1.0}
    priors = {"layer2": {"usable_as_prior": True, "growth_position": 0.55}}

    def _build_prod_scene(n_rows: int, n_cols: int, scene_tag: str) -> Any:
        gen = np.random.default_rng(2026 + n_rows * 131 + n_cols)
        b04 = np.full((n_rows, n_cols), 0.12, dtype=float) + gen.uniform(-0.005, 0.005, (n_rows, n_cols))
        b08 = np.full((n_rows, n_cols), 0.12 * (1.0 + 0.58) / (1.0 - 0.58), dtype=float)
        scene = SimpleNamespace(
            scene_id=f"prod_s2_{scene_tag}",
            sensor="S2",
            acquisition_time=t0,
            crs="EPSG:32631",
            transform=(500000.0, 10.0, 0.0, 4000000.0, 0.0, -10.0),
            width=n_cols,
            height=n_rows,
            source_reality="real_raster",
            real_provider_product=True,
            cloud_fraction=0.05,
            valid_fraction=1.0,
            crop_stage="vegetative",
            temporal_aggregation_days=1.0,
            bands={
                "B04": b04,
                "B08": b08,
                "B05": np.full((n_rows, n_cols), 0.15, dtype=float),
                "B06": np.full((n_rows, n_cols), 0.25, dtype=float),
                "B8A": np.full((n_rows, n_cols), 0.35, dtype=float),
                "B11": np.full((n_rows, n_cols), 0.20, dtype=float),
                "B12": np.full((n_rows, n_cols), 0.14, dtype=float),
            },
            masks={"SCL": np.full((n_rows, n_cols), 4, dtype=np.int16), "DATAMASK": np.ones((n_rows, n_cols), dtype=np.uint8)},
            valid_support=None,
            valid_support_hash="",
        )
        build_scene_valid_support(scene)
        return scene

    def _build_sparse_ht_op(scene: Any, n_nodes: int, node_ids: Optional[List[str]] = None) -> Any:
        return SimpleNamespace(
            scene_id=scene.scene_id,
            source_crs=scene.crs,
            valid_support_hash=scene.valid_support_hash,
            target_resolution_m=10,
            H_matrix=sparse.eye(n_nodes, format="csr", dtype=float),
            node_ids=node_ids,
            registration_uncertainty_m=0.0,
        )

    def _compact_summary_json_bytes(means_arr: np.ndarray, sigmas_arr: np.ndarray) -> int:
        summary = {
            "n_nodes": int(means_arr.shape[0]),
            "n_states": int(means_arr.shape[1]),
            "state_mean_avg": [round(float(v), 6) for v in np.mean(means_arr, axis=0)],
            "state_mean_min": [round(float(v), 6) for v in np.min(means_arr, axis=0)],
            "state_mean_max": [round(float(v), 6) for v in np.max(means_arr, axis=0)],
            "state_sigma_avg": [round(float(v), 6) for v in np.mean(sigmas_arr, axis=0)],
            "float32_grid_bytes": int(means_arr.size * 4 * 2),
        }
        return len(json.dumps(summary, separators=(",", ":")).encode("utf-8"))

    # Warm up NumPy/SciPy kernels once on a tiny 2x2 grid
    warm_scene = _build_prod_scene(2, 2, "warm")
    warm_ids = ["mz_0", "mz_1", "mz_2", "mz_3"]
    warm_op = _build_sparse_ht_op(warm_scene, 4, warm_ids)
    warm_ens, _ = initialize_ensemble(warm_ids, 4, priors, crop, random.Random(1), scenes=[warm_scene], return_array=True)
    warm_ens = forecast_step(warm_ens, priors, crop, random.Random(2), weather_day=weather_day, soil_context=soil, delta_days=1.0)
    warm_ens, _ = update_step_ht(warm_ens, warm_scene, warm_op, random.Random(3), node_ids=warm_ids)
    warm_ens, _ = update_step_proxy(warm_ens, warm_scene, None, random.Random(4), node_ids=warm_ids)
    del warm_ens, warm_op, warm_scene
    gc.collect()

    baseline_rss_mb, rss_source = _get_process_rss_mb()
    peak_rss_mb = baseline_rss_mb

    tier_specs: List[Tuple[str, int, int, bool]] = [
        ("reference_100", 10, 10, False),
        ("equivalence_400", 20, 20, False),
        ("intermediate_10k", 100, 100, False),
        ("comprehensive_67614", 354, 191, False),
    ]
    if include_100k:
        tier_specs.append(("large_parcel_100k", 250, 400, False))
    if include_500k_stress:
        tier_specs.append(("stress_500k_chunked", 500, 1000, True))

    tiers: List[Dict[str, Any]] = []
    for tier_name, n_rows, n_cols, use_streaming_tiles in tier_specs:
        gc.collect()
        rss_before_mb, _ = _get_process_rss_mb()
        n_nodes = int(n_rows) * int(n_cols)
        seed_base = 5000 + n_nodes

        if not use_streaming_tiles:
            node_ids = [f"mz_{i:06d}" for i in range(n_nodes)] if n_nodes <= 10_000 else [f"n{i}" for i in range(n_nodes)]
            scene = _build_prod_scene(n_rows, n_cols, tier_name)
            op_ht = _build_sparse_ht_op(scene, n_nodes, node_ids)

            def _run_single_pass(measure_stats: bool = True) -> Tuple[float, float, float, float, int, str, float, Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
                ens_ht, _ = initialize_ensemble(
                    node_ids=node_ids,
                    n_ensemble=n_ens_int,
                    priors=priors,
                    crop_context=crop,
                    rng=random.Random(seed_base),
                    scenes=[scene],
                    return_array=True,
                )

                # 1. Forecast step latency
                t_fc0 = _time.perf_counter_ns()
                ens_ht = forecast_step(
                    ens_ht,
                    priors,
                    crop,
                    random.Random(seed_base + 1),
                    scenes=[scene],
                    weather_day=weather_day,
                    soil_context=soil,
                    process_day="2026-07-01",
                    delta_days=1.0,
                )
                fc_ms = (_time.perf_counter_ns() - t_fc0) / 1_000_000.0

                # 2a. Assimilation update latency: ht_per_pixel sparse operator (single live cube)
                t_ht0 = _time.perf_counter_ns()
                ens_ht, _ = update_step_ht(
                    ens_ht, scene, op_ht, random.Random(seed_base + 2), node_ids=node_ids,
                )
                ens_ht = clamp_ensemble(ens_ht)
                ht_elapsed_ms = (_time.perf_counter_ns() - t_ht0) / 1_000_000.0

                # 3. Posterior statistics & serialization overhead
                t_ser0 = _time.perf_counter_ns()
                vec_ht_stats_out: Optional[Dict[str, Any]] = None
                if n_nodes <= 10_000:
                    stats_ht = compute_ensemble_statistics(ens_ht, node_ids)
                    p_bytes = len(json.dumps(stats_ht, separators=(",", ":")).encode("utf-8"))
                    s_mode = "full_dict_json"
                    if measure_stats and n_nodes <= 400:
                        vec_ht_stats_out = stats_ht
                else:
                    means_arr = np.mean(ens_ht, axis=1)
                    sigmas_arr = np.std(ens_ht, axis=1, ddof=1)
                    p_bytes = _compact_summary_json_bytes(means_arr, sigmas_arr)
                    s_mode = "compact_array_stats_json"
                    del means_arr, sigmas_arr
                ser_elapsed_ms = (_time.perf_counter_ns() - t_ser0) / 1_000_000.0
                rss_ht_mb, _ = _get_process_rss_mb()

                # Release ht cube before proxy pass so peak memory reflects one live production cube
                del ens_ht
                gc.collect()

                # 2b. Assimilation update latency: proxy_mean_level on identical prior forecast
                ens_px, _ = initialize_ensemble(
                    node_ids=node_ids,
                    n_ensemble=n_ens_int,
                    priors=priors,
                    crop_context=crop,
                    rng=random.Random(seed_base),
                    scenes=[scene],
                    return_array=True,
                )
                ens_px = forecast_step(
                    ens_px,
                    priors,
                    crop,
                    random.Random(seed_base + 1),
                    scenes=[scene],
                    weather_day=weather_day,
                    soil_context=soil,
                    process_day="2026-07-01",
                    delta_days=1.0,
                )
                t_px0 = _time.perf_counter_ns()
                ens_px, _ = update_step_proxy(
                    ens_px, scene, None, random.Random(seed_base + 3), node_ids=node_ids,
                )
                ens_px = clamp_ensemble(ens_px)
                px_elapsed_ms = (_time.perf_counter_ns() - t_px0) / 1_000_000.0
                vec_px_stats_out = (
                    compute_ensemble_statistics(ens_px, node_ids)
                    if (measure_stats and n_nodes <= 400) else None
                )
                rss_px_mb, _ = _get_process_rss_mb()
                del ens_px
                gc.collect()
                return (
                    fc_ms,
                    ht_elapsed_ms,
                    px_elapsed_ms,
                    ser_elapsed_ms,
                    p_bytes,
                    s_mode,
                    max(rss_ht_mb, rss_px_mb),
                    vec_ht_stats_out,
                    vec_px_stats_out,
                )

            if n_nodes <= 10_000:
                # 1. Uninstrumented wall-clock pass (no tracemalloc hook distortion)
                (
                    forecast_ms,
                    ht_ms,
                    proxy_ms,
                    serialization_ms,
                    payload_bytes,
                    serialization_mode,
                    rss_after_mb,
                    vec_ht_stats,
                    vec_px_stats,
                ) = _run_single_pass(measure_stats=True)

                # 2. Dedicated tracemalloc pass for peak Python+NumPy heap delta
                was_tracing = tracemalloc.is_tracing()
                if not was_tracing:
                    tracemalloc.start()
                tracemalloc.reset_peak()
                heap_base_bytes, _ = tracemalloc.get_traced_memory()
                _run_single_pass(measure_stats=False)
                _, heap_peak_bytes = tracemalloc.get_traced_memory()
                if not was_tracing:
                    tracemalloc.stop()
                peak_heap_delta_mb = max(0.0, float(heap_peak_bytes - heap_base_bytes)) / (1024.0 * 1024.0)
            else:
                was_tracing = tracemalloc.is_tracing()
                if not was_tracing:
                    tracemalloc.start()
                tracemalloc.reset_peak()
                heap_base_bytes, _ = tracemalloc.get_traced_memory()
                (
                    forecast_ms,
                    ht_ms,
                    proxy_ms,
                    serialization_ms,
                    payload_bytes,
                    serialization_mode,
                    rss_after_mb,
                    vec_ht_stats,
                    vec_px_stats,
                ) = _run_single_pass(measure_stats=False)
                _, heap_peak_bytes = tracemalloc.get_traced_memory()
                if not was_tracing:
                    tracemalloc.stop()
                peak_heap_delta_mb = max(0.0, float(heap_peak_bytes - heap_base_bytes)) / (1024.0 * 1024.0)

            peak_rss_mb = max(peak_rss_mb, rss_after_mb)

            # 4. Dict-reference numerical equivalence for <= 400 nodes
            dict_equiv: Optional[Dict[str, Any]] = None
            if n_nodes <= 400 and vec_ht_stats is not None and vec_px_stats is not None:
                dict_init, _ = initialize_ensemble(
                    node_ids=node_ids,
                    n_ensemble=n_ens_int,
                    priors=priors,
                    crop_context=crop,
                    rng=random.Random(seed_base),
                    scenes=[scene],
                    return_array=False,
                )
                dict_fc = forecast_step(
                    dict_init,
                    priors,
                    crop,
                    random.Random(seed_base + 1),
                    scenes=[scene],
                    weather_day=weather_day,
                    soil_context=soil,
                    process_day="2026-07-01",
                    delta_days=1.0,
                )
                dict_for_px = copy.deepcopy(dict_fc)

                t_rht0 = _time.perf_counter_ns()
                dict_ht, _ = _dict_reference_update_ht(dict_fc, scene, op_ht, node_ids)
                dict_ht = clamp_ensemble(dict_ht)
                ref_ht_ms = (_time.perf_counter_ns() - t_rht0) / 1_000_000.0
                ref_ht_stats = _dict_reference_statistics(dict_ht, node_ids)

                t_rpx0 = _time.perf_counter_ns()
                dict_px, _ = _dict_reference_update_proxy(dict_for_px, scene, node_ids)
                dict_px = clamp_ensemble(dict_px)
                ref_px_ms = (_time.perf_counter_ns() - t_rpx0) / 1_000_000.0
                ref_px_stats = _dict_reference_statistics(dict_px, node_ids)

                dict_equiv = {
                    "ht_max_abs_mean_diff": float(np.max(np.abs(
                        np.asarray([vec_ht_stats["means"][n] for n in node_ids])
                        - np.asarray([ref_ht_stats["means"][n] for n in node_ids])
                    ))),
                    "ht_max_abs_sigma_diff": float(np.max(np.abs(
                        np.asarray([vec_ht_stats["sigmas"][n] for n in node_ids])
                        - np.asarray([ref_ht_stats["sigmas"][n] for n in node_ids])
                    ))),
                    "proxy_max_abs_mean_diff": float(np.max(np.abs(
                        np.asarray([vec_px_stats["means"][n] for n in node_ids])
                        - np.asarray([ref_px_stats["means"][n] for n in node_ids])
                    ))),
                    "proxy_max_abs_sigma_diff": float(np.max(np.abs(
                        np.asarray([vec_px_stats["sigmas"][n] for n in node_ids])
                        - np.asarray([ref_px_stats["sigmas"][n] for n in node_ids])
                    ))),
                    "dict_ref_ht_ms": round(ref_ht_ms, 4),
                    "dict_ref_proxy_ms": round(ref_px_ms, 4),
                    "ht_speedup_vs_dict": round(ref_ht_ms / max(ht_ms, 1e-6), 4),
                    "proxy_speedup_vs_dict": round(ref_px_ms / max(proxy_ms, 1e-6), 4),
                }

            del op_ht, scene, node_ids
            gc.collect()
        else:
            # Bounded-memory streaming-tile execution at ENKF_NODE_BATCH_SIZE (8192)
            # without materializing full 500k x n_ens x 13 cube or Python dicts.
            batch_sz = ENKF_NODE_BATCH_SIZE
            full_tile_rows, full_tile_cols = 64, 128  # 64 * 128 == 8192
            assert full_tile_rows * full_tile_cols == batch_sz
            full_tile_ids = [f"t{i}" for i in range(batch_sz)]
            full_tile_scene = _build_prod_scene(full_tile_rows, full_tile_cols, f"{tier_name}_tile")
            full_tile_op = _build_sparse_ht_op(full_tile_scene, batch_sz, full_tile_ids)

            rem = n_nodes % batch_sz
            rem_scene = _build_prod_scene(1, rem, f"{tier_name}_rem") if rem > 0 else None
            rem_ids = [f"r{i}" for i in range(rem)] if rem > 0 else []
            rem_op = _build_sparse_ht_op(rem_scene, rem, rem_ids) if rem > 0 else None

            was_tracing = tracemalloc.is_tracing()
            if not was_tracing:
                tracemalloc.start()
            tracemalloc.reset_peak()
            heap_base_bytes, _ = tracemalloc.get_traced_memory()

            post_means = np.empty((n_nodes, N_STATES), dtype=np.float32)
            post_sigmas = np.empty((n_nodes, N_STATES), dtype=np.float32)
            forecast_ns = 0
            ht_ns = 0
            proxy_ns = 0
            ser_ns = 0

            chunk_idx = 0
            for start in range(0, n_nodes, batch_sz):
                end = min(start + batch_sz, n_nodes)
                chunk_n = end - start
                if chunk_n == batch_sz:
                    c_ids, c_scene, c_op = full_tile_ids, full_tile_scene, full_tile_op
                else:
                    c_ids, c_scene, c_op = rem_ids, rem_scene, rem_op

                c_seed = seed_base + chunk_idx * 17
                chunk_ens, _ = initialize_ensemble(
                    node_ids=c_ids,
                    n_ensemble=n_ens_int,
                    priors=priors,
                    crop_context=crop,
                    rng=random.Random(c_seed),
                    scenes=[c_scene],
                    return_array=True,
                )

                t0_ns = _time.perf_counter_ns()
                chunk_ens = forecast_step(
                    chunk_ens,
                    priors,
                    crop,
                    random.Random(c_seed + 1),
                    scenes=[c_scene],
                    weather_day=weather_day,
                    soil_context=soil,
                    process_day="2026-07-01",
                    delta_days=1.0,
                )
                forecast_ns += _time.perf_counter_ns() - t0_ns

                chunk_proxy = chunk_ens.copy()

                t1_ns = _time.perf_counter_ns()
                chunk_ht, _ = update_step_ht(
                    chunk_ens, c_scene, c_op, random.Random(c_seed + 2), node_ids=c_ids,
                )
                chunk_ht = clamp_ensemble(chunk_ht)
                ht_ns += _time.perf_counter_ns() - t1_ns

                t2_ns = _time.perf_counter_ns()
                chunk_px, _ = update_step_proxy(
                    chunk_proxy, c_scene, None, random.Random(c_seed + 3), node_ids=c_ids,
                )
                chunk_px = clamp_ensemble(chunk_px)
                proxy_ns += _time.perf_counter_ns() - t2_ns

                t3_ns = _time.perf_counter_ns()
                post_means[start:end] = np.mean(chunk_ht, axis=1, dtype=np.float64).astype(np.float32)
                post_sigmas[start:end] = np.std(chunk_ht, axis=1, ddof=1, dtype=np.float64).astype(np.float32)
                ser_ns += _time.perf_counter_ns() - t3_ns
                chunk_idx += 1

            t_json0 = _time.perf_counter_ns()
            payload_bytes = _compact_summary_json_bytes(post_means, post_sigmas)
            ser_ns += _time.perf_counter_ns() - t_json0
            serialization_mode = "compact_array_stats_json"

            forecast_ms = forecast_ns / 1_000_000.0
            ht_ms = ht_ns / 1_000_000.0
            proxy_ms = proxy_ns / 1_000_000.0
            serialization_ms = ser_ns / 1_000_000.0
            dict_equiv = None

            rss_after_mb, _ = _get_process_rss_mb()
            _, heap_peak_bytes = tracemalloc.get_traced_memory()
            if not was_tracing:
                tracemalloc.stop()
            peak_heap_delta_mb = max(0.0, float(heap_peak_bytes - heap_base_bytes)) / (1024.0 * 1024.0)
            peak_rss_mb = max(peak_rss_mb, rss_after_mb)

            del post_means, post_sigmas, full_tile_scene, full_tile_op, rem_scene, rem_op
            gc.collect()

        tiers.append({
            "tier": tier_name,
            "workload_classification": (
                "streaming_independent_tile_stress"
                if use_streaming_tiles
                else "full_parcel_materialized_enkf"
            ),
            "full_coupled_spatial_ensemble_materialized": not bool(use_streaming_tiles),
            "equivalent_to_concurrent_plot_throughput": False,
            "tile_halo_coupling": (
                "independent_tiles_zero_halo_stress_only"
                if use_streaming_tiles
                else "full_grid_coupled"
            ),
            "plot_shape": [int(n_rows), int(n_cols)],
            "n_nodes": n_nodes,
            "n_ensemble": n_ens_int,
            "chunked": bool(n_nodes > ENKF_NODE_BATCH_SIZE),
            "streaming_tile_chunked": bool(use_streaming_tiles),
            "forecast_step_ms": round(forecast_ms, 4),
            "assimilation_update_ms": {
                "ht_per_pixel": round(ht_ms, 4),
                "proxy_mean_level": round(proxy_ms, 4),
            },
            "serialization_stats_ms": round(serialization_ms, 4),
            "serialization_mode": serialization_mode,
            "serialized_payload_bytes": int(payload_bytes),
            "process_rss_mb": round(rss_after_mb, 3),
            "process_rss_delta_mb": round(rss_after_mb - rss_before_mb, 3),
            "peak_heap_delta_mb": round(peak_heap_delta_mb, 4),
            "dict_reference_compared": dict_equiv is not None,
            "dict_reference_equivalence": dict_equiv,
        })

    # Concurrent multi-plot throughput: run N plots on 1,000-node grids across threads
    c_rows, c_cols = int(concurrent_plot_shape[0]), int(concurrent_plot_shape[1])
    c_nodes = c_rows * c_cols
    c_n_plots = max(1, int(concurrent_plots))
    c_node_ids = [f"cp_{i:04d}" for i in range(c_nodes)]
    c_scenes = [_build_prod_scene(c_rows, c_cols, f"conc_{p}") for p in range(c_n_plots)]
    c_ops = [_build_sparse_ht_op(c_scenes[p], c_nodes, c_node_ids) for p in range(c_n_plots)]

    def _run_single_plot(plot_idx: int) -> int:
        s_local = c_scenes[plot_idx]
        o_local = c_ops[plot_idx]
        p_seed = 9000 + plot_idx * 101
        arr, _ = initialize_ensemble(
            node_ids=c_node_ids,
            n_ensemble=n_ens_int,
            priors=priors,
            crop_context=crop,
            rng=random.Random(p_seed),
            scenes=[s_local],
            return_array=True,
        )
        arr = forecast_step(
            arr,
            priors,
            crop,
            random.Random(p_seed + 1),
            scenes=[s_local],
            weather_day=weather_day,
            soil_context=soil,
            process_day="2026-07-01",
            delta_days=1.0,
        )
        arr, _ = update_step_ht(arr, s_local, o_local, random.Random(p_seed + 2), node_ids=c_node_ids)
        arr = clamp_ensemble(arr)
        stats = compute_ensemble_statistics(arr, c_node_ids)
        return len(stats["means"])

    t_conc0 = _time.perf_counter_ns()
    with concurrent.futures.ThreadPoolExecutor(max_workers=c_n_plots) as pool:
        conc_counts = list(pool.map(_run_single_plot, range(c_n_plots)))
    conc_elapsed_s = max((_time.perf_counter_ns() - t_conc0) / 1_000_000_000.0, 1e-6)
    conc_throughput = c_n_plots / conc_elapsed_s
    conc_rss_mb, _ = _get_process_rss_mb()
    peak_rss_mb = max(peak_rss_mb, conc_rss_mb)

    del c_scenes, c_ops, c_node_ids
    gc.collect()

    return {
        "node_batch_size": ENKF_NODE_BATCH_SIZE,
        "n_ensemble": n_ens_int,
        "rss_source": rss_source,
        "baseline_process_rss_mb": round(baseline_rss_mb, 3),
        "peak_process_rss_mb": round(peak_rss_mb, 3),
        "benchmark_scope_separation": {
            "materialized_parcel_tiers": [
                t["tier"] for t in tiers if t["workload_classification"] == "full_parcel_materialized_enkf"
            ],
            "streaming_independent_tile_stress_tiers": [
                t["tier"] for t in tiers if t["workload_classification"] == "streaming_independent_tile_stress"
            ],
            "concurrent_plot_throughput_nodes_per_plot": c_nodes,
            "conflation_prohibited_note": (
                f"concurrent_plot_throughput_plots_per_sec is measured exclusively on {c_nodes}-node plots "
                "and is NOT equivalent to 67,614-node or 500,000-node parcel throughput."
            ),
        },
        "concurrent_plot_throughput_plots_per_sec": round(conc_throughput, 4),
        "concurrent_plot_throughput": {
            "workload_classification": "concurrent_small_parcel_throughput",
            "n_plots": c_n_plots,
            "plot_shape": [c_rows, c_cols],
            "nodes_per_plot": c_nodes,
            "n_nodes_per_plot": c_nodes,
            "n_ensemble": n_ens_int,
            "completed_node_counts": conc_counts,
            "wall_time_ms": round(conc_elapsed_s * 1000.0, 4),
            "concurrent_plot_throughput_plots_per_sec": round(conc_throughput, 4),
            "equivalent_to_500k_node_plots_per_sec": False,
            "process_rss_mb": round(conc_rss_mb, 3),
        },
        "tiers": tiers,
    }


def verify_spatial_tile_partition_invariance(
    n_nodes: int = 400,
    tile_sizes: Tuple[int, ...] = (400, 100, 50),
    n_members: int = 20,
    halo_radius: int = 0,
    seed: int = 42,
) -> Dict[str, Any]:
    """Verify exact numerical invariance of EnKF propagation + H_t assimilation across spatial tile partitions.

    Runs the real array-native spatial ensemble filter (``forecast_step`` -> ``update_step_ht`` ->
    ``clamp_ensemble``) on the EXACT SAME physical parcel ensemble and spatially varying observation
    vector under:
      1. Full-grid execution (single partition of ``n_nodes``), and
      2. Multi-tile partitions for every ``tile_size`` in ``tile_sizes``.

    For ``halo_radius == 0``, verifies exact invariance (``max_abs_mean_diff < 1e-10`` and
    ``max_abs_std_diff < 1e-10``) under local diagonal observation operators and node-indexed
    deterministic process noise. For ``halo_radius > 0``, builds a genuine non-local band-stencil
    ``H_matrix`` of half-width ``halo_radius`` coupling nodes across tile boundaries, pads each
    tile with a state halo of width ``2 * halo_radius`` (pixel halo ``>= halo_radius``), trims the
    halo after assimilation, and verifies exact ``< 1e-10`` continuity across tile boundaries.
    """
    from datetime import timezone
    from types import SimpleNamespace
    from scipy import sparse

    from ..geometry.support_contract import build_scene_valid_support

    n_total = max(4, int(n_nodes))
    n_ens = max(4, int(n_members))
    r_halo = max(0, int(halo_radius))
    seed_int = int(seed)

    t0 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    weather_day = {
        "precipitation_mm": 3.0,
        "et0_mm": 4.2,
        "temp_max_c": 31.0,
        "temp_mean_c": 22.0,
        "humidity_mean_pct": 60.0,
        "solar_radiation_mj_m2": 20.5,
    }
    soil = {"field_capacity": 0.34, "wilting_point": 0.13, "rooting_depth_m": 0.45}
    crop = {"crop_coefficient": 1.05}
    priors = {"layer2": {"usable_as_prior": True, "growth_position": 0.55}}

    all_node_ids = [f"mz_{i:05d}" for i in range(n_total)]
    init_ens, _ = initialize_ensemble(
        node_ids=all_node_ids,
        n_ensemble=n_ens,
        priors=priors,
        crop_context=crop,
        rng=random.Random(seed_int),
        return_array=True,
    )

    # Spatially varying observation vectors over all n_total pixels
    obs_rng = np.random.default_rng(seed_int + 17)
    x_coord = np.linspace(-1.0, 1.0, n_total, dtype=float)
    ndvi_profile = np.clip(0.62 + 0.10 * np.sin(3.0 * x_coord) + obs_rng.uniform(-0.015, 0.015, n_total), 0.20, 0.88)
    b04_vec = np.full(n_total, 0.11, dtype=float) + obs_rng.uniform(-0.004, 0.004, n_total)
    b08_vec = b04_vec * (1.0 + ndvi_profile) / np.maximum(0.05, 1.0 - ndvi_profile)
    b05_vec = np.full(n_total, 0.15, dtype=float) + 0.01 * np.cos(2.0 * x_coord)
    b06_vec = np.full(n_total, 0.25, dtype=float) + 0.015 * np.sin(2.0 * x_coord)
    b8a_vec = b08_vec * 0.96
    b11_vec = np.full(n_total, 0.19, dtype=float) + 0.02 * np.cos(4.0 * x_coord)
    b12_vec = np.full(n_total, 0.13, dtype=float) + 0.01 * np.sin(4.0 * x_coord)

    def _build_slice_scene(s_idx: int, e_idx: int, tag: str) -> Any:
        length = e_idx - s_idx
        scene = SimpleNamespace(
            scene_id=f"tile_inv_{tag}",
            sensor="S2",
            acquisition_time=t0,
            crs="EPSG:32631",
            transform=(500000.0 + s_idx * 10.0, 10.0, 0.0, 4000000.0, 0.0, -10.0),
            width=length,
            height=1,
            source_reality="real_raster",
            real_provider_product=True,
            cloud_fraction=0.05,
            valid_fraction=1.0,
            crop_stage="vegetative",
            temporal_aggregation_days=1.0,
            bands={
                "B04": b04_vec[s_idx:e_idx].reshape(1, length).copy(),
                "B08": b08_vec[s_idx:e_idx].reshape(1, length).copy(),
                "B05": b05_vec[s_idx:e_idx].reshape(1, length).copy(),
                "B06": b06_vec[s_idx:e_idx].reshape(1, length).copy(),
                "B8A": b8a_vec[s_idx:e_idx].reshape(1, length).copy(),
                "B11": b11_vec[s_idx:e_idx].reshape(1, length).copy(),
                "B12": b12_vec[s_idx:e_idx].reshape(1, length).copy(),
            },
            masks={
                "SCL": np.full((1, length), 4, dtype=np.int16),
                "DATAMASK": np.ones((1, length), dtype=np.uint8),
            },
            valid_support=None,
            valid_support_hash="",
        )
        build_scene_valid_support(scene)
        return scene

    # Build sparse observation operator H_full (local diagonal if halo_radius==0, else band stencil)
    if r_halo == 0:
        h_full = sparse.eye(n_total, format="csr", dtype=float)
    else:
        offsets = list(range(-r_halo, r_halo + 1))
        diags_data = []
        for off in offsets:
            weight = 1.0 / (1.0 + abs(off))
            diags_data.append(np.full(n_total - abs(off), weight, dtype=float))
        h_raw = sparse.diags(diags_data, offsets=offsets, shape=(n_total, n_total), format="csr", dtype=float)
        row_sums = np.asarray(h_raw.sum(axis=1)).reshape(-1)
        h_full = (sparse.diags(1.0 / np.maximum(row_sums, 1e-12), format="csr") @ h_raw).tocsr()

    # Deterministic per-node RNG seeds so stochastic process noise is invariant to tile partitioning
    all_node_seeds = [seed_int * 1_000_003 + idx * 97 + 13 for idx in range(n_total)]

    def _run_window(s_idx: int, e_idx: int, tag: str) -> Tuple[np.ndarray, List[Dict[str, Any]]]:
        w_scene = _build_slice_scene(s_idx, e_idx, tag)
        w_ids = all_node_ids[s_idx:e_idx]
        w_h = h_full[s_idx:e_idx, s_idx:e_idx].tocsr()
        w_op = SimpleNamespace(
            scene_id=w_scene.scene_id,
            source_crs=w_scene.crs,
            valid_support_hash=w_scene.valid_support_hash,
            target_resolution_m=10,
            H_matrix=w_h,
            node_ids=w_ids,
            registration_uncertainty_m=0.0,
        )
        w_ens = forecast_step(
            init_ens[s_idx:e_idx].copy(),
            priors,
            crop,
            random.Random(seed_int + 1),
            scenes=[w_scene],
            weather_day=weather_day,
            soil_context=soil,
            process_day="2026-07-01",
            delta_days=1.0,
            per_node_rng_seeds=all_node_seeds[s_idx:e_idx],
        )
        w_ens, w_reports = update_step_ht(
            w_ens,
            w_scene,
            w_op,
            random.Random(seed_int + 2),
            node_ids=w_ids,
        )
        return clamp_ensemble(w_ens), w_reports

    # Full-grid reference execution
    ref_post, ref_reports = _run_window(0, n_total, "full_ref")
    ref_mean = np.mean(ref_post, axis=1)
    ref_std = np.std(ref_post, axis=1, ddof=1)

    # Exact causal domain-of-dependence for M sequential localized H^T H updates of radius r:
    # each observation pass propagates boundary coupling by 2 * r nodes, so M sequential passes
    # require state_halo = 2 * r * M (which is 0 when r == 0).
    n_applied_obs = max(1, sum(1 for rep in ref_reports if rep.get("update_applied") is True))
    state_halo = 2 * r_halo * n_applied_obs

    partitions: List[Dict[str, Any]] = []
    global_max_mean_diff = 0.0
    global_max_std_diff = 0.0

    for ts_raw in tile_sizes:
        tile_sz = max(1, min(n_total, int(ts_raw)))
        stitched = np.empty_like(ref_post)
        n_tiles = 0
        for start in range(0, n_total, tile_sz):
            end = min(start + tile_sz, n_total)
            ext_start = max(0, start - state_halo)
            ext_end = min(n_total, end + state_halo)
            tile_post, _ = _run_window(ext_start, ext_end, f"ts{tile_sz}_t{n_tiles}")
            inner_s = start - ext_start
            inner_e = inner_s + (end - start)
            stitched[start:end] = tile_post[inner_s:inner_e]
            n_tiles += 1

        tile_mean = np.mean(stitched, axis=1)
        tile_std = np.std(stitched, axis=1, ddof=1)
        mean_diff = float(np.max(np.abs(tile_mean - ref_mean)))
        std_diff = float(np.max(np.abs(tile_std - ref_std)))
        global_max_mean_diff = max(global_max_mean_diff, mean_diff)
        global_max_std_diff = max(global_max_std_diff, std_diff)
        equiv = bool(mean_diff < 1e-10 and std_diff < 1e-10)
        partitions.append({
            "tile_size": tile_sz,
            "n_tiles": n_tiles,
            "halo_radius": r_halo,
            "state_halo_width": state_halo,
            "max_abs_mean_diff": mean_diff,
            "max_abs_std_diff": std_diff,
            "numerically_equivalent": equiv,
        })

    return {
        "n_nodes": n_total,
        "n_members": n_ens,
        "halo_radius": r_halo,
        "state_halo_width": state_halo,
        "seed": seed_int,
        "tile_sizes": [int(t) for t in tile_sizes],
        "all_partitions_equivalent": all(p["numerically_equivalent"] for p in partitions),
        "max_abs_mean_diff": global_max_mean_diff,
        "max_abs_std_diff": global_max_std_diff,
        "partitions": partitions,
        "halo_coupling_requirements": {
            "zero_halo_valid_for": (
                "Local diagonal or tile-contained observation operators H_matrix with node-local "
                "physical dynamics and node-indexed deterministic process-noise RNG."
            ),
            "nonlocal_operator_halo_requirement": (
                "Non-local observation footprints of radius r require pixel halo >= r and state "
                "halo >= 2*r*M across M sequential localized observation passes (discarding halo "
                "margins after update) to guarantee exact seam-free continuity across tile boundaries."
            ),
            "nonlocal_covariance_and_graph_reg_requirement": (
                "Global non-local background covariance localization or k-step graph-Laplacian "
                "regularization requires halo exchange of at least the localization radius / k graph hops."
            ),
            "streaming_independent_tile_stress_scope": (
                "500,000-node zero-halo streaming tile stress tests validate bounded memory and kernel "
                "throughput for independent tiles only; coupled global spatial assimilation requires halo exchange."
            ),
        },
    }

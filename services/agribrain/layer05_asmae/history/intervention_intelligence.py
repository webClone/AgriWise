"""Causal Event & Intervention Intelligence Evaluator (ASMAE V4-C / V4.1).

Evaluates confirmed agronomic management interventions, meteorological forcing shocks,
and unexplained biophysical state anomalies under strict fail-closed bitemporal causality
(``<= min(valid_time_T, knowledge_cutoff_K)``), counterfactual no-intervention
baselines, confounder auditing, and rigorous 5-level epistemic discipline.

Key scientific guarantees (V4-P1-05):
  - Zero future leakage & fail-closed timestamps: under ``strict_bitemporal=True``
    (default), trajectory steps require explicit ``committed_at <= K``, weather records
    require explicit ``available_at <= K``, and management events require explicit
    knowledge timestamps (``knowledge_time`` / ``known_from`` / ``recorded_at`` /
    ``createdAt`` ``<= K``) — never falling back to physical event dates.
  - Explicit confirmation required: missing/blank or unconfirmed management statuses
    are NEVER defaulted to ``"applied"``; they are routed transparently to
    ``unconfirmed_or_inferred_events`` with ``epistemic_classification="inferred"``.
  - Explicit 5-level epistemic taxonomy on every record:
    ``detected`` | ``inferred`` | ``consistent`` | ``confirmed`` | ``causally_validated``.
  - Verified experimental identification required for causal proof: a bare
    ``is_randomized_control_trial=True`` boolean is rejected with
    ``"unverified_rct_flag_rejected"`` unless complete audited RCT protocol metadata
    is verified and no active confounders exist.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

CONTRACT_VERSION = "asmae_intervention_intelligence_v4"

EPISTEMIC_TAXONOMY: Tuple[str, ...] = (
    "detected",
    "inferred",
    "consistent",
    "confirmed",
    "causally_validated",
)

COMPETING_HYPOTHESIS_CATALOG: Tuple[str, ...] = (
    "rainfall_pulse",
    "irrigation_event",
    "phenological_transition",
    "heat_or_drought_stress",
    "disease_or_pest_pressure",
    "nutrient_deficiency",
    "harvest_or_tillage_management",
)

PHYSICAL_CHANGE_MODALITIES: Tuple[str, ...] = (
    "spectral",
    "sar",
    "thermal",
    "hydrological",
    "structural",
)

EVENT_LIFECYCLE_HORIZONS_DAYS: Tuple[int, ...] = (7, 14, 30)

_CONFIRMED_MGMT_STATUSES: frozenset[str] = frozenset({
    "applied",
    "confirmed",
    "completed",
    "executed",
    "verified",
})

_IGNORED_MGMT_STATUSES: frozenset[str] = frozenset({
    "planned",
    "cancelled",
    "canceled",
    "draft",
    "proposed",
    "pending",
    "failed",
})

_DISALLOWED_RCT_TOKENS: frozenset[str] = frozenset({
    "mock",
    "fake",
    "stub",
    "synthetic",
    "dummy",
    "placeholder",
    "todo",
    "none",
    "null",
    "unverified",
})

_HEX_RE = re.compile(r"^[0-9a-fA-F]{16,}$")
_SHA256_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")
_SIGNED_TOKEN_RE = re.compile(
    r"^(?:sig|ed25519|ecdsa|hmac-sha256|rsa-sha256):[A-Za-z0-9_\-+=/]{16,}$"
)

_PRIMARY_CHANNELS: Tuple[str, ...] = ("ndvi", "ndmi", "sar_vv")

_CHANNEL_WB_COEFF: Dict[str, Tuple[float, float]] = {
    # (sensitivity per mm of net water balance, max absolute wb effect)
    "ndvi": (0.0008, 0.04),
    "ndmi": (0.0014, 0.06),
    "sar_vv": (0.0012, 0.05),
}

_NEGATIVE_EXPECTED_INTERVENTIONS: frozenset[str] = frozenset({
    "harvest",
    "pruning",
    "tillage",
})

_EPISTEMIC_DISCLAIMER = (
    "Pre/post satellite comparisons with weather-driven counterfactual baselines are "
    "observational diagnostics only. Observational consistency with an expected biophysical "
    "response does NOT constitute causal proof without a randomized untreated control plot."
)


def _parse_utc(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, date):
        return datetime(raw.year, raw.month, raw.day, tzinfo=timezone.utc)
    txt = str(raw).strip()
    if not txt:
        return None
    if len(txt) == 10 and txt[4] == "-" and txt[7] == "-":
        txt = f"{txt}T00:00:00+00:00"
    elif txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _normalize_source(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return "unknown"
    if "s2" in s or "sentinel2" in s or "sentinel-2" in s:
        return "sentinel2"
    if "s1" in s or "sentinel1" in s or "sentinel-1" in s:
        return "sentinel1"
    if "landsat" in s:
        return "landsat"
    if "planet" in s:
        return "planet"
    return s


def _normalize_management_type(raw_type: str) -> Optional[str]:
    t = str(raw_type or "").strip().lower()
    if not t:
        return None
    if "irrig" in t or "water" in t:
        return "irrigation"
    if "fert" in t or "nutri" in t or "nitrogen" in t or "urea" in t or "npk" in t:
        return "fertilization"
    if "harvest" in t or "reap" in t or "pick" in t:
        return "harvest"
    if "till" in t or "plow" in t or "plough" in t or "disc" in t or "cultivat" in t:
        return "tillage"
    if "prun" in t or "trim" in t or "thin" in t or "topp" in t:
        return "pruning"
    return None


def _extract_weather_precip(row: Mapping[str, Any]) -> Optional[float]:
    for k in ("precipitation_mm", "precipitation", "precip", "rain_mm", "rain"):
        v = _finite_float(row.get(k))
        if v is not None:
            return v
    return None


def _extract_weather_et0(row: Mapping[str, Any]) -> Optional[float]:
    for k in ("et0_mm", "et0", "reference_et0_mm"):
        v = _finite_float(row.get(k))
        if v is not None:
            return v
    return None


def _extract_weather_tmax(row: Mapping[str, Any]) -> Optional[float]:
    for k in ("temp_max_c", "temp_max", "tmax_c", "tmax", "temperature_max"):
        v = _finite_float(row.get(k))
        if v is not None:
            return v
    return None


def _extract_obs_channels(step: Mapping[str, Any]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    obs_ch = step.get("obs_channels")
    if isinstance(obs_ch, Mapping):
        for ch in _PRIMARY_CHANNELS:
            v = _finite_float(obs_ch.get(ch))
            if v is not None:
                out[ch] = v
    metrics = step.get("raw_metrics") or step.get("metrics") or {}
    if isinstance(metrics, Mapping):
        if "ndvi" not in out:
            for k in ("ndvi", "ndvi_mean"):
                v = _finite_float(metrics.get(k))
                if v is not None:
                    out["ndvi"] = v
                    break
        if "ndmi" not in out:
            for k in ("ndmi", "ndmi_mean"):
                v = _finite_float(metrics.get(k))
                if v is not None:
                    out["ndmi"] = v
                    break
        if "sar_vv" not in out:
            for k in ("sar_vv", "vv_norm", "vv_mean_db"):
                v = _finite_float(metrics.get(k))
                if v is not None:
                    out["sar_vv"] = v
                    break
    return out


def _extract_state_means(step: Mapping[str, Any]) -> Dict[str, float]:
    for key in ("posterior_state_means", "state_means", "prior_state_means"):
        sm = step.get(key)
        if isinstance(sm, Mapping) and sm:
            return {
                str(k): float(v)
                for k, v in sm.items()
                if _finite_float(v) is not None
            }
    return {}


def _has_disallowed_rct_token(val: str) -> bool:
    low = val.strip().lower()
    if not low:
        return True
    parts = re.split(r"[^a-z0-9]+", low)
    return any(p in _DISALLOWED_RCT_TOKENS for p in parts if p)


def _is_valid_rct_assignment_hash(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    clean = raw.strip()
    if not clean or _has_disallowed_rct_token(clean):
        return False
    if _SHA256_RE.match(clean) or _HEX_RE.match(clean) or _SIGNED_TOKEN_RE.match(clean):
        return True
    return False


def _verify_rct_identification(
    control_plot_data: Optional[Mapping[str, Any]],
) -> Tuple[bool, bool, List[str]]:
    """Verify full audited experimental RCT identification metadata (V4-P1-05).

    Returns ``(rct_verified, bare_flag_rejected, reasons)``.
    A bare ``is_randomized_control_trial=True`` boolean without complete verified
    protocol metadata is ALWAYS rejected with ``bare_flag_rejected=True``.
    """
    if not isinstance(control_plot_data, Mapping):
        return False, False, []
    if control_plot_data.get("is_randomized_control_trial") is not True:
        return False, False, []

    reasons: List[str] = []

    protocol_id = str(control_plot_data.get("rct_protocol_id") or "").strip()
    if not protocol_id or _has_disallowed_rct_token(protocol_id):
        reasons.append("missing_or_invalid_rct_protocol_id")

    assign_hash = control_plot_data.get("randomization_assignment_hash")
    if not _is_valid_rct_assignment_hash(assign_hash):
        reasons.append("missing_or_invalid_randomization_assignment_hash")

    control_plot_id = str(control_plot_data.get("untreated_control_plot_id") or "").strip()
    if not control_plot_id or _has_disallowed_rct_token(control_plot_id):
        reasons.append("missing_or_invalid_untreated_control_plot_id")

    if control_plot_data.get("control_worldline_verified") is not True:
        reasons.append("control_worldline_not_verified")

    audit_ref = str(control_plot_data.get("independent_audit_ref") or "").strip()
    if not audit_ref or _has_disallowed_rct_token(audit_ref):
        reasons.append("missing_or_invalid_independent_audit_ref")

    if reasons:
        return False, True, reasons
    return True, False, []


class CausalInterventionEvaluator:
    """Bitemporal causal event, intervention counterfactual & confounder auditor (V4-C / V4.1)."""

    def __init__(
        self,
        *,
        heavy_rain_mm: float = 15.0,
        heatwave_tmax_c: float = 35.0,
        dry_spell_days: int = 14,
        rain_confounder_mm: float = 8.0,
        post_window_min_days: int = 3,
        post_window_max_days: int = 21,
        vigor_drop_threshold: float = -0.08,
        rzw_depletion_threshold: float = -0.05,
        canopy_water_surge_threshold: float = 0.06,
    ) -> None:
        self.heavy_rain_mm = float(heavy_rain_mm)
        self.heatwave_tmax_c = float(heatwave_tmax_c)
        self.dry_spell_days = int(dry_spell_days)
        self.rain_confounder_mm = float(rain_confounder_mm)
        self.post_window_min_days = int(post_window_min_days)
        self.post_window_max_days = int(post_window_max_days)
        self.vigor_drop_threshold = float(vigor_drop_threshold)
        self.rzw_depletion_threshold = float(rzw_depletion_threshold)
        self.canopy_water_surge_threshold = float(canopy_water_surge_threshold)

    def evaluate_interventions_and_events(
        self,
        *,
        trajectory: Sequence[Mapping[str, Any]],
        daily_weather: Optional[Mapping[str, Mapping[str, Any]]] = None,
        management_events: Optional[Sequence[Any]] = None,
        valid_time_T: Any,
        knowledge_cutoff_K: Any,
        event_memory: Optional[Mapping[str, Any]] = None,
        soil_context: Optional[Mapping[str, Any]] = None,
        control_plot_data: Optional[Mapping[str, Any]] = None,
        strict_bitemporal: bool = True,
        prior_event_history: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Evaluate interventions, forcing shocks, and state anomalies causally up to min(T, K)."""
        t_dt = _parse_utc(valid_time_T)
        k_dt = _parse_utc(knowledge_cutoff_K)
        if t_dt is None or k_dt is None:
            raise ValueError("Both valid_time_T and knowledge_cutoff_K must be valid UTC timestamps")
        eff_cutoff = min(t_dt, k_dt)
        eff_cutoff_day = eff_cutoff.date()
        strict = bool(strict_bitemporal)
        prior_history_index = self._index_prior_event_history(prior_event_history)

        # 1. Strictly fail-closed bitemporal filtering (<= min(T, K), knowledge timestamps <= K)
        filtered_traj, traj_excluded = self._filter_trajectory(
            trajectory, eff_cutoff=eff_cutoff, k_dt=k_dt, strict_bitemporal=strict
        )
        filtered_weather, weather_excluded = self._filter_weather(
            daily_weather, eff_cutoff_day=eff_cutoff_day, k_dt=k_dt, strict_bitemporal=strict
        )
        confirmed_mgmt, unconfirmed_or_inferred_events, mgmt_excluded = self._filter_management_events(
            management_events, eff_cutoff=eff_cutoff, k_dt=k_dt, strict_bitemporal=strict
        )
        excluded_bitemporal_events: List[Dict[str, Any]] = (
            traj_excluded + weather_excluded + mgmt_excluded
        )
        filtered_memory_events = self._filter_event_memory(event_memory, eff_cutoff=eff_cutoff)

        # 2. Detect meteorological shocks strictly within <= eff_cutoff_day
        meteo_shocks = self._detect_meteorological_shocks(
            filtered_weather,
            filtered_traj=filtered_traj,
            eff_cutoff=eff_cutoff,
            control_plot_data=control_plot_data,
        )

        # 3. Evaluate confirmed management interventions with counterfactual baseline & confounder audit
        evaluated_interventions: List[Dict[str, Any]] = []
        for idx, mgmt in enumerate(confirmed_mgmt, start=1):
            ev_res = self._evaluate_single_event(
                event_id=mgmt["event_id"] or f"mgmt_{mgmt['intervention_type']}_{idx:03d}",
                event_type=mgmt["intervention_type"],
                epistemic_class="agronomic_event_confirmed",
                event_dt=mgmt["event_dt"],
                amount_mm=mgmt.get("amount_mm"),
                filtered_traj=filtered_traj,
                filtered_weather=filtered_weather,
                eff_cutoff=eff_cutoff,
                soil_context=soil_context,
                control_plot_data=control_plot_data,
                is_rainfall_pulse=False,
            )
            active_confs = [
                c for c in ev_res.get("confounders_detected") or []
                if c not in ("no_untreated_control_plot_counterfactual", "unverified_rct_flag_rejected")
            ]
            pre_steps = [pt for pt in filtered_traj if pt["acq_dt"] <= mgmt["event_dt"]]
            prior_step = pre_steps[-1] if pre_steps else None
            prev2_step = pre_steps[-2] if len(pre_steps) >= 2 else None
            ev_primary_var = ev_res.get("primary_channel") or (
                "canopy_water" if mgmt["intervention_type"] == "irrigation" else "vigor"
            )
            ev_delta = 0.0
            ev_elapsed = 1.0
            if ev_primary_var in (ev_res.get("observed_delta") or {}):
                ev_delta = float(ev_res["observed_delta"][ev_primary_var])
                pre_t = _parse_utc((ev_res.get("pre_event_obs") or {}).get("acquisition_time"))
                post_t = _parse_utc((ev_res.get("post_event_obs") or {}).get("acquisition_time"))
                if pre_t is not None and post_t is not None:
                    ev_elapsed = max(1.0, (post_t - pre_t).total_seconds() / 86400.0)
            elif prior_step is not None and prev2_step is not None:
                pv1 = prior_step["obs_channels"].get(ev_primary_var, prior_step["state_means"].get(ev_primary_var))
                pv0 = prev2_step["obs_channels"].get(ev_primary_var, prev2_step["state_means"].get(ev_primary_var))
                if pv1 is not None and pv0 is not None:
                    ev_delta = float(pv1 - pv0)
                    ev_elapsed = max(1.0, (prior_step["acq_dt"] - prev2_step["acq_dt"]).total_seconds() / 86400.0)

            ev_obs_ids = list(mgmt.get("source_observation_ids") or ())
            if not ev_obs_ids and prior_step is not None and prior_step.get("scene_id"):
                ev_obs_ids = [str(prior_step["scene_id"])]
            ev_spatial_sig = mgmt.get("spatial_support_signature") or (
                prior_step.get("spatial_support_signature") if prior_step is not None else None
            )
            ev_key = self._make_event_key(
                mgmt["intervention_type"],
                mgmt["event_dt"],
                acquisition_time=mgmt["event_dt"].isoformat(),
                source_observation_ids=ev_obs_ids,
                spatial_support_signature=ev_spatial_sig,
                event_slot=mgmt.get("event_slot"),
            )
            ev_res["event_key"] = ev_key
            ev_res["event_lifecycle"] = self._build_structured_event_lifecycle(
                event_id=ev_res["event_id"],
                event_type=mgmt["intervention_type"],
                event_category="confirmed_intervention",
                event_dt=mgmt["event_dt"],
                prior_dt=prior_step["acq_dt"] if prior_step is not None else None,
                variable_or_channel=str(ev_primary_var),
                delta=ev_delta,
                prior_scoring_delta=0.0,
                elapsed_days=ev_elapsed,
                prior_step=prior_step,
                event_step=prior_step,
                filtered_traj=filtered_traj,
                filtered_weather=filtered_weather,
                eff_cutoff=eff_cutoff,
                soil_context=soil_context,
                confounded=bool(active_confs),
                confirmed_management_type=mgmt["intervention_type"],
                prior_history_index=prior_history_index,
                source_observation_ids=ev_obs_ids,
                spatial_support_signature=ev_spatial_sig,
                event_slot=mgmt.get("event_slot"),
            )
            evaluated_interventions.append(ev_res)

        # 4. Detect unexplained biophysical state anomalies (no confirmed management explanation)
        detected_anomalies = self._detect_unexplained_anomalies(
            filtered_traj=filtered_traj,
            confirmed_mgmt=confirmed_mgmt,
            filtered_weather=filtered_weather,
            eff_cutoff=eff_cutoff,
            soil_context=soil_context,
            prior_history_index=prior_history_index,
        )

        # 4b. Collect all 6-stage structured event lifecycles & Stage-6 transferable learning signals
        structured_event_lifecycles: List[Dict[str, Any]] = []
        transferable_learning_signals: List[Dict[str, Any]] = []
        for item in evaluated_interventions + detected_anomalies:
            lc = item.get("event_lifecycle")
            if isinstance(lc, Mapping):
                structured_event_lifecycles.append(dict(lc))
                sig = lc.get("stage_6_transferable_learning_signals")
                if isinstance(sig, Mapping):
                    transferable_learning_signals.append(dict(sig))

        # 5. Summary counts & 5-level epistemic taxonomy breakdown
        verdict_counts: Dict[str, int] = {}
        confounded_count = 0
        for item in evaluated_interventions:
            v = str(item.get("hypothesis_verdict") or "unknown")
            verdict_counts[v] = verdict_counts.get(v, 0) + 1
            active_confs = [
                c for c in item.get("confounders_detected") or []
                if c not in ("no_untreated_control_plot_counterfactual", "unverified_rct_flag_rejected")
            ]
            if active_confs:
                confounded_count += 1

        shock_counts: Dict[str, int] = {}
        for sh in meteo_shocks:
            st = str(sh.get("shock_type") or "unknown")
            shock_counts[st] = shock_counts.get(st, 0) + 1

        anomaly_counts: Dict[str, int] = {}
        for an in detected_anomalies:
            at = str(an.get("anomaly_type") or "unknown")
            anomaly_counts[at] = anomaly_counts.get(at, 0) + 1

        by_epistemic_classification: Dict[str, int] = {lvl: 0 for lvl in EPISTEMIC_TAXONOMY}
        for rec in (
            evaluated_interventions
            + unconfirmed_or_inferred_events
            + meteo_shocks
            + detected_anomalies
        ):
            cls_val = str(rec.get("epistemic_classification") or "")
            if cls_val in by_epistemic_classification:
                by_epistemic_classification[cls_val] += 1

        summary_counts = {
            "filtered_trajectory_steps": len(filtered_traj),
            "filtered_weather_days": len(filtered_weather),
            "confirmed_interventions_evaluated": len(evaluated_interventions),
            "confounded_interventions_count": confounded_count,
            "meteorological_shocks_count": len(meteo_shocks),
            "unexplained_anomalies_count": len(detected_anomalies),
            "structured_event_lifecycles_count": len(structured_event_lifecycles),
            "transferable_learning_signals_count": len(transferable_learning_signals),
            "event_memory_causal_events_count": len(filtered_memory_events),
            "excluded_bitemporal_count": len(excluded_bitemporal_events),
            "excluded_unconfirmed_count": len(unconfirmed_or_inferred_events),
            "by_verdict": verdict_counts,
            "by_shock_type": shock_counts,
            "by_anomaly_type": anomaly_counts,
            "by_epistemic_class": {
                "agronomic_event_confirmed": len(evaluated_interventions),
                "meteorological_forcing_reanalysis": len(meteo_shocks),
                "model_hypothesis": len(detected_anomalies),
                "unconfirmed_management_record": len(unconfirmed_or_inferred_events),
            },
            "by_epistemic_classification": by_epistemic_classification,
        }

        return {
            "contract_version": CONTRACT_VERSION,
            "strict_bitemporal": strict,
            "epistemic_taxonomy": list(EPISTEMIC_TAXONOMY),
            "as_of_T": t_dt.isoformat(),
            "knowledge_cutoff_K": k_dt.isoformat(),
            "effective_cutoff": eff_cutoff.isoformat(),
            "evaluated_interventions": evaluated_interventions,
            "unconfirmed_or_inferred_events": unconfirmed_or_inferred_events,
            "excluded_bitemporal_events": excluded_bitemporal_events,
            "meteorological_shocks": meteo_shocks,
            "detected_anomalies": detected_anomalies,
            "structured_event_lifecycles": structured_event_lifecycles,
            "transferable_learning_signals": transferable_learning_signals,
            "summary_counts": summary_counts,
            "epistemic_disclaimer": _EPISTEMIC_DISCLAIMER,
        }

    @staticmethod
    def _filter_trajectory(
        trajectory: Sequence[Mapping[str, Any]],
        *,
        eff_cutoff: datetime,
        k_dt: datetime,
        strict_bitemporal: bool = True,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        rows: List[Tuple[datetime, Dict[str, Any]]] = []
        excluded: List[Dict[str, Any]] = []
        for idx, step in enumerate(trajectory or ()):
            if not isinstance(step, Mapping):
                continue
            scene_id = str(step.get("scene_id") or f"traj_step_{idx:03d}")
            acq_dt = _parse_utc(
                step.get("acquisition_time")
                or step.get("timestamp")
                or step.get("valid_time")
                or step.get("date")
            )
            if acq_dt is None:
                excluded.append({
                    "record_type": "trajectory_step",
                    "scene_id": scene_id,
                    "reason": "missing_or_invalid_acquisition_time",
                })
                continue
            if acq_dt > eff_cutoff:
                excluded.append({
                    "record_type": "trajectory_step",
                    "scene_id": scene_id,
                    "acquisition_time": acq_dt.isoformat(),
                    "reason": "after_effective_cutoff",
                })
                continue
            comm_raw = step.get("committed_at")
            has_comm = comm_raw is not None and str(comm_raw).strip() != ""
            if strict_bitemporal and not has_comm:
                excluded.append({
                    "record_type": "trajectory_step",
                    "scene_id": scene_id,
                    "acquisition_time": acq_dt.isoformat(),
                    "reason": "missing_committed_at",
                })
                continue
            if has_comm:
                comm_dt = _parse_utc(comm_raw)
                if comm_dt is None:
                    excluded.append({
                        "record_type": "trajectory_step",
                        "scene_id": scene_id,
                        "acquisition_time": acq_dt.isoformat(),
                        "reason": "invalid_committed_at",
                    })
                    continue
                if comm_dt > k_dt:
                    excluded.append({
                        "record_type": "trajectory_step",
                        "scene_id": scene_id,
                        "acquisition_time": acq_dt.isoformat(),
                        "committed_at": comm_dt.isoformat(),
                        "reason": "after_knowledge_cutoff_K",
                    })
                    continue
            channels = _extract_obs_channels(step)
            state_means = _extract_state_means(step)
            source_norm = _normalize_source(step.get("source") or step.get("sensor"))
            if source_norm == "unknown":
                if "ndvi" in channels or "ndmi" in channels:
                    source_norm = "sentinel2"
                elif "sar_vv" in channels:
                    source_norm = "sentinel1"
            obs_ids_raw = step.get("source_observation_ids")
            if isinstance(obs_ids_raw, (list, tuple)):
                src_obs_ids = [str(x).strip() for x in obs_ids_raw if str(x).strip()]
            else:
                cand_obs = str(step.get("observation_id") or step.get("scene_id") or "").strip()
                src_obs_ids = [cand_obs] if cand_obs else []
            spatial_sig = (
                step.get("spatial_support_signature")
                or step.get("spatial_support")
                or step.get("zone_id")
                or step.get("centroid")
            )
            rows.append((
                acq_dt,
                {
                    "acq_dt": acq_dt,
                    "acquisition_time": acq_dt.isoformat(),
                    "scene_id": str(step.get("scene_id") or ""),
                    "source": source_norm,
                    "obs_channels": channels,
                    "state_means": state_means,
                    "source_observation_ids": src_obs_ids,
                    "spatial_support_signature": spatial_sig,
                },
            ))
        rows.sort(key=lambda item: (item[0], item[1]["scene_id"]))
        return [item[1] for item in rows], excluded

    @staticmethod
    def _filter_weather(
        daily_weather: Optional[Mapping[str, Mapping[str, Any]]],
        *,
        eff_cutoff_day: date,
        k_dt: datetime,
        strict_bitemporal: bool = True,
    ) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
        out: Dict[str, Dict[str, Any]] = {}
        excluded: List[Dict[str, Any]] = []
        cutoff_str = eff_cutoff_day.isoformat()
        for d_key, w in (daily_weather or {}).items():
            if not isinstance(w, Mapping):
                continue
            d_clean = str(d_key)[:10]
            if len(d_clean) != 10 or d_clean > cutoff_str:
                excluded.append({
                    "record_type": "weather_day",
                    "date": d_clean,
                    "reason": "after_effective_cutoff",
                })
                continue
            avail_raw = w.get("available_at")
            has_avail = avail_raw is not None and str(avail_raw).strip() != ""
            if strict_bitemporal and not has_avail:
                excluded.append({
                    "record_type": "weather_day",
                    "date": d_clean,
                    "reason": "missing_available_at",
                })
                continue
            if has_avail:
                avail_dt = _parse_utc(avail_raw)
                if avail_dt is None:
                    excluded.append({
                        "record_type": "weather_day",
                        "date": d_clean,
                        "reason": "invalid_available_at",
                    })
                    continue
                if avail_dt > k_dt:
                    excluded.append({
                        "record_type": "weather_day",
                        "date": d_clean,
                        "available_at": avail_dt.isoformat(),
                        "reason": "after_knowledge_cutoff_K",
                    })
                    continue
            out[d_clean] = dict(w)
        return out, excluded

    @staticmethod
    def _filter_management_events(
        management_events: Optional[Sequence[Any]],
        *,
        eff_cutoff: datetime,
        k_dt: datetime,
        strict_bitemporal: bool = True,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        confirmed: List[Dict[str, Any]] = []
        unconfirmed: List[Dict[str, Any]] = []
        excluded: List[Dict[str, Any]] = []
        for idx, ev in enumerate(management_events or ()):
            if isinstance(ev, Mapping):
                raw_type = str(ev.get("type") or ev.get("event_type") or "")
                raw_status_val = (
                    ev.get("confirmationStatus")
                    if ev.get("confirmationStatus") is not None
                    else (
                        ev.get("status")
                        if ev.get("status") is not None
                        else ev.get("execution_status")
                    )
                )
                status = str(raw_status_val or "").strip().lower()
                raw_dt = (
                    ev.get("observedAt")
                    or ev.get("observed_at")
                    or ev.get("effective_start")
                    or ev.get("timestamp")
                    or ev.get("date")
                    or ev.get("createdAt")
                )
                raw_k = (
                    ev.get("knowledge_time")
                    or ev.get("known_from")
                    or ev.get("recorded_at")
                    or ev.get("createdAt")
                )
                amt = (
                    ev.get("amount_mm")
                    if ev.get("amount_mm") is not None
                    else (ev.get("volume_mm") if ev.get("volume_mm") is not None else ev.get("quantity"))
                )
                ev_id = str(ev.get("event_id") or ev.get("id") or "")
                raw_obs_ids = ev.get("source_observation_ids")
                if isinstance(raw_obs_ids, (list, tuple)):
                    ev_obs_ids = [str(x).strip() for x in raw_obs_ids if str(x).strip()]
                else:
                    single_obs = str(ev.get("observation_id") or "").strip()
                    ev_obs_ids = [single_obs] if single_obs else []
                ev_spatial = (
                    ev.get("spatial_support_signature")
                    or ev.get("spatial_support")
                    or ev.get("zone_id")
                    or ev.get("centroid")
                )
                ev_slot = str(ev.get("event_slot") or ev.get("slot") or ev_id or "").strip() or None
            else:
                raw_type = str(getattr(ev, "event_type", None) or getattr(ev, "type", "") or "")
                raw_status_val = (
                    getattr(ev, "confirmationStatus", None)
                    if getattr(ev, "confirmationStatus", None) is not None
                    else (
                        getattr(ev, "execution_status", None)
                        if getattr(ev, "execution_status", None) is not None
                        else getattr(ev, "status", None)
                    )
                )
                status = str(raw_status_val or "").strip().lower()
                raw_dt = (
                    getattr(ev, "observedAt", None)
                    or getattr(ev, "observed_at", None)
                    or getattr(ev, "effective_start", None)
                    or getattr(ev, "timestamp", None)
                    or getattr(ev, "date", None)
                )
                raw_k = (
                    getattr(ev, "knowledge_time", None)
                    or getattr(ev, "known_from", None)
                    or getattr(ev, "recorded_at", None)
                    or getattr(ev, "createdAt", None)
                )
                amt = getattr(ev, "amount_mm", None) or getattr(ev, "quantity", None)
                ev_id = str(getattr(ev, "event_id", None) or getattr(ev, "id", "") or "")
                raw_obs_ids = getattr(ev, "source_observation_ids", None)
                ev_obs_ids = (
                    [str(x).strip() for x in raw_obs_ids if str(x).strip()]
                    if isinstance(raw_obs_ids, (list, tuple))
                    else []
                )
                ev_spatial = (
                    getattr(ev, "spatial_support_signature", None)
                    or getattr(ev, "spatial_support", None)
                    or getattr(ev, "zone_id", None)
                )
                ev_slot = str(getattr(ev, "event_slot", None) or ev_id or "").strip() or None

            norm_type = _normalize_management_type(raw_type)
            if norm_type is None:
                continue

            ev_dt = _parse_utc(raw_dt)
            fallback_id = ev_id or (
                f"mgmt_{norm_type}_{ev_dt.strftime('%Y%m%d')}_{idx:02d}"
                if ev_dt is not None
                else f"mgmt_{norm_type}_{idx:02d}"
            )
            if ev_dt is None:
                excluded.append({
                    "record_type": "management_event",
                    "event_id": fallback_id,
                    "intervention_type": norm_type,
                    "reason": "missing_or_invalid_event_time",
                })
                continue
            if ev_dt > eff_cutoff:
                excluded.append({
                    "record_type": "management_event",
                    "event_id": fallback_id,
                    "intervention_type": norm_type,
                    "event_time": ev_dt.isoformat(),
                    "reason": "after_effective_cutoff",
                })
                continue

            # Fail-closed knowledge timestamp check under strict_bitemporal=True
            has_raw_k = raw_k is not None and str(raw_k).strip() != ""
            if strict_bitemporal:
                if not has_raw_k:
                    excluded.append({
                        "record_type": "management_event",
                        "event_id": fallback_id,
                        "intervention_type": norm_type,
                        "event_time": ev_dt.isoformat(),
                        "reason": "missing_knowledge_timestamp",
                    })
                    continue
                ev_k = _parse_utc(raw_k)
                if ev_k is None:
                    excluded.append({
                        "record_type": "management_event",
                        "event_id": fallback_id,
                        "intervention_type": norm_type,
                        "event_time": ev_dt.isoformat(),
                        "reason": "missing_knowledge_timestamp",
                    })
                    continue
            else:
                ev_k = _parse_utc(raw_k) if has_raw_k else ev_dt
                if ev_k is None:
                    excluded.append({
                        "record_type": "management_event",
                        "event_id": fallback_id,
                        "intervention_type": norm_type,
                        "event_time": ev_dt.isoformat(),
                        "reason": "missing_knowledge_timestamp",
                    })
                    continue

            if ev_k > k_dt:
                excluded.append({
                    "record_type": "management_event",
                    "event_id": fallback_id,
                    "intervention_type": norm_type,
                    "event_time": ev_dt.isoformat(),
                    "knowledge_time": ev_k.isoformat(),
                    "reason": "after_knowledge_cutoff_K",
                })
                continue

            # Explicit confirmation status gate: NEVER default missing status to "applied"
            if not status or status not in _CONFIRMED_MGMT_STATUSES:
                unconfirmed.append({
                    "event_id": fallback_id,
                    "intervention_type": norm_type,
                    "status": status or None,
                    "event_time": ev_dt.isoformat(),
                    "knowledge_time": ev_k.isoformat(),
                    "amount_mm": _finite_float(amt),
                    "epistemic_class": "unconfirmed_management_record",
                    "epistemic_classification": "inferred",
                    "rejection_reason": "missing_or_unconfirmed_status",
                    "causal_proof_claimed": False,
                    "consistency_is_not_proof": True,
                })
                continue

            confirmed.append({
                "event_id": fallback_id,
                "intervention_type": norm_type,
                "status": status,
                "event_dt": ev_dt,
                "event_time": ev_dt.isoformat(),
                "knowledge_time": ev_k.isoformat(),
                "amount_mm": _finite_float(amt),
                "source_observation_ids": ev_obs_ids,
                "spatial_support_signature": ev_spatial,
                "event_slot": ev_slot,
            })
        confirmed.sort(key=lambda item: (item["event_dt"], item["event_id"]))
        unconfirmed.sort(key=lambda item: (item["event_time"], item["event_id"]))
        return confirmed, unconfirmed, excluded

    @staticmethod
    def _filter_event_memory(
        event_memory: Optional[Mapping[str, Any]],
        *,
        eff_cutoff: datetime,
    ) -> List[Dict[str, Any]]:
        if not isinstance(event_memory, Mapping):
            return []
        events = event_memory.get("events")
        if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
            return []
        kept: List[Dict[str, Any]] = []
        for ev in events:
            if not isinstance(ev, Mapping):
                continue
            st = _parse_utc(ev.get("start_time") or ev.get("peak_time") or ev.get("timestamp"))
            if st is not None and st <= eff_cutoff:
                kept.append(dict(ev))
        return kept

    def _detect_meteorological_shocks(
        self,
        filtered_weather: Mapping[str, Dict[str, Any]],
        *,
        filtered_traj: Sequence[Dict[str, Any]],
        eff_cutoff: datetime,
        control_plot_data: Optional[Mapping[str, Any]],
    ) -> List[Dict[str, Any]]:
        if not filtered_weather:
            return []
        sorted_days = sorted(filtered_weather.keys())
        shocks: List[Dict[str, Any]] = []
        seq = 1

        # 1. Heavy rainfall pulses (>= 15mm) — group adjacent heavy days
        rain_start: Optional[date] = None
        rain_end: Optional[date] = None
        rain_total = 0.0
        rain_peak = 0.0
        rain_peak_day: Optional[date] = None

        def _flush_rain() -> None:
            nonlocal seq, rain_start, rain_end, rain_total, rain_peak, rain_peak_day
            if rain_start is None or rain_end is None or rain_peak_day is None:
                return
            peak_dt = datetime(rain_peak_day.year, rain_peak_day.month, rain_peak_day.day, 12, 0, tzinfo=timezone.utc)
            eval_block = self._evaluate_single_event(
                event_id=f"meteo_rain_{seq:03d}",
                event_type="heavy_rainfall_pulse",
                epistemic_class="meteorological_forcing_reanalysis",
                event_dt=peak_dt,
                amount_mm=round(rain_total, 2),
                filtered_traj=filtered_traj,
                filtered_weather=filtered_weather,
                eff_cutoff=eff_cutoff,
                soil_context=None,
                control_plot_data=control_plot_data,
                is_rainfall_pulse=True,
            )
            shocks.append({
                "event_id": f"meteo_rain_{seq:03d}",
                "shock_type": "heavy_rainfall_pulse",
                "epistemic_class": "meteorological_forcing_reanalysis",
                "epistemic_classification": "detected",
                "causal_proof_claimed": False,
                "consistency_is_not_proof": True,
                "start_date": rain_start.isoformat(),
                "end_date": rain_end.isoformat(),
                "peak_date": rain_peak_day.isoformat(),
                "total_precipitation_mm": round(rain_total, 2),
                "peak_daily_precipitation_mm": round(rain_peak, 2),
                "counterfactual_evaluation": eval_block,
            })
            seq += 1
            rain_start = rain_end = rain_peak_day = None
            rain_total = rain_peak = 0.0

        # 2. Heatwave episodes (Tmax >= 35C)
        heat_start: Optional[date] = None
        heat_end: Optional[date] = None
        heat_peak = -999.0
        heat_days = 0

        def _flush_heat() -> None:
            nonlocal seq, heat_start, heat_end, heat_peak, heat_days
            if heat_start is None or heat_end is None:
                return
            shocks.append({
                "event_id": f"meteo_heat_{seq:03d}",
                "shock_type": "heatwave_episode",
                "epistemic_class": "meteorological_forcing_reanalysis",
                "epistemic_classification": "detected",
                "causal_proof_claimed": False,
                "consistency_is_not_proof": True,
                "start_date": heat_start.isoformat(),
                "end_date": heat_end.isoformat(),
                "duration_days": heat_days,
                "peak_temp_max_c": round(heat_peak, 2),
            })
            seq += 1
            heat_start = heat_end = None
            heat_peak = -999.0
            heat_days = 0

        # 3. Extended dry spells (>= 14 consecutive days with precip < 1mm)
        dry_start: Optional[date] = None
        dry_end: Optional[date] = None
        dry_days = 0
        dry_et0_sum = 0.0

        def _flush_dry() -> None:
            nonlocal seq, dry_start, dry_end, dry_days, dry_et0_sum
            if dry_start is not None and dry_end is not None and dry_days >= self.dry_spell_days:
                shocks.append({
                    "event_id": f"meteo_dry_{seq:03d}",
                    "shock_type": "extended_dry_spell",
                    "epistemic_class": "meteorological_forcing_reanalysis",
                    "epistemic_classification": "detected",
                    "causal_proof_claimed": False,
                    "consistency_is_not_proof": True,
                    "start_date": dry_start.isoformat(),
                    "end_date": dry_end.isoformat(),
                    "duration_days": dry_days,
                    "cumulative_et0_mm": round(dry_et0_sum, 2),
                })
                seq += 1
            dry_start = dry_end = None
            dry_days = 0
            dry_et0_sum = 0.0

        prev_day: Optional[date] = None
        for d_str in sorted_days:
            try:
                cur_d = date.fromisoformat(d_str)
            except ValueError:
                continue
            w = filtered_weather[d_str]
            is_contiguous = prev_day is not None and (cur_d - prev_day).days == 1
            if not is_contiguous:
                _flush_rain()
                _flush_heat()
                _flush_dry()

            precip = _extract_weather_precip(w)
            et0 = _extract_weather_et0(w)
            tmax = _extract_weather_tmax(w)

            if precip is not None and precip >= self.heavy_rain_mm:
                if rain_start is None:
                    rain_start = cur_d
                rain_end = cur_d
                rain_total += precip
                if precip > rain_peak:
                    rain_peak = precip
                    rain_peak_day = cur_d
            else:
                _flush_rain()

            if tmax is not None and tmax >= self.heatwave_tmax_c:
                if heat_start is None:
                    heat_start = cur_d
                heat_end = cur_d
                heat_days += 1
                heat_peak = max(heat_peak, tmax)
            else:
                _flush_heat()

            if precip is not None and precip < 1.0:
                if dry_start is None:
                    dry_start = cur_d
                dry_end = cur_d
                dry_days += 1
                if et0 is not None:
                    dry_et0_sum += et0
            else:
                _flush_dry()

            prev_day = cur_d

        _flush_rain()
        _flush_heat()
        _flush_dry()
        return shocks

    def _detect_unexplained_anomalies(
        self,
        *,
        filtered_traj: Sequence[Dict[str, Any]],
        confirmed_mgmt: Sequence[Dict[str, Any]],
        filtered_weather: Mapping[str, Dict[str, Any]],
        eff_cutoff: Optional[datetime] = None,
        soil_context: Optional[Mapping[str, Any]] = None,
        prior_history_index: Optional[Mapping[str, List[Dict[str, Any]]]] = None,
    ) -> List[Dict[str, Any]]:
        anomalies: List[Dict[str, Any]] = []
        if len(filtered_traj) < 2:
            return anomalies

        resolved_cutoff = eff_cutoff if eff_cutoff is not None else filtered_traj[-1]["acq_dt"]

        seq = 1
        for idx in range(1, len(filtered_traj)):
            prev = filtered_traj[idx - 1]
            curr = filtered_traj[idx]
            prev_dt: datetime = prev["acq_dt"]
            curr_dt: datetime = curr["acq_dt"]
            elapsed_days = max(0.0, (curr_dt - prev_dt).total_seconds() / 86400.0)
            if elapsed_days > 45.0:
                continue

            has_confirmed_mgmt = any(
                (prev_dt - timedelta(days=2)) <= m["event_dt"] <= (curr_dt + timedelta(days=1))
                for m in confirmed_mgmt
            )
            if has_confirmed_mgmt:
                continue

            prev_sm = prev["state_means"]
            curr_sm = curr["state_means"]
            window_rain = self._sum_rainfall(
                filtered_weather,
                start_day=(prev_dt - timedelta(days=1)).date(),
                end_day=curr_dt.date(),
            )

            checks: List[Tuple[str, str, float, bool, List[str]]] = [
                (
                    "rapid_vigor_drop",
                    "vigor",
                    self.vigor_drop_threshold,
                    False,
                    ["unlogged_harvest_or_pruning", "acute_biotic_or_heat_stress", "cloud_shadow_residual"],
                ),
                (
                    "root_zone_water_depletion",
                    "root_zone_water",
                    self.rzw_depletion_threshold,
                    False,
                    ["elevated_evapotranspirative_demand", "irrigation_system_outage", "soil_drainage_loss"],
                ),
                (
                    "canopy_water_surge",
                    "canopy_water",
                    self.canopy_water_surge_threshold,
                    True,
                    ["unlogged_irrigation_application", "rainfall_moisture_rebound", "dew_or_view_angle_artifact"],
                ),
            ]
            for anom_type, state_var, thresh, is_positive, explanations in checks:
                p_val = prev_sm.get(state_var)
                c_val = curr_sm.get(state_var)
                if p_val is None or c_val is None:
                    continue
                delta = c_val - p_val
                triggered = (delta >= thresh) if is_positive else (delta <= thresh)
                if not triggered:
                    continue
                event_id = f"anom_{anom_type}_{seq:03d}"
                curr_obs_ids = list(curr.get("source_observation_ids") or ())
                if not curr_obs_ids and curr.get("scene_id"):
                    curr_obs_ids = [str(curr["scene_id"])]
                curr_spatial_sig = curr.get("spatial_support_signature")
                event_key = self._make_event_key(
                    anom_type,
                    curr_dt,
                    acquisition_time=curr["acquisition_time"],
                    source_observation_ids=curr_obs_ids,
                    spatial_support_signature=curr_spatial_sig,
                )
                confounded = bool(window_rain >= self.rain_confounder_mm)
                lifecycle = self._build_structured_event_lifecycle(
                    event_id=event_id,
                    event_type=anom_type,
                    event_category="unexplained_anomaly",
                    event_dt=curr_dt,
                    prior_dt=prev_dt,
                    variable_or_channel=state_var,
                    delta=delta,
                    prior_scoring_delta=delta,
                    elapsed_days=max(1.0, elapsed_days),
                    prior_step=prev,
                    event_step=curr,
                    filtered_traj=filtered_traj,
                    filtered_weather=filtered_weather,
                    eff_cutoff=resolved_cutoff,
                    soil_context=soil_context,
                    confounded=confounded,
                    confirmed_management_type=None,
                    prior_history_index=prior_history_index,
                    source_observation_ids=curr_obs_ids,
                    spatial_support_signature=curr_spatial_sig,
                )
                anomalies.append({
                    "event_id": event_id,
                    "event_key": event_key,
                    "anomaly_type": anom_type,
                    "epistemic_class": "model_hypothesis",
                    "epistemic_classification": "detected",
                    "state_variable": state_var,
                    "prior_time": prev["acquisition_time"],
                    "detected_at": curr["acquisition_time"],
                    "elapsed_days": round(elapsed_days, 2),
                    "prior_value": round(p_val, 6),
                    "observed_value": round(c_val, 6),
                    "delta": round(delta, 6),
                    "window_rainfall_mm": round(window_rain, 2),
                    "confirmed_management_present": False,
                    "causal_proof_claimed": False,
                    "consistency_is_not_proof": True,
                    "competing_explanations": explanations,
                    "event_lifecycle": lifecycle,
                })
                seq += 1

        return anomalies

    @staticmethod
    def _sum_rainfall(
        filtered_weather: Mapping[str, Dict[str, Any]],
        *,
        start_day: date,
        end_day: date,
    ) -> float:
        total = 0.0
        cur = start_day
        while cur <= end_day:
            w = filtered_weather.get(cur.isoformat())
            if isinstance(w, Mapping):
                p = _extract_weather_precip(w)
                if p is not None and p > 0.0:
                    total += p
            cur += timedelta(days=1)
        return total

    @staticmethod
    def _net_water_balance(
        filtered_weather: Mapping[str, Dict[str, Any]],
        *,
        start_day: date,
        end_day: date,
    ) -> Tuple[float, int]:
        net_wb = 0.0
        days_obs = 0
        cur = start_day
        while cur <= end_day:
            w = filtered_weather.get(cur.isoformat())
            if isinstance(w, Mapping):
                p = _extract_weather_precip(w)
                e = _extract_weather_et0(w)
                if p is not None and e is not None:
                    net_wb += (p - e)
                    days_obs += 1
            cur += timedelta(days=1)
        return net_wb, days_obs

    def _evaluate_single_event(
        self,
        *,
        event_id: str,
        event_type: str,
        epistemic_class: str,
        event_dt: datetime,
        amount_mm: Optional[float],
        filtered_traj: Sequence[Dict[str, Any]],
        filtered_weather: Mapping[str, Dict[str, Any]],
        eff_cutoff: datetime,
        soil_context: Optional[Mapping[str, Any]],
        control_plot_data: Optional[Mapping[str, Any]],
        is_rainfall_pulse: bool,
    ) -> Dict[str, Any]:
        post_start = event_dt + timedelta(days=self.post_window_min_days)
        post_end = event_dt + timedelta(days=self.post_window_max_days)
        window_extends_past_cutoff = post_end > eff_cutoff

        # Collect nearest prior obs (<= event_dt) and nearest post obs in [event_dt+3d, min(event_dt+21d, eff_cutoff)]
        pre_obs_by_ch: Dict[str, Dict[str, Any]] = {}
        prev2_obs_by_ch: Dict[str, Dict[str, Any]] = {}
        post_obs_by_ch: Dict[str, Dict[str, Any]] = {}

        for ch in _PRIMARY_CHANNELS:
            prior_pts = [pt for pt in filtered_traj if pt["acq_dt"] <= event_dt and ch in pt["obs_channels"]]
            if prior_pts:
                pre_obs_by_ch[ch] = prior_pts[-1]
                if len(prior_pts) >= 2:
                    prev2_obs_by_ch[ch] = prior_pts[-2]
            post_pts = [
                pt for pt in filtered_traj
                if post_start <= pt["acq_dt"] <= min(post_end, eff_cutoff)
                and ch in pt["obs_channels"]
            ]
            if post_pts:
                post_obs_by_ch[ch] = post_pts[0]

        pre_event_obs: Dict[str, Any] = {}
        post_event_obs: Dict[str, Any] = {}
        observed_delta: Dict[str, float] = {}
        expected_no_intervention_delta: Dict[str, float] = {}
        counterfactual_excess_delta: Dict[str, float] = {}
        pre_slopes: Dict[str, float] = {}

        matched_channels: List[str] = []
        latest_post_dt: Optional[datetime] = None

        for ch in _PRIMARY_CHANNELS:
            pre_pt = pre_obs_by_ch.get(ch)
            post_pt = post_obs_by_ch.get(ch)
            if pre_pt is not None:
                pre_event_obs[ch] = round(float(pre_pt["obs_channels"][ch]), 6)
                pre_event_obs.setdefault("acquisition_time", pre_pt["acquisition_time"])
                pre_event_obs.setdefault("source", pre_pt["source"])
            if post_pt is not None:
                post_event_obs[ch] = round(float(post_pt["obs_channels"][ch]), 6)
                post_event_obs.setdefault("acquisition_time", post_pt["acquisition_time"])
                post_event_obs.setdefault("source", post_pt["source"])
                if latest_post_dt is None or post_pt["acq_dt"] > latest_post_dt:
                    latest_post_dt = post_pt["acq_dt"]

            if pre_pt is not None and post_pt is not None:
                matched_channels.append(ch)
                pre_val = float(pre_pt["obs_channels"][ch])
                post_val = float(post_pt["obs_channels"][ch])
                dt_days = max(1.0, (post_pt["acq_dt"] - pre_pt["acq_dt"]).total_seconds() / 86400.0)

                # Pre-event damped slope (strictly from <= event_dt)
                slope = 0.0
                prev2_pt = prev2_obs_by_ch.get(ch)
                if prev2_pt is not None:
                    span_prev = (pre_pt["acq_dt"] - prev2_pt["acq_dt"]).total_seconds() / 86400.0
                    if 0.5 <= span_prev <= 45.0:
                        raw_slope = (pre_val - float(prev2_pt["obs_channels"][ch])) / span_prev
                        slope = _clamp(raw_slope, -0.015, 0.015)
                pre_slopes[ch] = slope

                # Physical water-balance counterfactual drift (strictly <= eff_cutoff)
                net_wb, _ = self._net_water_balance(
                    filtered_weather,
                    start_day=pre_pt["acq_dt"].date(),
                    end_day=post_pt["acq_dt"].date(),
                )
                wb_sens, wb_cap = _CHANNEL_WB_COEFF.get(ch, (0.001, 0.05))
                wb_effect = _clamp(wb_sens * net_wb, -wb_cap, wb_cap)

                exp_d = _clamp(0.35 * slope * min(dt_days, 14.0) + wb_effect, -0.15, 0.15)
                obs_d = post_val - pre_val
                exc_d = obs_d - exp_d

                observed_delta[ch] = round(obs_d, 6)
                expected_no_intervention_delta[ch] = round(exp_d, 6)
                counterfactual_excess_delta[ch] = round(exc_d, 6)

        # Confounder auditing
        confounders_detected: List[str] = []

        # 1. Co-occurring rainfall confounder (>= 8mm in [event_dt - 2d, post_dt or min(post_end, eff_cutoff)])
        rain_window_end = (latest_post_dt or min(post_end, eff_cutoff)).date()
        window_rain_mm = self._sum_rainfall(
            filtered_weather,
            start_day=(event_dt - timedelta(days=2)).date(),
            end_day=rain_window_end,
        )
        if not is_rainfall_pulse and window_rain_mm >= self.rain_confounder_mm:
            confounders_detected.append("co_occurring_rainfall_confounder")

        # 2. Sensor modality shift
        modality_shift = False
        for ch in matched_channels:
            if pre_obs_by_ch[ch]["source"] != post_obs_by_ch[ch]["source"]:
                modality_shift = True
                break
        if not modality_shift and pre_obs_by_ch and post_obs_by_ch:
            pre_sources = {pt["source"] for pt in pre_obs_by_ch.values()}
            post_sources = {pt["source"] for pt in post_obs_by_ch.values()}
            if pre_sources.isdisjoint(post_sources):
                modality_shift = True
        if modality_shift:
            confounders_detected.append("sensor_modality_shift")

        # 3. Seasonal phenology trend confounder (steep pre-event drift >= 0.005/day)
        if any(abs(s) >= 0.005 for s in pre_slopes.values()):
            confounders_detected.append("seasonal_phenology_trend_confounder")

        # 4. Control plot counterfactual & verified experimental identification check (V4-P1-05)
        rct_verified, bare_rct_rejected, rct_rejection_reasons = _verify_rct_identification(
            control_plot_data
        )
        if bare_rct_rejected:
            confounders_detected.append("unverified_rct_flag_rejected")
        if not rct_verified:
            confounders_detected.append("no_untreated_control_plot_counterfactual")

        active_confounders = [
            c for c in confounders_detected
            if c not in ("no_untreated_control_plot_counterfactual", "unverified_rct_flag_rejected")
        ]

        # Strict epistemic discipline, 5-level taxonomy & hypothesis verdict
        primary_ch = matched_channels[0] if matched_channels else None
        causal_proof_claimed = False
        consistency_is_not_proof = True

        if not matched_channels:
            if window_extends_past_cutoff and not post_obs_by_ch:
                hypothesis_verdict = "pending_followup_observations"
            else:
                hypothesis_verdict = "no_detectable_response"
            causal_evidence_tier = "OBSERVATIONAL_HYPOTHESIS_ONLY"
        else:
            if active_confounders:
                causal_evidence_tier = "OBSERVATIONAL_HYPOTHESIS_ONLY"
                hypothesis_verdict = "confounded_ambiguous"
            else:
                causal_evidence_tier = "QUASI_EXPERIMENTAL_PRE_POST_UNCONFOUNDED"
                if event_type in _NEGATIVE_EXPECTED_INTERVENTIONS:
                    detected_pos = any(
                        counterfactual_excess_delta[ch] <= -0.04 and observed_delta[ch] <= -0.03
                        for ch in matched_channels
                    )
                else:
                    detected_pos = any(
                        counterfactual_excess_delta[ch] >= 0.025 and observed_delta[ch] >= 0.015
                        for ch in matched_channels
                    )
                hypothesis_verdict = (
                    "consistent_with_positive_response" if detected_pos else "no_detectable_response"
                )

        if is_rainfall_pulse:
            epistemic_classification = (
                "consistent" if hypothesis_verdict == "consistent_with_positive_response" else "detected"
            )
            causal_proof_claimed = False
        elif rct_verified and not active_confounders and matched_channels:
            epistemic_classification = "causally_validated"
            causal_proof_claimed = True
            causal_evidence_tier = "EXPERIMENTAL_RCT_CAUSALLY_VALIDATED"
        elif hypothesis_verdict == "consistent_with_positive_response":
            epistemic_classification = "consistent"
            causal_proof_claimed = False
        else:
            epistemic_classification = "confirmed"
            causal_proof_claimed = False

        return {
            "event_id": event_id,
            "intervention_type": event_type,
            "epistemic_class": epistemic_class,
            "epistemic_classification": epistemic_classification,
            "event_time": event_dt.isoformat(),
            "amount_mm": amount_mm,
            "evaluation_window_start": post_start.isoformat(),
            "evaluation_window_end": post_end.isoformat(),
            "window_rainfall_mm": round(window_rain_mm, 2),
            "matched_channels": matched_channels,
            "primary_channel": primary_ch,
            "pre_event_obs": pre_event_obs,
            "post_event_obs": post_event_obs,
            "expected_no_intervention_delta": expected_no_intervention_delta,
            "observed_delta": observed_delta,
            "counterfactual_excess_delta": counterfactual_excess_delta,
            "confounders_detected": confounders_detected,
            "rct_identification_verified": bool(rct_verified),
            "rct_rejection_reasons": rct_rejection_reasons,
            "causal_evidence_tier": causal_evidence_tier,
            "causal_proof_claimed": causal_proof_claimed,
            "consistency_is_not_proof": consistency_is_not_proof,
            "hypothesis_verdict": hypothesis_verdict,
            "soil_context_present": bool(soil_context),
        }

    # ------------------------------------------------------------------
    # V4.2-E: 6-Stage Structured Historical Event Lifecycle
    # ------------------------------------------------------------------

    @staticmethod
    def _infer_change_modality(
        variable_or_channel: str,
        event_type: str,
        event_step: Optional[Mapping[str, Any]],
    ) -> str:
        var_low = str(variable_or_channel or "").strip().lower()
        ev_low = str(event_type or "").strip().lower()
        src_low = str((event_step or {}).get("source") or "").strip().lower()
        if "sar" in var_low or var_low in ("vv", "vh", "rvi") or src_low == "sentinel1":
            return "sar"
        if any(tok in var_low or tok in ev_low for tok in ("thermal", "lst", "heat", "temp")):
            return "thermal"
        if any(tok in ev_low for tok in ("harvest", "tillage", "pruning")) or "struct" in var_low:
            return "structural"
        if any(tok in var_low or tok in ev_low for tok in ("water", "moisture", "irrig", "rain", "rzw")):
            return "hydrological"
        return "spectral"

    @staticmethod
    def _compute_prior_delta_zscore(
        variable_or_channel: str,
        delta: float,
        event_dt: datetime,
        filtered_traj: Sequence[Dict[str, Any]],
    ) -> float:
        prior_steps = [pt for pt in filtered_traj if pt["acq_dt"] <= event_dt]
        prior_vals: List[float] = []
        for pt in prior_steps:
            val = pt["state_means"].get(variable_or_channel)
            if val is None:
                val = pt["obs_channels"].get(variable_or_channel)
            if val is not None:
                prior_vals.append(float(val))
        prior_deltas = [b - a for a, b in zip(prior_vals[:-1], prior_vals[1:])]
        if len(prior_deltas) >= 3:
            hist = prior_deltas[:-1]
            mean_d = sum(hist) / len(hist)
            var_d = sum((x - mean_d) ** 2 for x in hist) / max(1, len(hist))
            std_d = math.sqrt(var_d)
            if std_d > 1e-6:
                return round(_clamp((delta - mean_d) / std_d, -10.0, 10.0), 4)
        ref_scale = 0.025 if "root_zone" in variable_or_channel else 0.04
        return round(_clamp(delta / ref_scale, -10.0, 10.0), 4)

    @staticmethod
    def _normalize_hypothesis_weights(raw_scores: Mapping[str, float]) -> Dict[str, float]:
        clipped: Dict[str, float] = {
            h: max(1e-4, float(raw_scores.get(h, 0.05)))
            for h in COMPETING_HYPOTHESIS_CATALOG
        }
        total = sum(clipped.values())
        if total <= 0.0:
            eq = round(1.0 / len(COMPETING_HYPOTHESIS_CATALOG), 6)
            out = {h: eq for h in COMPETING_HYPOTHESIS_CATALOG}
            first_h = COMPETING_HYPOTHESIS_CATALOG[0]
            out[first_h] = round(1.0 - sum(v for k, v in out.items() if k != first_h), 6)
            return out
        normed = {h: round(v / total, 6) for h, v in clipped.items()}
        # Ensure exact sum == 1.0 on the highest-weight hypothesis
        top_h = max(COMPETING_HYPOTHESIS_CATALOG, key=lambda h: (normed[h], -COMPETING_HYPOTHESIS_CATALOG.index(h)))
        others_sum = sum(v for k, v in normed.items() if k != top_h)
        normed[top_h] = round(1.0 - others_sum, 6)
        return normed

    def _extract_physical_context(
        self,
        *,
        event_dt: datetime,
        prior_step: Optional[Mapping[str, Any]],
        filtered_weather: Mapping[str, Dict[str, Any]],
        eff_cutoff: datetime,
        soil_context: Optional[Mapping[str, Any]],
        window_days: int = 10,
    ) -> Dict[str, Any]:
        end_day = min(event_dt.date(), eff_cutoff.date())
        start_day = end_day - timedelta(days=max(1, int(window_days)))
        precip_sum = 0.0
        et0_sum = 0.0
        tmax_vals: List[float] = []
        days_obs = 0

        cur = start_day
        while cur <= end_day:
            w = filtered_weather.get(cur.isoformat())
            if isinstance(w, Mapping):
                days_obs += 1
                p = _extract_weather_precip(w)
                e = _extract_weather_et0(w)
                tm = _extract_weather_tmax(w)
                if p is not None and p > 0.0:
                    precip_sum += p
                if e is not None and e > 0.0:
                    et0_sum += e
                if tm is not None:
                    tmax_vals.append(tm)
            cur += timedelta(days=1)

        tmax_max_c = round(max(tmax_vals), 2) if tmax_vals else None
        water_balance_mm = round(precip_sum - et0_sum, 2)

        soil_texture = "unknown"
        if isinstance(soil_context, Mapping):
            raw_tex = (
                soil_context.get("soil_texture")
                or soil_context.get("texture")
                or soil_context.get("texture_class")
            )
            if raw_tex is not None and str(raw_tex).strip():
                soil_texture = str(raw_tex).strip()

        sm = (prior_step or {}).get("state_means") if isinstance(prior_step, Mapping) else {}
        if not isinstance(sm, Mapping):
            sm = {}
        pre_vigor = _finite_float(sm.get("vigor"))
        pre_rzw = _finite_float(sm.get("root_zone_water"))
        pre_cw = _finite_float(sm.get("canopy_water"))

        return {
            "window_start_date": start_day.isoformat(),
            "window_end_date": end_day.isoformat(),
            "weather_days_available": days_obs,
            "precip_mm": round(precip_sum, 2),
            "et0_mm": round(et0_sum, 2),
            "water_balance_mm": water_balance_mm,
            "tmax_max_c": tmax_max_c,
            "soil_texture": soil_texture,
            "soil_context_present": bool(isinstance(soil_context, Mapping) and len(soil_context) > 0),
            "pre_event_latent_state": {
                "vigor": round(pre_vigor, 6) if pre_vigor is not None else None,
                "root_zone_water": round(pre_rzw, 6) if pre_rzw is not None else None,
                "canopy_water": round(pre_cw, 6) if pre_cw is not None else None,
                "snapshot_time": (prior_step or {}).get("acquisition_time") if isinstance(prior_step, Mapping) else None,
            },
        }

    def _build_competing_hypotheses(
        self,
        *,
        event_type: str,
        variable_or_channel: str,
        prior_scoring_delta: float,
        elapsed_days: float,
        physical_context: Mapping[str, Any],
        confirmed_management_type: Optional[str],
    ) -> List[Dict[str, Any]]:
        """Rank all 7 competing biophysical/management hypotheses strictly from <= event_dt context."""
        precip_mm = float(physical_context.get("precip_mm") or 0.0)
        wb_mm = float(physical_context.get("water_balance_mm") or 0.0)
        tmax = _finite_float(physical_context.get("tmax_max_c"))
        rate = prior_scoring_delta / max(1.0, elapsed_days)

        scores: Dict[str, float] = {h: 0.06 for h in COMPETING_HYPOTHESIS_CATALOG}
        rationales: Dict[str, str] = {}

        is_moisture_var = variable_or_channel in ("canopy_water", "root_zone_water", "ndmi")
        is_positive_event = prior_scoring_delta > 0.0 or confirmed_management_type in ("irrigation", "fertilization")
        is_negative_event = prior_scoring_delta < 0.0 or confirmed_management_type in _NEGATIVE_EXPECTED_INTERVENTIONS

        # 1. rainfall_pulse
        if precip_mm >= self.heavy_rain_mm:
            scores["rainfall_pulse"] += 0.42 if is_positive_event else 0.10
            rationales["rainfall_pulse"] = (
                f"Pre-event cumulative precipitation ({precip_mm:.1f} mm) meets heavy rainfall threshold "
                f"(>= {self.heavy_rain_mm:.1f} mm), strongly supporting a meteorological moisture pulse."
            )
        elif precip_mm >= self.rain_confounder_mm:
            scores["rainfall_pulse"] += 0.24 if is_positive_event else 0.06
            rationales["rainfall_pulse"] = (
                f"Moderate pre-event rainfall ({precip_mm:.1f} mm) provides plausible partial meteorological forcing."
            )
        else:
            scores["rainfall_pulse"] += 0.01
            rationales["rainfall_pulse"] = (
                f"Low pre-event rainfall ({precip_mm:.1f} mm) disfavors precipitation as the primary driver."
            )

        # 2. irrigation_event
        if confirmed_management_type == "irrigation":
            scores["irrigation_event"] += 0.45
            rationales["irrigation_event"] = (
                "Confirmed irrigation record aligns with hydrological forcing; observational verification remains required."
            )
        elif is_positive_event and is_moisture_var and precip_mm < self.rain_confounder_mm:
            scores["irrigation_event"] += 0.42
            rationales["irrigation_event"] = (
                f"Positive moisture shift ({prior_scoring_delta:+.4f}) under dry weather ({precip_mm:.1f} mm rain) "
                "is physically consistent with an unlogged irrigation application."
            )
        elif is_positive_event and is_moisture_var:
            scores["irrigation_event"] += 0.20
            rationales["irrigation_event"] = (
                "Moisture increase may reflect irrigation, though co-occurring rainfall introduces ambiguity."
            )
        else:
            scores["irrigation_event"] += 0.02
            rationales["irrigation_event"] = (
                "Non-positive or non-hydrological change signature provides weak prior support for irrigation."
            )

        # 3. phenological_transition
        if abs(rate) <= 0.008:
            scores["phenological_transition"] += 0.18
            rationales["phenological_transition"] = (
                f"Moderate rate of change ({rate:+.4f}/day) is compatible with natural seasonal phenological progression."
            )
        else:
            scores["phenological_transition"] += 0.06
            rationales["phenological_transition"] = (
                f"Abrupt change rate ({rate:+.4f}/day) exceeds typical smooth seasonal phenology alone."
            )

        # 4. heat_or_drought_stress
        heat_or_dry = (tmax is not None and tmax >= self.heatwave_tmax_c - 2.0) or (wb_mm <= -15.0)
        if is_negative_event and (heat_or_dry or event_type == "root_zone_water_depletion"):
            scores["heat_or_drought_stress"] += 0.42 if heat_or_dry else 0.30
            rationales["heat_or_drought_stress"] = (
                f"Negative canopy/water shift under water deficit ({wb_mm:.1f} mm balance"
                + (f", peak Tmax {tmax:.1f} C" if tmax is not None else "")
                + ") strongly supports abiotic heat or drought stress."
            )
        elif is_negative_event:
            scores["heat_or_drought_stress"] += 0.12
            rationales["heat_or_drought_stress"] = (
                "Declining biophysical state could reflect incipient moisture/thermal stress despite moderate weather."
            )
        else:
            scores["heat_or_drought_stress"] += 0.01
            rationales["heat_or_drought_stress"] = (
                "Positive moisture/canopy response runs counter to acute heat or drought stress."
            )

        # 5. disease_or_pest_pressure
        if is_negative_event and variable_or_channel in ("vigor", "ndvi"):
            scores["disease_or_pest_pressure"] += 0.24 if not heat_or_dry else 0.12
            rationales["disease_or_pest_pressure"] = (
                "Vigor/spectral decline without full meteorological explanation is compatible with biotic pest or disease pressure."
            )
        else:
            scores["disease_or_pest_pressure"] += 0.02
            rationales["disease_or_pest_pressure"] = (
                "Observed state change is not a classic foliar biotic decline signature."
            )

        # 6. nutrient_deficiency
        if confirmed_management_type == "fertilization":
            scores["nutrient_deficiency"] += 0.18
            rationales["nutrient_deficiency"] = (
                "Confirmed fertilization context elevates prior plausibility of nutrient-mediated canopy dynamics."
            )
        elif is_negative_event and variable_or_channel in ("vigor", "ndvi") and abs(rate) < 0.015:
            scores["nutrient_deficiency"] += 0.18
            rationales["nutrient_deficiency"] = (
                "Progressive vigor decline without severe moisture shock may reflect sub-acute nutrient limitation."
            )
        else:
            scores["nutrient_deficiency"] += 0.03
            rationales["nutrient_deficiency"] = (
                "Change rate or hydrological signature is less characteristic of nutrient deficiency alone."
            )

        # 7. harvest_or_tillage_management
        if confirmed_management_type in _NEGATIVE_EXPECTED_INTERVENTIONS:
            scores["harvest_or_tillage_management"] += 0.48
            rationales["harvest_or_tillage_management"] = (
                f"Confirmed {confirmed_management_type} record strongly supports abrupt structural biomass removal."
            )
        elif is_negative_event and variable_or_channel in ("vigor", "ndvi") and (abs(prior_scoring_delta) >= 0.08 or rate <= -0.01):
            scores["harvest_or_tillage_management"] += 0.34
            rationales["harvest_or_tillage_management"] = (
                f"Abrupt vigor drop ({prior_scoring_delta:+.4f} over {elapsed_days:.1f}d) is a strong candidate "
                "for unlogged harvest, pruning, or tillage disturbance."
            )
        else:
            scores["harvest_or_tillage_management"] += 0.02
            rationales["harvest_or_tillage_management"] = (
                "Lack of abrupt structural biomass removal disfavors harvest or tillage as primary cause."
            )

        normed = self._normalize_hypothesis_weights(scores)
        ordered = sorted(
            COMPETING_HYPOTHESIS_CATALOG,
            key=lambda h: (-normed[h], h),
        )
        return [
            {
                "rank": rank,
                "hypothesis": h,
                "prior_plausibility": normed[h],
                "physical_rationale": rationales[h],
            }
            for rank, h in enumerate(ordered, start=1)
        ]

    def _collect_subsequent_observations(
        self,
        *,
        event_dt: datetime,
        baseline_step: Optional[Mapping[str, Any]],
        filtered_traj: Sequence[Dict[str, Any]],
        filtered_weather: Mapping[str, Dict[str, Any]],
        eff_cutoff: datetime,
    ) -> Dict[str, Any]:
        """Collect strictly bitemporal (<= eff_cutoff) post-event observations at +7d, +14d, +30d."""
        base_ch = (baseline_step or {}).get("obs_channels") if isinstance(baseline_step, Mapping) else {}
        base_sm = (baseline_step or {}).get("state_means") if isinstance(baseline_step, Mapping) else {}
        if not isinstance(base_ch, Mapping):
            base_ch = {}
        if not isinstance(base_sm, Mapping):
            base_sm = {}

        horizon_windows: Dict[int, Tuple[int, int]] = {
            7: (2, 11),
            14: (10, 21),
            30: (21, 40),
        }

        horizons: Dict[str, Dict[str, Any]] = {}
        observed_count = 0
        pending_count = 0

        for h_days in EVENT_LIFECYCLE_HORIZONS_DAYS:
            h_key = f"+{h_days}d"
            target_dt = event_dt + timedelta(days=h_days)
            if target_dt > eff_cutoff:
                pending_count += 1
                horizons[h_key] = {
                    "horizon_days": h_days,
                    "target_time": target_dt.isoformat(),
                    "status": "pending_after_cutoff",
                    "observation_time": None,
                    "scene_id": None,
                    "delta_ndvi": None,
                    "delta_ndmi": None,
                    "delta_sar_vv": None,
                    "delta_vigor": None,
                    "delta_root_zone_water": None,
                    "delta_canopy_water": None,
                    "post_window_precip_mm": None,
                }
                continue

            lo_d, hi_d = horizon_windows.get(h_days, (max(1, h_days - 5), h_days + 5))
            win_start = event_dt + timedelta(days=lo_d)
            win_end = min(event_dt + timedelta(days=hi_d), eff_cutoff)
            candidates = [
                pt for pt in filtered_traj
                if pt["acq_dt"] > event_dt and win_start <= pt["acq_dt"] <= win_end
            ]
            if not candidates:
                horizons[h_key] = {
                    "horizon_days": h_days,
                    "target_time": target_dt.isoformat(),
                    "status": "no_observation_in_window",
                    "observation_time": None,
                    "scene_id": None,
                    "delta_ndvi": None,
                    "delta_ndmi": None,
                    "delta_sar_vv": None,
                    "delta_vigor": None,
                    "delta_root_zone_water": None,
                    "delta_canopy_water": None,
                    "post_window_precip_mm": round(
                        self._sum_rainfall(
                            filtered_weather,
                            start_day=(event_dt + timedelta(days=1)).date(),
                            end_day=min(target_dt, eff_cutoff).date(),
                        ),
                        2,
                    ),
                }
                continue

            best_pt = min(
                candidates,
                key=lambda pt: (abs((pt["acq_dt"] - target_dt).total_seconds()), pt["acq_dt"]),
            )
            observed_count += 1

            def _delta_of(src_map: Mapping[str, Any], b_map: Mapping[str, Any], key: str) -> Optional[float]:
                v_now = _finite_float(src_map.get(key))
                v_base = _finite_float(b_map.get(key))
                if v_now is None or v_base is None:
                    return None
                return round(v_now - v_base, 6)

            post_rain = self._sum_rainfall(
                filtered_weather,
                start_day=(event_dt + timedelta(days=1)).date(),
                end_day=best_pt["acq_dt"].date(),
            )
            horizons[h_key] = {
                "horizon_days": h_days,
                "target_time": target_dt.isoformat(),
                "status": "observed",
                "observation_time": best_pt["acquisition_time"],
                "scene_id": best_pt.get("scene_id") or None,
                "delta_ndvi": _delta_of(best_pt["obs_channels"], base_ch, "ndvi"),
                "delta_ndmi": _delta_of(best_pt["obs_channels"], base_ch, "ndmi"),
                "delta_sar_vv": _delta_of(best_pt["obs_channels"], base_ch, "sar_vv"),
                "delta_vigor": _delta_of(best_pt["state_means"], base_sm, "vigor"),
                "delta_root_zone_water": _delta_of(best_pt["state_means"], base_sm, "root_zone_water"),
                "delta_canopy_water": _delta_of(best_pt["state_means"], base_sm, "canopy_water"),
                "post_window_precip_mm": round(post_rain, 2),
            }

        return {
            "as_of_cutoff": eff_cutoff.isoformat(),
            "horizons": horizons,
            "observed_horizons_count": observed_count,
            "pending_horizons_count": pending_count,
        }

    @staticmethod
    def _make_event_key(
        event_type: str,
        event_dt: datetime,
        *,
        acquisition_time: Optional[str] = None,
        source_observation_ids: Optional[Sequence[Any]] = None,
        spatial_support_signature: Optional[Any] = None,
        event_slot: Optional[str] = None,
    ) -> str:
        etype = str(event_type or "unknown").strip().lower() or "unknown"
        dt_utc = (
            event_dt.astimezone(timezone.utc)
            if event_dt.tzinfo is not None
            else event_dt.replace(tzinfo=timezone.utc)
        )
        acq_iso = str(acquisition_time or dt_utc.isoformat()).strip()
        obs_ids = sorted({str(x).strip() for x in (source_observation_ids or ()) if str(x).strip()})
        if isinstance(spatial_support_signature, Mapping):
            spatial_sig = json.dumps(
                spatial_support_signature, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True
            )
        elif isinstance(spatial_support_signature, (list, tuple)):
            spatial_sig = json.dumps(
                list(spatial_support_signature), sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True
            )
        else:
            spatial_sig = str(spatial_support_signature or "").strip()
        slot_str = str(event_slot or "").strip()
        anchor = {
            "event_type": etype,
            "acquisition_time": acq_iso,
            "source_observation_ids": obs_ids,
            "spatial_support_signature": spatial_sig,
            "event_slot": slot_str,
        }
        short_disambig = hashlib.sha256(
            json.dumps(anchor, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        ).hexdigest()[:12]
        return f"{etype}:{dt_utc.date().isoformat()}:{short_disambig}"

    @staticmethod
    def _index_prior_event_history(
        prior_event_history: Optional[Sequence[Mapping[str, Any]]],
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Index persisted prior cycle event/hypothesis revisions by deterministic ``event_key`` (and ``event_id``) in O(1) space per entry."""
        indexed_raw: Dict[str, List[Tuple[int, str, int, Dict[str, Any]]]] = {}
        for orig_idx, raw_entry in enumerate(prior_event_history or ()):
            if not isinstance(raw_entry, Mapping):
                continue
            entry = dict(raw_entry)
            # Support nested lifecycle / payload forms as well as flat persisted SQLite rows
            payload = (
                entry.get("revision")
                if isinstance(entry.get("revision"), Mapping)
                else (
                    entry.get("revision_payload")
                    if isinstance(entry.get("revision_payload"), Mapping)
                    else (entry.get("payload") if isinstance(entry.get("payload"), Mapping) else {})
                )
            )
            s1 = (
                entry.get("stage_1_physical_change")
                if isinstance(entry.get("stage_1_physical_change"), Mapping)
                else (
                    payload.get("stage_1_physical_change")
                    if isinstance(payload.get("stage_1_physical_change"), Mapping)
                    else {}
                )
            )
            s5 = (
                entry.get("stage_5_hypothesis_revision")
                if isinstance(entry.get("stage_5_hypothesis_revision"), Mapping)
                else (
                    payload.get("stage_5_hypothesis_revision")
                    if isinstance(payload.get("stage_5_hypothesis_revision"), Mapping)
                    else {}
                )
            )
            s6 = (
                entry.get("stage_6_transferable_learning_signals")
                if isinstance(entry.get("stage_6_transferable_learning_signals"), Mapping)
                else (
                    payload.get("stage_6_transferable_learning_signals")
                    if isinstance(payload.get("stage_6_transferable_learning_signals"), Mapping)
                    else {}
                )
            )

            ev_key = str(
                entry.get("event_key")
                or s5.get("event_key")
                or s6.get("event_key")
                or payload.get("event_key")
                or ""
            ).strip()
            ev_id = str(
                entry.get("event_id")
                or s5.get("event_id")
                or s6.get("event_id")
                or payload.get("event_id")
                or ""
            ).strip()
            ev_type = str(
                entry.get("event_type")
                or entry.get("anomaly_type")
                or entry.get("intervention_type")
                or s6.get("event_type")
                or payload.get("event_type")
                or ""
            ).strip().lower()
            raw_ev_date = (
                entry.get("event_date")
                or entry.get("event_time")
                or entry.get("detected_at")
                or entry.get("timestamp")
                or s1.get("timestamp")
                or s6.get("timestamp")
                or payload.get("event_date")
                or payload.get("timestamp")
            )
            if not ev_key and ev_type and raw_ev_date is not None:
                parsed_d = _parse_utc(raw_ev_date)
                d_part = parsed_d.date().isoformat() if parsed_d is not None else str(raw_ev_date).strip()[:10]
                if len(d_part) == 10:
                    ev_key = f"{ev_type}:{d_part}"

            # Resolve top_hypothesis and revised_confidence from flat or nested fields
            top_h = (
                entry.get("top_hypothesis")
                or entry.get("revised_top_hypothesis")
                or s5.get("top_hypothesis")
                or s6.get("top_hypothesis")
                or payload.get("top_hypothesis")
                or payload.get("revised_top_hypothesis")
            )
            rev_conf = _finite_float(
                entry.get("revised_confidence")
                if entry.get("revised_confidence") is not None
                else (
                    entry.get("top_confidence")
                    if entry.get("top_confidence") is not None
                    else (
                        entry.get("confidence")
                        if entry.get("confidence") is not None
                        else (
                            s5.get("revised_confidence")
                            if s5.get("revised_confidence") is not None
                            else (
                                s6.get("revised_confidence")
                                if s6.get("revised_confidence") is not None
                                else payload.get("revised_confidence")
                            )
                        )
                    )
                )
            )
            rev_hyps = s5.get("revised_hypotheses") or payload.get("revised_hypotheses")
            if isinstance(rev_hyps, list) and rev_hyps and isinstance(rev_hyps[0], Mapping):
                if not top_h:
                    top_h = rev_hyps[0].get("hypothesis")
                if rev_conf is None:
                    rev_conf = _finite_float(rev_hyps[0].get("revised_plausibility"))

            as_of_str = str(
                entry.get("as_of_cutoff")
                or entry.get("recorded_at")
                or entry.get("created_at")
                or s5.get("as_of_cutoff")
                or s6.get("as_of_cutoff")
                or payload.get("as_of_cutoff")
                or ""
            ).strip()
            raw_rev_idx = (
                entry.get("cycle_revision_index")
                if entry.get("cycle_revision_index") is not None
                else (
                    entry.get("revision_index")
                    if entry.get("revision_index") is not None
                    else (
                        s5.get("cycle_revision_index")
                        if s5.get("cycle_revision_index") is not None
                        else payload.get("cycle_revision_index")
                    )
                )
            )
            try:
                rev_idx_int = int(raw_rev_idx) if raw_rev_idx is not None else 0
            except (TypeError, ValueError):
                rev_idx_int = 0

            normalized: Dict[str, Any] = {}
            if ev_key:
                normalized["event_key"] = ev_key
            if ev_id:
                normalized["event_id"] = ev_id
            if ev_type:
                normalized["event_type"] = ev_type
            if top_h is not None:
                normalized["top_hypothesis"] = str(top_h)
            if rev_conf is not None:
                normalized["revised_confidence"] = round(float(rev_conf), 6)
            if as_of_str:
                normalized["as_of_cutoff"] = as_of_str
            if rev_idx_int > 0:
                normalized["cycle_revision_index"] = rev_idx_int
            prior_rev_sha = str(
                entry.get("revision_sha256")
                or s5.get("revision_sha256")
                or payload.get("revision_sha256")
                or ""
            ).strip()
            if prior_rev_sha:
                normalized["revision_sha256"] = prior_rev_sha
            prev_rev_sha_link = str(
                entry.get("prev_revision_sha256")
                or entry.get("previous_revision_sha256")
                or s5.get("previous_revision_sha256")
                or payload.get("prev_revision_sha256")
                or ""
            ).strip()
            if prev_rev_sha_link:
                normalized["previous_revision_sha256"] = prev_rev_sha_link
            normalized["rewrites_historical_knowledge"] = False

            keys_to_register: List[str] = []
            if ev_key:
                keys_to_register.append(ev_key)
            if ev_id and ev_id not in keys_to_register:
                keys_to_register.append(ev_id)

            for k in keys_to_register:
                indexed_raw.setdefault(k, []).append((rev_idx_int, as_of_str, orig_idx, dict(normalized)))

        out: Dict[str, List[Dict[str, Any]]] = {}
        for k, bucket in indexed_raw.items():
            bucket.sort(key=lambda tup: (tup[0], tup[1], tup[2]))
            ordered_items: List[Dict[str, Any]] = []
            for seq_i, (_, _, _, item_dict) in enumerate(bucket, start=1):
                item_copy = dict(item_dict)
                if not item_copy.get("cycle_revision_index"):
                    item_copy["cycle_revision_index"] = seq_i
                ordered_items.append(item_copy)
            out[k] = ordered_items
        return out

    def _revise_hypotheses_append_only(
        self,
        *,
        prior_hypotheses: Sequence[Mapping[str, Any]],
        subsequent_observations: Mapping[str, Any],
        physical_context: Mapping[str, Any],
        eff_cutoff: datetime,
        event_key: str = "",
        event_id: str = "",
        prior_cycle_entries: Sequence[Mapping[str, Any]] = (),
        acquisition_time: Optional[str] = None,
        source_observation_ids: Optional[Sequence[Any]] = None,
        spatial_support_signature: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Append-only O(1) linked hypothesis revision driven strictly by post-event observations <= eff_cutoff.

        Links to prior persisted cycle revisions via ``previous_revision_sha256``,
        ``prior_revision_count``, and ``cycle_revision_index`` without copying nested
        history lists (``rewrites_historical_knowledge=False``, V44-E).
        """
        prior_map: Dict[str, float] = {
            str(item["hypothesis"]): float(item["prior_plausibility"])
            for item in prior_hypotheses
        }
        cur_weights: Dict[str, float] = dict(prior_map)
        revision_log: List[Dict[str, Any]] = []

        pre_precip = float(physical_context.get("precip_mm") or 0.0)
        pre_tmax = _finite_float(physical_context.get("tmax_max_c"))
        horizons = subsequent_observations.get("horizons") or {}

        step_idx = 0
        for h_days in EVENT_LIFECYCLE_HORIZONS_DAYS:
            h_key = f"+{h_days}d"
            h_obs = horizons.get(h_key)
            if not isinstance(h_obs, Mapping) or h_obs.get("status") != "observed":
                continue

            step_idx += 1
            d_ndvi = _finite_float(h_obs.get("delta_ndvi"))
            d_ndmi = _finite_float(h_obs.get("delta_ndmi"))
            d_vigor = _finite_float(h_obs.get("delta_vigor"))
            d_rzw = _finite_float(h_obs.get("delta_root_zone_water"))
            d_cw = _finite_float(h_obs.get("delta_canopy_water"))
            post_rain = float(h_obs.get("post_window_precip_mm") or 0.0)
            total_rain = pre_precip + post_rain

            multipliers: Dict[str, float] = {h: 1.0 for h in COMPETING_HYPOTHESIS_CATALOG}
            reasons: List[str] = []

            moisture_rebound = (
                (d_ndmi is not None and d_ndmi >= 0.03)
                or (d_cw is not None and d_cw >= 0.03)
                or (d_rzw is not None and d_rzw >= 0.025)
            )
            vigor_rebound = (d_ndvi is not None and d_ndvi >= 0.03) or (d_vigor is not None and d_vigor >= 0.03)
            sustained_vigor_loss = (d_ndvi is not None and d_ndvi <= -0.04) or (d_vigor is not None and d_vigor <= -0.04)
            moisture_loss = (
                (d_ndmi is not None and d_ndmi <= -0.03)
                or (d_rzw is not None and d_rzw <= -0.025)
                or (d_cw is not None and d_cw <= -0.03)
            )

            if moisture_rebound or vigor_rebound:
                if total_rain >= self.rain_confounder_mm:
                    multipliers["rainfall_pulse"] *= 1.55
                    multipliers["irrigation_event"] *= 1.05
                    multipliers["heat_or_drought_stress"] *= 0.65
                    multipliers["harvest_or_tillage_management"] *= 0.55
                    multipliers["disease_or_pest_pressure"] *= 0.65
                    reasons.append(f"post-event rebound with rainfall ({total_rain:.1f} mm) supports rainfall_pulse")
                else:
                    multipliers["irrigation_event"] *= 1.75
                    multipliers["rainfall_pulse"] *= 0.55
                    multipliers["heat_or_drought_stress"] *= 0.65
                    multipliers["harvest_or_tillage_management"] *= 0.50
                    multipliers["disease_or_pest_pressure"] *= 0.65
                    reasons.append(f"dry-period rebound ({total_rain:.1f} mm rain) strengthens irrigation_event")

            if sustained_vigor_loss:
                multipliers["rainfall_pulse"] *= 0.55
                multipliers["irrigation_event"] *= 0.55
                if moisture_loss or (pre_tmax is not None and pre_tmax >= self.heatwave_tmax_c - 2.0):
                    multipliers["heat_or_drought_stress"] *= 1.60
                    reasons.append("sustained vigor and moisture loss strengthens heat_or_drought_stress")
                else:
                    multipliers["disease_or_pest_pressure"] *= 1.50
                    multipliers["nutrient_deficiency"] *= 1.30
                    reasons.append("persistent vigor decline without moisture loss strengthens biotic/nutrient stress")
                if (d_ndvi is not None and d_ndvi <= -0.08) or (d_vigor is not None and d_vigor <= -0.08):
                    multipliers["harvest_or_tillage_management"] *= 1.55
                    reasons.append("deep unrecovered canopy drop strengthens harvest_or_tillage_management")

            if not (moisture_rebound or vigor_rebound or sustained_vigor_loss):
                if moisture_loss:
                    multipliers["heat_or_drought_stress"] *= 1.35
                    multipliers["irrigation_event"] *= 0.70
                    reasons.append("continued post-event drying supports heat_or_drought_stress")
                else:
                    multipliers["phenological_transition"] *= 1.30
                    reasons.append("gradual post-event trajectory stability supports phenological_transition")

            weights_before = dict(cur_weights)
            updated_raw = {h: cur_weights[h] * multipliers[h] for h in COMPETING_HYPOTHESIS_CATALOG}
            weights_after = self._normalize_hypothesis_weights(updated_raw)
            cur_weights = weights_after

            gained = [h for h in COMPETING_HYPOTHESIS_CATALOG if weights_after[h] - weights_before[h] > 1e-4]
            lost = [h for h in COMPETING_HYPOTHESIS_CATALOG if weights_after[h] - weights_before[h] < -1e-4]

            revision_log.append({
                "revision_step": step_idx,
                "horizon_key": h_key,
                "observation_time": h_obs.get("observation_time"),
                "recorded_as_of_cutoff": eff_cutoff.isoformat(),
                "rewrites_historical_knowledge": False,
                "evidence_summary": "; ".join(reasons) if reasons else "neutral follow-up observation",
                "weights_before": weights_before,
                "weights_after": weights_after,
                "gained_support": gained,
                "lost_support": lost,
            })

        ordered_revised = sorted(
            COMPETING_HYPOTHESIS_CATALOG,
            key=lambda h: (-cur_weights[h], h),
        )
        revised_hypotheses: List[Dict[str, Any]] = []
        for rank, h in enumerate(ordered_revised, start=1):
            p_w = prior_map[h]
            r_w = cur_weights[h]
            diff = round(r_w - p_w, 6)
            direction = "gained" if diff > 1e-4 else ("lost" if diff < -1e-4 else "unchanged")
            revised_hypotheses.append({
                "rank": rank,
                "hypothesis": h,
                "prior_plausibility": p_w,
                "revised_plausibility": r_w,
                "plausibility_delta": diff,
                "support_direction": direction,
            })

        # Cross-cycle append-only O(1) linked revision continuity (V4.3-G / V44-E)
        prior_list = [dict(entry) for entry in (prior_cycle_entries or ()) if isinstance(entry, Mapping)]
        last_prior = prior_list[-1] if prior_list else None
        last_prior_idx = int(last_prior.get("cycle_revision_index") or 0) if last_prior is not None else 0
        prior_revision_count = max(len(prior_list), last_prior_idx)
        cycle_revision_index = prior_revision_count + 1
        top_rev = revised_hypotheses[0]
        cur_top_h = str(top_rev["hypothesis"])
        cur_top_conf = round(float(top_rev["revised_plausibility"]), 6)

        previous_revision_sha256: Optional[str] = None
        previous_cycle_top_hypothesis: Optional[str] = None
        previous_cycle_confidence: Optional[float] = None
        confidence_delta_since_prior_cycle: Optional[float] = None
        if last_prior is not None:
            raw_prev_sha = str(
                last_prior.get("revision_sha256")
                or last_prior.get("previous_revision_sha256")
                or ""
            ).strip()
            previous_revision_sha256 = raw_prev_sha or None
            raw_prev_h = last_prior.get("top_hypothesis")
            previous_cycle_top_hypothesis = str(raw_prev_h) if raw_prev_h is not None else None
            previous_cycle_confidence = _finite_float(last_prior.get("revised_confidence"))
            if previous_cycle_confidence is not None:
                previous_cycle_confidence = round(previous_cycle_confidence, 6)
                confidence_delta_since_prior_cycle = round(cur_top_conf - previous_cycle_confidence, 6)

        return {
            "event_key": event_key,
            "event_id": event_id,
            "rewrites_historical_knowledge": False,
            "as_of_cutoff": eff_cutoff.isoformat(),
            "acquisition_time": acquisition_time,
            "source_observation_ids": [str(x) for x in (source_observation_ids or ())],
            "spatial_support_signature": spatial_support_signature,
            "top_hypothesis": cur_top_h,
            "revised_confidence": cur_top_conf,
            "revision_applied": len(revision_log) > 0,
            "cycle_revision_index": cycle_revision_index,
            "prior_revision_count": prior_revision_count,
            "previous_revision_sha256": previous_revision_sha256,
            "previous_cycle_top_hypothesis": previous_cycle_top_hypothesis,
            "previous_cycle_confidence": previous_cycle_confidence,
            "confidence_delta_since_prior_cycle": confidence_delta_since_prior_cycle,
            "prior_hypotheses": [dict(item) for item in prior_hypotheses],
            "revised_hypotheses": revised_hypotheses,
            "revision_log": revision_log,
        }

    def _build_structured_event_lifecycle(
        self,
        *,
        event_id: str,
        event_type: str,
        event_category: str,
        event_dt: datetime,
        prior_dt: Optional[datetime],
        variable_or_channel: str,
        delta: float,
        prior_scoring_delta: float,
        elapsed_days: float,
        prior_step: Optional[Mapping[str, Any]],
        event_step: Optional[Mapping[str, Any]],
        filtered_traj: Sequence[Dict[str, Any]],
        filtered_weather: Mapping[str, Dict[str, Any]],
        eff_cutoff: datetime,
        soil_context: Optional[Mapping[str, Any]],
        confounded: bool,
        confirmed_management_type: Optional[str],
        prior_history_index: Optional[Mapping[str, List[Dict[str, Any]]]] = None,
        source_observation_ids: Optional[Sequence[Any]] = None,
        spatial_support_signature: Optional[Any] = None,
        event_slot: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Build the complete 6-stage bitemporal structured historical event lifecycle (V4.2-E / V4.3-G / V44-E)."""
        eff_obs_ids = list(source_observation_ids or ())
        if not eff_obs_ids and event_step is not None:
            eff_obs_ids = list(event_step.get("source_observation_ids") or ())
            if not eff_obs_ids and event_step.get("scene_id"):
                eff_obs_ids = [str(event_step["scene_id"])]
        eff_spatial_sig = (
            spatial_support_signature
            if spatial_support_signature is not None
            else (event_step.get("spatial_support_signature") if event_step is not None else None)
        )
        event_key = self._make_event_key(
            event_type,
            event_dt,
            acquisition_time=event_dt.isoformat(),
            source_observation_ids=eff_obs_ids,
            spatial_support_signature=eff_spatial_sig,
            event_slot=event_slot,
        )

        # Stage 1: Physical Change Detection
        modality = self._infer_change_modality(variable_or_channel, event_type, event_step)
        z_score = self._compute_prior_delta_zscore(variable_or_channel, delta, event_dt, filtered_traj)
        rate_per_day = round(delta / max(1.0, elapsed_days), 6)
        stage_1 = {
            "variable_or_channel": variable_or_channel,
            "delta": round(float(delta), 6),
            "magnitude": round(abs(float(delta)), 6),
            "direction": "positive" if delta > 0 else ("negative" if delta < 0 else "neutral"),
            "z_score": z_score,
            "rate_per_day": rate_per_day,
            "elapsed_days": round(float(elapsed_days), 2),
            "timestamp": event_dt.isoformat(),
            "prior_timestamp": prior_dt.isoformat() if prior_dt is not None else None,
            "modality": modality,
        }

        # Stage 3: Pre-event Physical Context (strictly <= event_dt <= eff_cutoff)
        stage_3 = self._extract_physical_context(
            event_dt=event_dt,
            prior_step=prior_step,
            filtered_weather=filtered_weather,
            eff_cutoff=eff_cutoff,
            soil_context=soil_context,
        )

        # Stage 2: Ranked Competing Hypotheses (strictly from <= event_dt, summing to 1.0)
        stage_2 = self._build_competing_hypotheses(
            event_type=event_type,
            variable_or_channel=variable_or_channel,
            prior_scoring_delta=prior_scoring_delta,
            elapsed_days=elapsed_days,
            physical_context=stage_3,
            confirmed_management_type=confirmed_management_type,
        )

        # Stage 4: Subsequent Observations (strictly <= eff_cutoff at +7d, +14d, +30d)
        stage_4 = self._collect_subsequent_observations(
            event_dt=event_dt,
            baseline_step=event_step if event_step is not None else prior_step,
            filtered_traj=filtered_traj,
            filtered_weather=filtered_weather,
            eff_cutoff=eff_cutoff,
        )

        # Stage 5: Append-Only Hypothesis Revision (strictly from Stage 4 <= eff_cutoff + prior persisted history)
        prior_entries: Sequence[Mapping[str, Any]] = ()
        if isinstance(prior_history_index, Mapping):
            prior_entries = (
                prior_history_index.get(event_key)
                or prior_history_index.get(event_id)
                or ()
            )
        stage_5 = self._revise_hypotheses_append_only(
            prior_hypotheses=stage_2,
            subsequent_observations=stage_4,
            physical_context=stage_3,
            eff_cutoff=eff_cutoff,
            event_key=event_key,
            event_id=event_id,
            prior_cycle_entries=prior_entries,
            acquisition_time=event_dt.isoformat(),
            source_observation_ids=eff_obs_ids,
            spatial_support_signature=eff_spatial_sig,
        )

        # Stage 6: Non-Circular Transferable Learning Signals (causal_proof_claimed ALWAYS False)
        post_delta_ndvi: Optional[float] = None
        post_delta_ndmi: Optional[float] = None
        horizons = stage_4["horizons"]
        for h_days in EVENT_LIFECYCLE_HORIZONS_DAYS:
            h_obs = horizons.get(f"+{h_days}d")
            if isinstance(h_obs, Mapping) and h_obs.get("status") == "observed":
                if h_obs.get("delta_ndvi") is not None:
                    post_delta_ndvi = float(h_obs["delta_ndvi"])
                if h_obs.get("delta_ndmi") is not None:
                    post_delta_ndmi = float(h_obs["delta_ndmi"])

        top_revised = stage_5["revised_hypotheses"][0]
        stage_6 = {
            "event_id": event_id,
            "event_key": event_key,
            "event_type": event_type,
            "event_category": event_category,
            "timestamp": event_dt.isoformat(),
            "acquisition_time": event_dt.isoformat(),
            "as_of_cutoff": eff_cutoff.isoformat(),
            "pre_water_balance_mm": stage_3["water_balance_mm"],
            "pre_vigor": stage_3["pre_event_latent_state"]["vigor"],
            "post_delta_ndvi": post_delta_ndvi,
            "post_delta_ndmi": post_delta_ndmi,
            "top_hypothesis": top_revised["hypothesis"],
            "revised_confidence": top_revised["revised_plausibility"],
            "cycle_revision_index": stage_5["cycle_revision_index"],
            "prior_revision_count": stage_5["prior_revision_count"],
            "previous_revision_sha256": stage_5["previous_revision_sha256"],
            "source_observation_ids": eff_obs_ids,
            "spatial_support_signature": eff_spatial_sig,
            "confounded": bool(confounded),
            "causal_proof_claimed": False,
        }

        return {
            "event_id": event_id,
            "event_key": event_key,
            "event_type": event_type,
            "event_category": event_category,
            "acquisition_time": event_dt.isoformat(),
            "source_observation_ids": eff_obs_ids,
            "spatial_support_signature": eff_spatial_sig,
            "stage_1_physical_change": stage_1,
            "stage_2_competing_hypotheses": stage_2,
            "stage_3_physical_context": stage_3,
            "stage_4_subsequent_observations": stage_4,
            "stage_5_hypothesis_revision": stage_5,
            "stage_6_transferable_learning_signals": stage_6,
        }


__all__ = [
    "CONTRACT_VERSION",
    "EPISTEMIC_TAXONOMY",
    "COMPETING_HYPOTHESIS_CATALOG",
    "PHYSICAL_CHANGE_MODALITIES",
    "EVENT_LIFECYCLE_HORIZONS_DAYS",
    "CausalInterventionEvaluator",
]

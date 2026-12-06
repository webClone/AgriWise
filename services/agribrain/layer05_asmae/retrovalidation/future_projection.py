"""V79B: Forward prediction on held-out scenes using Hₜ and per-pixel obs.

Replaces mean-level holdout scoring with:
  y_pred = H_holdout @ h(x_training)
  y_obs  = real per-pixel observation vector from held-out scene
  error  = RMSE(y_pred[valid], y_obs[valid])
"""

from __future__ import annotations

import logging
from typing import Any, Dict, FrozenSet, List, Optional, Set

logger = logging.getLogger(__name__)


def predict_held_out_scene(
    training_state: Dict[str, List[float]],
    holdout_scene: Any,
    operator: Optional[Any] = None,
    nuisance_state: Optional[Dict[str, List[float]]] = None,
    expert_state_indices: Optional[Set[int]] = None,
) -> Dict[str, Any]:
    import math
    import numpy as np

    from ..assimilation.filter import _predict_observation_array
    from ..config import N_STATES
    from ..observation.index_state_mapping import INDEX_STATE_REGISTRY
    from ..observation.pixel_extraction import extract_pixel_observations
    from ..observation.s1_sar_model import predict_sar_observation
    from ..observation.s2_forward_model import predict_observation

    scene_id = str(getattr(holdout_scene, 'scene_id', ''))
    if operator is None or str(getattr(operator, 'scene_id', '')) != scene_id:
        return {
            'status': 'operator_identity_unavailable',
            'errors': {},
            'mean_error': None,
            'prediction_mode': 'none',
            'proxy_fallback_used': False,
            'spatial_operator_degraded': True,
            'degraded_reasons': ['operator_identity_unavailable'],
        }
    if str(getattr(operator, 'valid_support_hash', '') or '') != str(
        getattr(holdout_scene, 'valid_support_hash', '') or ''
    ):
        return {
            'status': 'support_contract_mismatch',
            'errors': {},
            'mean_error': None,
            'prediction_mode': 'none',
            'proxy_fallback_used': False,
            'spatial_operator_degraded': True,
            'degraded_reasons': ['support_contract_mismatch'],
        }
    h_matrix = getattr(operator, 'H_matrix', None)
    node_ids = sorted(training_state)
    if h_matrix is None or h_matrix.shape[1] != len(node_ids):
        return {
            'status': 'holdout_geometry_unavailable',
            'errors': {},
            'mean_error': None,
            'prediction_mode': 'none',
            'proxy_fallback_used': False,
            'spatial_operator_degraded': True,
            'degraded_reasons': ['holdout_geometry_unavailable'],
        }

    observations = extract_pixel_observations(holdout_scene)
    errors: Dict[str, float] = {}
    node_errors_by_obs: Dict[str, np.ndarray] = {}
    degraded_reasons: List[str] = []
    proxy_fallback_used = False
    spatial_operator_degraded = False

    has_built_state_matrix = False
    state_valid = True
    state_matrix: Optional[np.ndarray] = None

    def _ensure_state_matrix() -> None:
        nonlocal has_built_state_matrix, state_valid, state_matrix
        if has_built_state_matrix:
            return
        has_built_state_matrix = True
        if any(not isinstance(training_state.get(nid), list) for nid in node_ids):
            state_valid = False
            return
        if not node_ids:
            state_matrix = np.empty((0, N_STATES), dtype=float)
            return
        if not nuisance_state:
            try:
                arr = np.asarray([training_state[nid] for nid in node_ids], dtype=float)
                if arr.ndim == 2:
                    state_matrix = arr
                    return
            except (TypeError, ValueError):
                pass
        else:
            try:
                if all(nid in nuisance_state and isinstance(nuisance_state[nid], list) for nid in node_ids):
                    train_arr = np.asarray([training_state[nid] for nid in node_ids], dtype=float)
                    nuis_arr = np.asarray([nuisance_state[nid] for nid in node_ids], dtype=float)
                    if train_arr.ndim == 2 and nuis_arr.shape == train_arr.shape:
                        state_matrix = np.where(np.isnan(train_arr), nuis_arr, train_arr)
                        return
            except (TypeError, ValueError):
                pass

        # Ragged/partial fallback: build padded float64 matrix preserving None->NaN
        max_cols = max(
            max(len(training_state[nid]) for nid in node_ids),
            max((len(nuisance_state[nid]) for nid in node_ids if nuisance_state and nid in nuisance_state and isinstance(nuisance_state[nid], list)), default=0),
        )
        mat = np.full((len(node_ids), max_cols), np.nan, dtype=float)
        for row_i, nid in enumerate(node_ids):
            st = training_state[nid]
            base = nuisance_state.get(nid) if (nuisance_state and isinstance(nuisance_state.get(nid), list)) else None
            row_len = max(len(st), len(base) if base else 0)
            for col_i in range(row_len):
                val = st[col_i] if (col_i < len(st) and st[col_i] is not None) else (
                    base[col_i] if (base is not None and col_i < len(base)) else None
                )
                if val is not None:
                    try:
                        mat[row_i, col_i] = float(val)
                    except (TypeError, ValueError):
                        pass
        state_matrix = mat

    for obs_name in sorted(observations):
        pixel_observation = observations[obs_name]
        mapping = INDEX_STATE_REGISTRY.get(obs_name)
        if mapping is None or not pixel_observation.is_per_pixel:
            continue
        if pixel_observation.n_pixels != h_matrix.shape[0]:
            continue
        # When scoring an expert, only evaluate observations whose target
        # states overlap with the states the expert actually predicted.
        # Without this gate the expert receives free validation credit from
        # observation channels that depend entirely on the nuisance
        # (background) state it never modified.
        if expert_state_indices is not None:
            obs_state_set = set(mapping.target_state_indices)
            if not obs_state_set.intersection(expert_state_indices):
                continue

        _ensure_state_matrix()
        if not state_valid or state_matrix is None:
            continue

        zone_arr: Optional[np.ndarray] = None
        if state_matrix.ndim == 2 and state_matrix.shape[1] >= N_STATES:
            try:
                pred_vec = _predict_observation_array(obs_name, state_matrix, mapping.sensor)
                if pred_vec is not None and np.all(np.isfinite(pred_vec)):
                    zone_arr = np.asarray(pred_vec, dtype=float)
            except (TypeError, ValueError, IndexError, OverflowError):
                zone_arr = None
            if zone_arr is None:
                continue
        else:
            zone_prediction = []
            for node_id in node_ids:
                state = training_state.get(node_id)
                if not isinstance(state, list):
                    zone_prediction = []
                    break
                if nuisance_state and node_id in nuisance_state:
                    base = nuisance_state[node_id]
                    state = [
                        state[i] if (i < len(state) and state[i] is not None)
                        else (base[i] if i < len(base) else None)
                        for i in range(max(len(state), len(base)))
                    ]
                try:
                    prediction = (
                        predict_sar_observation(obs_name, state)
                        if mapping.sensor == 'S1'
                        else predict_observation(obs_name, state)
                    )
                except (TypeError, ValueError, IndexError, OverflowError):
                    prediction = None
                if prediction is None or not math.isfinite(float(prediction)):
                    zone_prediction = []
                    break
                zone_prediction.append(float(prediction))
            if not zone_prediction:
                continue
            zone_arr = np.asarray(zone_prediction, dtype=float)

        predicted = np.asarray(h_matrix @ zone_arr, dtype=float)
        observed = np.asarray(pixel_observation.values, dtype=float)
        valid = np.asarray(pixel_observation.valid_mask, dtype=bool)
        valid &= np.isfinite(observed) & np.isfinite(predicted)
        if not np.any(valid):
            continue
        diff_sq = np.zeros_like(observed)
        diff_sq[valid] = (predicted[valid] - observed[valid]) ** 2
        errors[obs_name] = float(np.sqrt(np.mean(diff_sq[valid])))
        try:
            h_trans = h_matrix.T if hasattr(h_matrix, "T") else h_matrix.transpose()
            valid_float = valid.astype(float)
            node_weight = np.asarray(h_trans @ valid_float).reshape(-1)
            node_diff_sum = np.asarray(h_trans @ diff_sq).reshape(-1)
            has_node_support = node_weight > 1e-9
            if not np.all(has_node_support):
                spatial_operator_degraded = True
                if 'partial_operator_node_support' not in degraded_reasons:
                    degraded_reasons.append('partial_operator_node_support')
            node_mse = np.full(node_weight.shape, np.nan, dtype=float)
            np.divide(node_diff_sum, node_weight, out=node_mse, where=has_node_support)
            node_errors_by_obs[obs_name] = np.sqrt(np.maximum(0.0, node_mse))
        except Exception as exc:
            logger.debug("Node error back-projection failed for %s: %s", obs_name, exc)
            spatial_operator_degraded = True
            proxy_fallback_used = True
            if 'node_error_backprojection_failed' not in degraded_reasons:
                degraded_reasons.append('node_error_backprojection_failed')

    if not errors:
        return {
            'status': 'no_compatible_forward_prediction',
            'errors': {},
            'mean_error': None,
            'n_observations': len(observations),
            'prediction_mode': 'none',
            'proxy_fallback_used': proxy_fallback_used,
            'spatial_operator_degraded': True,
            'degraded_reasons': degraded_reasons or ['no_compatible_forward_prediction'],
        }

    per_microzone_error: Dict[str, float] = {}
    if node_errors_by_obs:
        try:
            stacked_node_err = np.vstack(list(node_errors_by_obs.values()))
            valid_counts = np.sum(np.isfinite(stacked_node_err), axis=0)
            summed_node_err = np.nansum(stacked_node_err, axis=0)
            for node_idx, node_id in enumerate(node_ids):
                if valid_counts[node_idx] > 0:
                    per_microzone_error[node_id] = round(
                        float(summed_node_err[node_idx] / valid_counts[node_idx]), 6
                    )
        except Exception as exc:
            logger.debug("Per-microzone error aggregation failed: %s", exc)
            per_microzone_error = {}
            spatial_operator_degraded = True
            proxy_fallback_used = True
            if 'per_microzone_error_aggregation_failed' not in degraded_reasons:
                degraded_reasons.append('per_microzone_error_aggregation_failed')

    return {
        'status': 'predicted',
        'errors': errors,
        'mean_error': round(sum(errors.values()) / len(errors), 6),
        'per_microzone_error': per_microzone_error,
        'n_observations': len(errors),
        'prediction_mode': 'ht_per_pixel_exact_support',
        'proxy_fallback_used': proxy_fallback_used,
        'spatial_operator_degraded': spatial_operator_degraded,
        'degraded_reasons': degraded_reasons,
    }


persistence_baseline_held_out_scene = predict_held_out_scene


def forecast_held_out_scene(
    training_state: Dict[str, List[float]],
    holdout_scene: Any,
    operator: Optional[Any] = None,
    weather_day: Optional[dict] = None,
    crop_context: Optional[dict] = None,
    soil_context: Optional[dict] = None,
    delta_days: float = 1.0,
    rng: Optional[Any] = None,
    previous_time: Optional[Any] = None,
    current_time: Optional[Any] = None,
    weather_daily_series: Optional[dict] = None,
    management_events: Optional[List[dict]] = None,
    nuisance_state: Optional[Dict[str, List[float]]] = None,
    expert_state_indices: Optional[Set[int]] = None,
) -> Dict[str, Any]:
    """Propagate training state forward to holdout time and evaluate closure against H_holdout.

    Computes both persistence_rmse (baseline) and prospective_forecast_rmse (dynamic model),
    reporting the comparative forecast_skill_score = 1 - (forecast_rmse / persistence_rmse).
    Shares the exact same day-by-day temporal integration as normal assimilation.
    """
    import numpy as np
    from datetime import datetime, timedelta
    from ..assimilation.filter import forecast_step, _forecast_elapsed_interval
    from ..config import N_STATES

    # 1. Baseline: Frozen persistence
    persistence_result = predict_held_out_scene(
        training_state=training_state,
        holdout_scene=holdout_scene,
        operator=operator,
        nuisance_state=nuisance_state,
        expert_state_indices=expert_state_indices,
    )
    persistence_rmse = persistence_result.get("mean_error")

    # If persistence evaluation already failed (e.g. geometry mismatch or operator unavailable), return immediately
    if persistence_result.get("status") != "predicted":
        return persistence_result

    # 2. Dynamic Forward Propagation via ASMAE transition equations (shared daily temporal integration)
    forecast_degraded_reasons: List[str] = []
    forecast_proxy_fallback = False
    if delta_days > 0.0 and training_state:
        valid_nodes = [
            node for node, state in training_state.items()
            if isinstance(state, (list, tuple))
        ]
        ensemble_arr: Optional[np.ndarray] = None
        if valid_nodes:
            try:
                if not nuisance_state:
                    arr = np.asarray([training_state[node] for node in valid_nodes], dtype=float)
                    if arr.ndim == 2 and arr.shape[1] == N_STATES:
                        ensemble_arr = arr[:, None, :]
                elif all(node in nuisance_state and isinstance(nuisance_state[node], (list, tuple)) for node in valid_nodes):
                    train_arr = np.asarray([training_state[node] for node in valid_nodes], dtype=float)
                    nuis_arr = np.asarray([nuisance_state[node] for node in valid_nodes], dtype=float)
                    if train_arr.ndim == 2 and train_arr.shape[1] == N_STATES and nuis_arr.shape == train_arr.shape:
                        ensemble_arr = np.where(np.isnan(train_arr), nuis_arr, train_arr)[:, None, :]
            except (TypeError, ValueError):
                ensemble_arr = None

        if ensemble_arr is not None:
            ensemble_in: Any = ensemble_arr
        elif valid_nodes:
            effective_state = {}
            for nid in valid_nodes:
                st = training_state[nid]
                if nuisance_state:
                    base = nuisance_state.get(nid, [])
                    effective_state[nid] = [
                        st[i] if (i < len(st) and st[i] is not None)
                        else (base[i] if i < len(base) else None)
                        for i in range(max(len(st), len(base)))
                    ]
                else:
                    effective_state[nid] = st
            ensemble_in = {node: [list(state)] for node, state in effective_state.items()}
        else:
            ensemble_in = None

        if ensemble_in is not None:
            from ..deterministic import make_rng
            generator = rng or make_rng(
                "retrovalidation_forecast",
                str(getattr(holdout_scene, "scene_id", "holdout_scene")),
                str(int(delta_days * 100)),
            )

            t_holdout = current_time or getattr(holdout_scene, "acquisition_time", None)
            if previous_time and t_holdout and isinstance(previous_time, datetime) and isinstance(t_holdout, datetime) and previous_time < t_holdout:
                propagated_ens, _ = _forecast_elapsed_interval(
                    ensemble=ensemble_in,
                    previous_time=previous_time,
                    current_time=t_holdout,
                    priors={},
                    crop_context=crop_context or {},
                    rng=generator,
                    scenes=[holdout_scene],
                    weather_daily_series=weather_daily_series or ({t_holdout.strftime("%Y-%m-%d"): weather_day} if weather_day else {}),
                    soil_context=soil_context or {},
                    management_events=management_events or [],
                )
            else:
                # When exact timestamps are not provided, advance in daily steps (<= 1.0 day each)
                # to preserve nonlinear water dynamics identical to normal assimilation
                curr_ens = ensemble_in
                remaining = float(delta_days)
                while remaining > 0.0:
                    step = min(1.0, remaining)
                    curr_ens = forecast_step(
                        ensemble=curr_ens,
                        priors={},
                        crop_context=crop_context or {},
                        rng=generator,
                        weather_day=weather_day or {},
                        soil_context=soil_context or {},
                        delta_days=step,
                    )
                    remaining -= step
                propagated_ens = curr_ens

            if isinstance(propagated_ens, np.ndarray):
                propagated_state = dict(zip(valid_nodes, propagated_ens[:, 0, :].tolist()))
            else:
                propagated_state = {
                    node: propagated_ens[node][0]
                    for node in propagated_ens
                }
        else:
            propagated_state = training_state
            forecast_proxy_fallback = True
            forecast_degraded_reasons.append("forecast_ensemble_unavailable_persistence_fallback")
    else:
        propagated_state = training_state

    # 3. Evaluate Holdout Operator on Propagated State
    forecast_result = predict_held_out_scene(
        training_state=propagated_state,
        holdout_scene=holdout_scene,
        operator=operator,
        nuisance_state=nuisance_state,
        expert_state_indices=expert_state_indices,
    )
    forecast_rmse = forecast_result.get("mean_error")

    fc_pm_err = forecast_result.get("per_microzone_error") or {}
    pers_pm_err = persistence_result.get("per_microzone_error") or {}
    if not fc_pm_err and pers_pm_err:
        per_mz_error = pers_pm_err
        forecast_proxy_fallback = True
        forecast_degraded_reasons.append("per_microzone_forecast_fallback_to_persistence")
    else:
        per_mz_error = fc_pm_err

    combined_reasons = list(dict.fromkeys([
        *list(forecast_result.get("degraded_reasons") or []),
        *forecast_degraded_reasons,
    ]))
    proxy_fallback_used = bool(
        forecast_result.get("proxy_fallback_used", False) or forecast_proxy_fallback
    )
    spatial_operator_degraded = bool(
        forecast_result.get("spatial_operator_degraded", False) or forecast_proxy_fallback
    )

    skill_score = None
    if (
        persistence_rmse is not None
        and forecast_rmse is not None
        and persistence_rmse > 0.0
    ):
        skill_score = round(1.0 - (forecast_rmse / persistence_rmse), 6)

    return {
        "status": forecast_result.get("status", "predicted"),
        "errors": forecast_result.get("errors", {}),
        "mean_error": forecast_rmse,
        "per_microzone_error": per_mz_error,
        "prospective_forecast_rmse": forecast_rmse,
        "persistence_rmse": persistence_rmse,
        "forecast_skill_score": skill_score,
        "forecast_state": propagated_state,
        "n_observations": forecast_result.get("n_observations", 0),
        "prediction_mode": "dynamic_forecast_propagation",
        "delta_days": delta_days,
        "proxy_fallback_used": proxy_fallback_used,
        "spatial_operator_degraded": spatial_operator_degraded,
        "degraded_reasons": combined_reasons,
    }


"""V79A: PIT-based uncertainty calibration scoring."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from ..config import N_STATES, STATE_BOUNDS, STATE_NAMES
from ..observation.index_state_mapping import INDEX_STATE_REGISTRY
from ..observation.s1_sar_model import compute_sar_jacobian
from ..observation.s2_forward_model import compute_jacobian


def _nominal_reference_state() -> List[float]:
    return [
        0.5 * (STATE_BOUNDS[name][0] + STATE_BOUNDS[name][1])
        for name in STATE_NAMES
    ]


def _channel_observation_sigma(
    obs_name: str,
    mean_sigma_per_state: List[float],
    ref_state: List[float],
) -> Optional[float]:
    """Return predictive uncertainty sigma matched to *obs_name*'s exact physical units.

    - State-space keys (in STATE_NAMES) use that state's own posterior sigma.
    - Observation-space keys (in INDEX_STATE_REGISTRY) propagate state sigmas into
      observation space via the sensor forward Jacobian and add observation noise
      in quadrature (falling back to STATE_BOUNDS-normalized RMS over target states).
    - Unknown keys use STATE_BOUNDS-normalized dimensionless RMS sigma so raw
      chlorophyll ([0, 80] ug/cm^2) and LAI ([0, 8] m^2/m^2) sigmas never pollute
      dimensionless indices.
    """
    if obs_name in STATE_NAMES:
        idx = STATE_NAMES.index(obs_name)
        if idx < len(mean_sigma_per_state):
            sig = float(mean_sigma_per_state[idx])
            return sig if math.isfinite(sig) and sig > 1e-10 else None
        return None

    mapping = INDEX_STATE_REGISTRY.get(obs_name)
    if mapping is not None:
        jac = (
            compute_sar_jacobian(obs_name, ref_state)
            if mapping.sensor == "S1"
            else compute_jacobian(obs_name, ref_state)
        )
        if jac is not None:
            var_state_obs = 0.0
            for i in range(min(len(jac), len(mean_sigma_per_state))):
                j_val = float(jac[i])
                s_val = float(mean_sigma_per_state[i])
                if math.isfinite(j_val) and math.isfinite(s_val):
                    var_state_obs += (j_val * s_val) ** 2
        else:
            norm_vars: List[float] = []
            for idx in mapping.target_state_indices:
                if 0 <= idx < len(mean_sigma_per_state) and idx < len(STATE_NAMES):
                    lo, hi = STATE_BOUNDS[STATE_NAMES[idx]]
                    span = max(hi - lo, 1e-9)
                    norm_vars.append((float(mean_sigma_per_state[idx]) / span) ** 2)
            var_state_obs = (sum(norm_vars) / len(norm_vars)) if norm_vars else 0.0
        obs_noise = max(0.0, float(mapping.base_noise_sigma))
        sigma_obs_pred = math.sqrt(max(0.0, var_state_obs) + obs_noise * obs_noise)
        return sigma_obs_pred if math.isfinite(sigma_obs_pred) and sigma_obs_pred > 1e-10 else None

    # Generic fallback: normalized dimensionless state sigmas (never raw mixed units)
    norm_sigmas = [
        float(mean_sigma_per_state[i]) / max(STATE_BOUNDS[STATE_NAMES[i]][1] - STATE_BOUNDS[STATE_NAMES[i]][0], 1e-9)
        for i in range(min(len(mean_sigma_per_state), len(STATE_NAMES)))
    ]
    if not norm_sigmas:
        return None
    rms_norm = math.sqrt(sum(s * s for s in norm_sigmas) / len(norm_sigmas))
    return rms_norm if math.isfinite(rms_norm) and rms_norm > 1e-10 else None


def compute_calibration_score(
    holdout_errors: List[Dict[str, float]],
    sigmas: Dict[str, List[float]],
    alpha: float = 2.0,
) -> float:
    """Compute calibration score from holdout prediction errors.

    Checks what fraction of held-out observations fall within ±α*σ_y
    of the predicted value in matched observation/state units. Ideal coverage
    at α=2 is ~0.95.

    Args:
        holdout_errors: List of {obs_name: prediction_error} from holdout folds.
        sigmas: {microzone_id: [sigma_per_state]} uncertainty estimates.
        alpha: Number of standard deviations for coverage check.

    Returns:
        Calibration score in [0, 1]. Higher is better calibrated.
    """
    if not holdout_errors or not sigmas:
        return 0.0

    all_sigmas = [s for s in sigmas.values() if isinstance(s, (list, tuple)) and len(s) > 0]
    if not all_sigmas:
        return 0.0

    n_states = max(len(s) for s in all_sigmas)
    if n_states <= 0:
        return 0.0

    mean_sigma_per_state = [0.0] * n_states
    counts = [0] * n_states
    for s_vec in all_sigmas:
        for i, s in enumerate(s_vec):
            if isinstance(s, (int, float)) and math.isfinite(float(s)):
                mean_sigma_per_state[i] += max(0.0, float(s))
                counts[i] += 1
    mean_sigma_per_state = [
        mean_sigma_per_state[i] / max(counts[i], 1)
        for i in range(n_states)
    ]

    if all(s < 1e-10 for s in mean_sigma_per_state):
        return 0.0

    ref_state = _nominal_reference_state()
    total = 0
    within = 0
    for error_dict in holdout_errors:
        if not isinstance(error_dict, dict):
            continue
        for obs_name, error in error_dict.items():
            if not isinstance(error, (int, float)) or not math.isfinite(float(error)):
                continue
            sigma_pred = _channel_observation_sigma(str(obs_name), mean_sigma_per_state, ref_state)
            if sigma_pred is None or sigma_pred < 1e-10:
                continue
            total += 1
            if abs(float(error)) <= alpha * sigma_pred:
                within += 1

    if total == 0:
        return 0.0

    coverage = within / total

    # Score: how close coverage is to ideal (0.95 for α=2)
    ideal = 0.95
    deviation = abs(coverage - ideal)
    score = max(0.0, 1.0 - deviation / ideal)

    return round(score, 4)


def compute_biophysical_calibration_report(
    holdout_errors: List[Dict[str, float]],
    sigmas: Dict[str, List[float]],
    soil_clusters: Optional[Dict[str, str]] = None,
    events: Optional[List[Any]] = None,
    alpha: float = 2.0,
) -> Dict[str, Any]:
    """Compute calibration report broken down by biophysical cluster and event type.

    Ensures that uncertainty estimates are well-calibrated not just field-wide,
    but within distinct soil/hydraulic management units (e.g. sandy drainage vs retentive loam).
    """
    global_score = compute_calibration_score(holdout_errors, sigmas, alpha=alpha)
    clusters = soil_clusters or {}

    cluster_scores: Dict[str, float] = {}
    if clusters:
        # Group sigmas by cluster
        cluster_sigmas: Dict[str, Dict[str, List[float]]] = {}
        for mz_id, s_vec in sigmas.items():
            c_id = clusters.get(mz_id, "unknown")
            cluster_sigmas.setdefault(c_id, {})[mz_id] = s_vec

        for c_id, c_sigmas in cluster_sigmas.items():
            c_score = compute_calibration_score(holdout_errors, c_sigmas, alpha=alpha)
            cluster_scores[c_id] = c_score

    # Event breakdown
    event_counts: Dict[str, int] = {}
    for ev in events or []:
        etype = getattr(ev, "event_type", "unknown")
        event_counts[etype] = event_counts.get(etype, 0) + 1

    return {
        "global_calibration_score": global_score,
        "cluster_calibration_scores": cluster_scores,
        "event_counts": event_counts,
        "alpha": alpha,
        "is_calibrated": bool(global_score >= 0.70),
    }


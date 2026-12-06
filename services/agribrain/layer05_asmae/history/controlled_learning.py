"""Controlled Scientific Learning & Safe Parameter Governance (ASMAE V4-E / V4.1-D).

Proposes bounded, non-circular, cryptographically auditable parameter updates for
EnKF process/observation noise scales (``q_scale``, ``r_scale``), bounded KNKF
learned residual blend weight (``knkf_blend_weight`` in ``[0.0, 0.35]``), and
Dirichlet-regularized BMA specialist weights strictly through:
  - ``LearningDatasetAdmissionContract`` (V4-P1-06): fail-closed admission of
    worldline-verified prospective score receipts and affirmatively out-of-sample
    walk-forward residuals, canonical observation deduplication, validation-ID reuse
    prevention, and deterministic SHA-256 dataset manifest hashing.
  - Real Sequential EnKF/KNKF+BMA Held-Out Candidate Execution (V4.1-D): executes
    the genuine sequential Kalman/EnKF state-covariance recursion with BMA prior
    fusion and train-fitted KNKF residual correction (or an external full
    reconstructor callback) and scores strictly out-of-sample prior predictions
    before assimilating each held-out observation.

Safety invariants:
  - Minimum verified sample floor (default 15) and minimum fresh held-out validation
    floor (>= 2): below floor -> ``WITHHELD_INSUFFICIENT_EVIDENCE``.
  - Chronological train / held-out tail split with validation observation reuse
    exclusion (non-circular evaluation, prevents selection overfitting).
  - Bounded per-cycle updates (``max_relative_step <= 0.15`` default), hard clamped
    scales ``[0.5, 2.5]``, ``knkf_blend_weight`` in ``[0.0, 0.35]``, minimum expert
    weight floor ``>= 0.05``, simplex normalization.
  - Mandatory held-out improvement & calibration gate:
    ``candidate_crps < baseline_crps``, ``candidate_rmse <= baseline_rmse + 1e-6``,
    ``0.50 <= candidate_coverage_1sigma <= 0.90``, ``candidate_coverage_2sigma >= 0.80``.
  - Shadow-mode gate when ``plot_qualified is False`` (``CANDIDATE_SHADOW_ONLY``,
    ``production_promotion_blocked=True``).
  - Every proposal is sealed in a SHA-256 ``LearningProposalReceipt`` carrying exact
    ``rollback_parameters`` and deterministic rollback verification.
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import math
import random
from dataclasses import dataclass, fields as dataclass_fields
from datetime import date, datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from services.agribrain.layer05_asmae.assimilation.filter import (
    _forecast_elapsed_interval,
    _forecast_step_array,
    _predict_observation_array,
    clamp_ensemble,
    initialize_ensemble,
    update_step_ht,
)
from services.agribrain.layer05_asmae.bma.physics_experts import compute_physics_experts
from services.agribrain.layer05_asmae.bma.posterior import _apply_caps_and_renormalize
from services.agribrain.layer05_asmae.config import (
    BMA_EXPERTS,
    IDX_BARE_SOIL,
    IDX_BIOTIC,
    IDX_CANOPY_WATER,
    IDX_CHLOROPHYLL,
    IDX_LAI,
    IDX_PHENOLOGY,
    IDX_ROOT_ZONE_WATER,
    IDX_SALINITY,
    IDX_STRESS_MEMORY,
    IDX_STRUCTURE,
    IDX_SURFACE_WETNESS,
    IDX_VIGOR,
    N_STATES,
    STATE_BOUNDS,
    STATE_NAMES,
)
from services.agribrain.layer05_asmae.observation.index_state_mapping import (
    INDEX_STATE_REGISTRY,
    validate_forbidden_state_update,
)
from services.agribrain.layer05_asmae.observation.observation_noise import compute_observation_noise
from services.agribrain.layer05_asmae.observation.s1_sar_model import predict_sar_observation
from services.agribrain.layer05_asmae.observation.s2_forward_model import predict_observation
from services.agribrain.layer05_asmae.state.descriptors import (
    STATE_DESCRIPTORS,
    AssimilationPolicy,
)

CONTRACT_VERSION = "asmae_controlled_learning_v4"
CAUSAL_LEARNING_DIAGNOSTIC_FLAG_V45 = "asmae_causal_learning_diagnostic_v4_5"

LEARNING_MODE_CAUSAL_FORECASTING_REPLAY = "CAUSAL_FORECASTING_REPLAY"
LEARNING_MODE_RETROSPECTIVE_RECONSTRUCTION = "RETROSPECTIVE_PHYSICAL_RECONSTRUCTION"
VALID_LEARNING_REPLAY_MODES: Tuple[str, ...] = (
    LEARNING_MODE_CAUSAL_FORECASTING_REPLAY,
    LEARNING_MODE_RETROSPECTIVE_RECONSTRUCTION,
)

_ALLOWED_PROSPECTIVE_AUTHORITY_MODES: frozenset[str] = frozenset({
    "LIVE_SERVER_CLOCK_PROSPECTIVE",
    "LIVE_PROSPECTIVE_SERVER_CLOCK",
})

_DISALLOWED_SOURCE_TOKENS: frozenset[str] = frozenset({
    "mock",
    "synthetic",
    "simulated",
    "stub",
    "fallback",
    "heuristic",
    "manual_unverified",
    "caller_supplied_unverified",
})

_Q_R_MIN_SCALE = 0.5
_Q_R_MAX_SCALE = 2.5
_KNKF_MIN_WEIGHT = 0.0
_KNKF_MAX_WEIGHT = 0.35
_MIN_EXPERT_WEIGHT = 0.05

_DEFAULT_OBS_VAR_FRAC = 0.35
_STATE_CARRY_RHO0 = 0.15
_STATE_CARRY_TAU_DAYS = 14.0


def _freeze_value(val: Any) -> Any:
    """Recursively freeze nested containers into immutable MappingProxyType / tuple structures."""
    if isinstance(val, Mapping):
        return MappingProxyType({k: _freeze_value(v) for k, v in val.items()})
    if isinstance(val, (list, tuple)):
        return tuple(_freeze_value(item) for item in val)
    if isinstance(val, np.ndarray):
        return tuple(_freeze_value(item) for item in val.tolist())
    if isinstance(val, np.generic):
        return val.item()
    if isinstance(val, (set, frozenset)):
        return frozenset(_freeze_value(item) for item in val)
    if isinstance(val, (int, float, str, bool, type(None))):
        return val
    return copy.deepcopy(val)


def _unfreeze_value(val: Any) -> Any:
    """Recursively convert frozen/numpy containers to fresh plain JSON-compatible structures."""
    if isinstance(val, Mapping):
        return {k: _unfreeze_value(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_unfreeze_value(item) for item in val]
    if isinstance(val, np.ndarray):
        return _unfreeze_value(val.tolist())
    if isinstance(val, np.generic):
        return val.item()
    return val


def _canonical_json(payload: Mapping[str, Any]) -> str:
    clean = _unfreeze_value(payload)
    return json.dumps(
        clean,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=True,
        allow_nan=False,
    )


def _sha256_payload(payload: Any) -> str:
    clean = _unfreeze_value(payload)
    encoded = json.dumps(
        clean,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=True,
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _require_finite_float(val: Any, name: str) -> float:
    fv = _finite_float(val)
    if fv is None:
        raise ValueError(f"non_finite_numeric_parameter:{name}:{val!r}")
    return fv


def _allowed_state_update_mask(channel: str) -> Tuple[np.ndarray, bool]:
    """Return (boolean_mask[N_STATES], channel_has_any_allowed_target).

    Blocks any state failing ``validate_forbidden_state_update(channel, s_idx)``
    OR ``STATE_DESCRIPTORS[s_idx].assimilation_policy == AssimilationPolicy.NOT_ASSIMILATED``.
    When ``channel`` is registered in ``INDEX_STATE_REGISTRY``, at least one of its
    declared ``target_state_indices`` must also pass both checks.
    """
    ch = str(channel or "").strip().lower()
    mask = np.ones(N_STATES, dtype=bool)
    for s_idx in range(N_STATES):
        if validate_forbidden_state_update(ch, s_idx):
            mask[s_idx] = False
        elif STATE_DESCRIPTORS[s_idx].assimilation_policy == AssimilationPolicy.NOT_ASSIMILATED:
            mask[s_idx] = False
    mapping = INDEX_STATE_REGISTRY.get(ch)
    if mapping is not None:
        allowed_targets = [
            idx for idx in mapping.target_state_indices
            if 0 <= idx < N_STATES and bool(mask[idx])
        ]
        if not allowed_targets:
            return np.zeros(N_STATES, dtype=bool), False
    return mask, bool(np.any(mask))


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


def _parse_sort_ts(raw: Any) -> float:
    dt = _parse_utc(raw)
    return dt.timestamp() if dt is not None else 0.0


def _extract_bitemporal_timestamps(rec: Mapping[str, Any]) -> Dict[str, Any]:
    """Extract and preserve bitemporal availability timestamps on admitted learning records."""
    obs_raw = rec.get("observed_at")
    acq_raw = rec.get("acquisition_time")
    comm_raw = (
        rec.get("obs_committed_at")
        if rec.get("obs_committed_at") is not None
        else rec.get("committed_at")
    )
    iss_raw = rec.get("issued_at")
    sc_raw = rec.get("scored_at")

    obs_dt = _parse_utc(obs_raw) or _parse_utc(acq_raw)
    comm_dt = _parse_utc(comm_raw)
    iss_dt = _parse_utc(iss_raw)
    sc_dt = _parse_utc(sc_raw)
    acq_dt = _parse_utc(acq_raw) or _parse_utc(obs_raw)

    def _iso_or_raw(dt_val: Optional[datetime], raw_val: Any) -> Optional[str]:
        if dt_val is not None:
            return dt_val.isoformat()
        if raw_val is not None and str(raw_val).strip():
            return str(raw_val).strip()
        return None

    return {
        "observed_at": _iso_or_raw(obs_dt, obs_raw),
        "observed_ts": obs_dt.timestamp() if obs_dt is not None else None,
        "obs_committed_at": _iso_or_raw(comm_dt, comm_raw),
        "obs_committed_ts": comm_dt.timestamp() if comm_dt is not None else None,
        "issued_at": _iso_or_raw(iss_dt, iss_raw),
        "issued_ts": iss_dt.timestamp() if iss_dt is not None else None,
        "scored_at": _iso_or_raw(sc_dt, sc_raw),
        "scored_ts": sc_dt.timestamp() if sc_dt is not None else None,
        "acquisition_time": _iso_or_raw(acq_dt, acq_raw),
    }


def _gaussian_crps(y_obs: float, mu: float, sigma: float) -> float:
    sig = max(1e-6, float(sigma))
    z = (float(y_obs) - float(mu)) / sig
    pdf = math.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)
    cdf = 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))
    return sig * (z * (2.0 * cdf - 1.0) + 2.0 * pdf - 1.0 / math.sqrt(math.pi))


def _canonicalize_parameters(
    bma_weights: Mapping[str, float],
    q_scale: float,
    r_scale: float,
    knkf_blend_weight: float = 0.0,
) -> Dict[str, Any]:
    clean_w: Dict[str, float] = {}
    for k, v in sorted(bma_weights.items()):
        fv = _finite_float(v)
        if fv is not None and fv >= 0.0:
            clean_w[str(k)] = round(float(fv), 8)
    total = sum(clean_w.values())
    if clean_w and total > 0.0:
        clean_w = {k: round(v / total, 8) for k, v in clean_w.items()}
        # Absorb rounding drift on largest weight so sum == 1.0 exactly to 8 decimals
        drift = round(1.0 - sum(clean_w.values()), 8)
        if abs(drift) > 0.0:
            max_k = max(clean_w.keys(), key=lambda key: clean_w[key])
            clean_w[max_k] = round(clean_w[max_k] + drift, 8)
    knkf_clean = max(_KNKF_MIN_WEIGHT, min(_KNKF_MAX_WEIGHT, float(knkf_blend_weight)))
    return {
        "bma_weights": clean_w,
        "q_scale": round(float(q_scale), 6),
        "r_scale": round(float(r_scale), 6),
        "knkf_blend_weight": round(knkf_clean, 6),
    }


def _project_bounded_simplex(
    target: Dict[str, float],
    lower: Dict[str, float],
    upper: Dict[str, float],
) -> Dict[str, float]:
    """Project `target` onto {w : sum(w) == 1, lower[k] <= w[k] <= upper[k]} via bisection."""
    keys = sorted(target.keys())
    if not keys:
        return {}
    lo_sum = sum(lower[k] for k in keys)
    hi_sum = sum(upper[k] for k in keys)
    if lo_sum >= 1.0 - 1e-12:
        tot = max(1e-12, lo_sum)
        return {k: lower[k] / tot for k in keys}
    if hi_sum <= 1.0 + 1e-12:
        tot = max(1e-12, hi_sum)
        return {k: upper[k] / tot for k in keys}

    lo_tau = min(lower[k] - target[k] for k in keys) - 1.0
    hi_tau = max(upper[k] - target[k] for k in keys) + 1.0
    for _ in range(80):
        mid = 0.5 * (lo_tau + hi_tau)
        s = sum(max(lower[k], min(upper[k], target[k] + mid)) for k in keys)
        if s < 1.0:
            lo_tau = mid
        else:
            hi_tau = mid
    tau = 0.5 * (lo_tau + hi_tau)
    proj = {k: max(lower[k], min(upper[k], target[k] + tau)) for k in keys}
    s_final = sum(proj.values())
    if s_final > 0.0 and abs(s_final - 1.0) > 1e-12:
        proj = {k: v / s_final for k, v in proj.items()}
    return proj


def _group_records_into_acquisition_events(
    records: Sequence[Mapping[str, Any]],
    *,
    max_gap_seconds: float = 60.0,
) -> List[Dict[str, Any]]:
    """Group chronologically ordered records into acquisition-instant observation events.

    Records sharing the same acquisition instant (``|dt| <= max_gap_seconds``) or the
    same ``obs_id`` within ``max_gap_seconds`` stay together so multi-channel scenes
    (e.g. Sentinel-2 NDVI, NDMI, NDRE) are never split across train/validation or
    propagated across synthetic elapsed time between simultaneous channels (V42-P1-05).
    """
    events: List[Dict[str, Any]] = []
    for rec in records:
        obs_id = str(
            rec.get("obs_id")
            or rec.get("observation_event_id")
            or rec.get("obs_event_id")
            or rec.get("matched_observation_event_id")
            or ""
        ).strip()
        ts_val = _finite_float(rec.get("sort_ts"))
        raw_ts = (
            rec.get("timestamp")
            or rec.get("observed_at")
            or rec.get("acquisition_time")
            or rec.get("scored_at")
        )
        dt_val = _parse_utc(raw_ts)
        if ts_val is None or ts_val <= 0.0:
            ts_val = dt_val.timestamp() if dt_val is not None else 0.0
        if dt_val is None and ts_val > 0.0:
            dt_val = datetime.fromtimestamp(ts_val, tz=timezone.utc)

        if events:
            last = events[-1]
            last_ts = float(last["sort_ts"])
            same_instant = (
                ts_val > 0.0
                and last_ts > 0.0
                and abs(ts_val - last_ts) <= max_gap_seconds
            )
            same_obs = (
                bool(obs_id)
                and obs_id == last["obs_id"]
                and abs(ts_val - last_ts) <= max_gap_seconds
            )
            if same_instant or same_obs:
                last["records"].append(rec)
                if obs_id and obs_id not in last["obs_ids"]:
                    last["obs_ids"].append(obs_id)
                continue

        events.append({
            "obs_id": obs_id,
            "obs_ids": [obs_id] if obs_id else [],
            "sort_ts": float(ts_val),
            "dt": dt_val,
            "records": [rec],
        })
    return events


@dataclass(frozen=True)
class LearningDatasetAdmissionContract:
    """Fail-closed admission, deduplication, and manifest contract for controlled learning (V4-P1-06)."""

    effective_cutoff_iso: Optional[str] = None
    require_prospective_qualification_boundary: bool = True
    require_explicit_oos_flag: bool = True
    deduplicate_realized_observations: bool = True
    learning_replay_mode: str = LEARNING_MODE_CAUSAL_FORECASTING_REPLAY

    @staticmethod
    def _is_disallowed_source(rec: Mapping[str, Any]) -> bool:
        for key in ("observation_source", "source", "verification_mode"):
            raw = str(rec.get(key) or "").strip().lower()
            if not raw:
                continue
            if raw == "canonical_worldline_verified":
                continue
            if any(tok in raw for tok in _DISALLOWED_SOURCE_TOKENS):
                return True
        return False

    @staticmethod
    def _extract_expert_errors(rec: Mapping[str, Any], *, y_obs: float) -> Optional[Dict[str, float]]:
        raw_errs = rec.get("expert_errors")
        if isinstance(raw_errs, Mapping) and raw_errs:
            parsed = {
                str(k): float(v)
                for k, v in raw_errs.items()
                if _finite_float(v) is not None
            }
            if parsed:
                return parsed
        raw_preds = rec.get("expert_preds")
        if isinstance(raw_preds, Mapping) and raw_preds:
            parsed = {
                str(k): float(v) - y_obs
                for k, v in raw_preds.items()
                if _finite_float(v) is not None
            }
            if parsed:
                return parsed
        return None

    @staticmethod
    def _resolve_crop_season(rec: Mapping[str, Any]) -> str:
        cs = str(rec.get("crop_season_id") or "").strip()
        if cs:
            return cs
        ct = str(rec.get("crop_type") or "").strip()
        sy = str(rec.get("season_year") or "").strip()
        if ct and sy:
            return f"{ct}:{sy}"
        return ""

    def admit_records(
        self,
        *,
        prospective_score_receipts: Sequence[Any],
        historical_walkforward_residuals: Sequence[Any],
        effective_cutoff_dt: Optional[datetime] = None,
        learning_replay_mode: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Apply strict fail-closed admission & canonical realized-observation deduplication."""
        eff_mode = str(
            learning_replay_mode if learning_replay_mode is not None else self.learning_replay_mode
        ).strip().upper()
        if eff_mode not in VALID_LEARNING_REPLAY_MODES:
            raise ValueError(
                f"invalid_learning_replay_mode:{eff_mode!r}:allowed={VALID_LEARNING_REPLAY_MODES}"
            )
        strict_causal_mode = (eff_mode == LEARNING_MODE_CAUSAL_FORECASTING_REPLAY)

        admitted_raw: List[Dict[str, Any]] = []
        rejected_by_reason: Dict[str, int] = {}
        degraded_unprovenanced_excluded_count = 0
        degraded_unprovenanced_admitted_count = 0

        def _reject(reason: str) -> None:
            rejected_by_reason[reason] = rejected_by_reason.get(reason, 0) + 1

        eff_cutoff_ts = effective_cutoff_dt.timestamp() if effective_cutoff_dt is not None else None

        # 1. Prospective score receipts (all V4 prospective qualification boundaries enforced)
        prospective_list = list(prospective_score_receipts or ())
        for idx, raw_r in enumerate(prospective_list):
            rec = (
                raw_r.to_dict()
                if hasattr(raw_r, "to_dict")
                else (dict(raw_r) if isinstance(raw_r, Mapping) else None)
            )
            if rec is None:
                _reject("prospective_invalid_record_type")
                continue
            if rec.get("worldline_verified") is not True:
                _reject("prospective_worldline_not_verified")
                continue
            if rec.get("prospective_qualification_eligible") is not True:
                _reject("prospective_qualification_ineligible")
                continue
            if rec.get("baseline_frozen_at_issuance") is not True:
                _reject("prospective_baseline_not_frozen_at_issuance")
                continue
            auth_mode = str(rec.get("issuance_authority_mode") or "").strip().upper()
            if auth_mode == "HISTORICAL_SIMULATION_NON_PROSPECTIVE":
                _reject("prospective_historical_simulation_non_prospective")
                continue
            if auth_mode not in _ALLOWED_PROSPECTIVE_AUTHORITY_MODES:
                _reject("prospective_missing_or_invalid_issuance_authority_mode")
                continue
            if rec.get("raster_content_hash_reverified") is False:
                _reject("prospective_raster_content_hash_not_reverified")
                continue
            verif_mode = str(rec.get("verification_mode") or "").strip()
            if not (
                rec.get("raster_content_hash_reverified") is True
                or verif_mode == "canonical_worldline_verified"
            ):
                _reject("prospective_missing_raster_or_worldline_verification_proof")
                continue
            y_pers = _finite_float(rec.get("y_pers"))
            if y_pers is None:
                _reject("prospective_missing_or_nonfinite_y_pers")
                continue
            if self._is_disallowed_source(rec):
                _reject("prospective_disallowed_source")
                continue

            forecast_id = str(rec.get("forecast_id") or "").strip()
            obs_id = str(
                rec.get("observation_event_id")
                or rec.get("obs_event_id")
                or rec.get("matched_observation_event_id")
                or ""
            ).strip()
            model_version = str(rec.get("model_version") or "").strip()
            channel = str(rec.get("channel") or "").strip().lower()
            if not forecast_id or not obs_id or not model_version or not channel:
                _reject("prospective_missing_required_identity_fields")
                continue

            y_obs = _finite_float(rec.get("y_obs"))
            y_pred = _finite_float(rec.get("y_pred"))
            pred_sigma = _finite_float(rec.get("pred_sigma"))
            if y_obs is None or y_pred is None or pred_sigma is None or pred_sigma <= 0.0:
                _reject("prospective_invalid_numeric_fields")
                continue

            observed_dt = _parse_utc(rec.get("observed_at"))
            raw_comm = (
                rec.get("obs_committed_at")
                if rec.get("obs_committed_at") is not None
                else rec.get("committed_at")
            )
            obs_comm_dt = _parse_utc(raw_comm)
            scored_dt = _parse_utc(rec.get("scored_at"))
            if obs_comm_dt is None:
                if strict_causal_mode:
                    degraded_unprovenanced_excluded_count += 1
                    _reject(
                        "prospective_missing_bitemporal_timestamps"
                        if eff_cutoff_ts is not None
                        else "prospective_degraded_unprovenanced_missing_committed_at"
                    )
                    continue
                prov_status = "degraded_unprovenanced"
                is_provenanced = False
                degraded_unprovenanced_admitted_count += 1
            else:
                prov_status = "provenanced"
                is_provenanced = True

            if eff_cutoff_ts is not None:
                if observed_dt is None or scored_dt is None or (strict_causal_mode and obs_comm_dt is None):
                    _reject("prospective_missing_bitemporal_timestamps")
                    continue
                if (
                    observed_dt.timestamp() > eff_cutoff_ts
                    or (obs_comm_dt is not None and obs_comm_dt.timestamp() > eff_cutoff_ts)
                    or scored_dt.timestamp() > eff_cutoff_ts
                ):
                    _reject("prospective_after_cutoff")
                    continue

            ts_raw = rec.get("observed_at") or rec.get("scored_at") or rec.get("acquisition_time") or ""
            lead_days = _finite_float(
                rec.get("actual_lead_days")
                if rec.get("actual_lead_days") is not None
                else rec.get("horizon_days")
            )
            obs_sigma = _finite_float(rec.get("obs_sigma"))
            exp_errs = self._extract_expert_errors(rec, y_obs=y_obs)
            bitemp = _extract_bitemporal_timestamps(rec)
            admitted_raw.append({
                "origin": "prospective_verified",
                "obs_id": obs_id,
                "canonical_obs_key": f"{obs_id}::{channel}",
                "forecast_id": forecast_id,
                "model_version": model_version,
                "channel": channel,
                "crop_season_id": self._resolve_crop_season(rec),
                "timestamp": str(ts_raw),
                "sort_ts": _parse_sort_ts(ts_raw),
                "lead_days": lead_days if (lead_days is not None and lead_days >= 0.0) else float("inf"),
                "orig_idx": idx,
                "y_obs": y_obs,
                "y_pred": y_pred,
                "pred_sigma": pred_sigma,
                "obs_sigma": obs_sigma if (obs_sigma is not None and obs_sigma > 0.0) else None,
                "y_pers": y_pers,
                "expert_errors": exp_errs,
                "causal_provenance_status": prov_status,
                "is_causal_provenanced": is_provenanced,
                **bitemp,
            })

        # 2. Historical walk-forward residuals (strict affirmative is_out_of_sample=True)
        hist_list = list(historical_walkforward_residuals or ())
        base_idx = len(prospective_list)
        for offset, raw_r in enumerate(hist_list):
            rec = (
                raw_r.to_dict()
                if hasattr(raw_r, "to_dict")
                else (dict(raw_r) if isinstance(raw_r, Mapping) else None)
            )
            if rec is None:
                _reject("historical_invalid_record_type")
                continue
            if rec.get("is_in_sample") is True or rec.get("assimilated") is True:
                _reject("historical_in_sample_or_assimilated")
                continue
            if rec.get("is_out_of_sample") is not True:
                _reject("historical_missing_or_false_is_out_of_sample")
                continue
            if self._is_disallowed_source(rec):
                _reject("historical_disallowed_source")
                continue

            channel = str(rec.get("channel") or "").strip().lower()
            if not channel:
                _reject("historical_missing_channel")
                continue
            crop_season_id = self._resolve_crop_season(rec)
            if not crop_season_id:
                _reject("historical_missing_crop_season")
                continue

            ts_raw = rec.get("acquisition_time") or rec.get("observed_at") or rec.get("timestamp") or ""
            ts_str = str(ts_raw).strip()
            obs_event_id = str(
                rec.get("observation_event_id")
                or rec.get("obs_event_id")
                or rec.get("matched_observation_event_id")
                or ""
            ).strip()
            scene_id = str(rec.get("scene_id") or "").strip()
            if obs_event_id:
                obs_id = obs_event_id
            elif scene_id and ts_str:
                obs_id = f"{scene_id}@{ts_str}"
            else:
                _reject("historical_missing_observation_identifier")
                continue

            y_obs = _finite_float(rec.get("y_obs"))
            y_pred = _finite_float(
                rec.get("y_pred")
                if rec.get("y_pred") is not None
                else (rec.get("y_asmae") if rec.get("y_asmae") is not None else rec.get("y_pred_prior"))
            )
            pred_sigma = _finite_float(
                rec.get("pred_sigma") if rec.get("pred_sigma") is not None else rec.get("sigma_pred")
            )
            if y_obs is None or y_pred is None or pred_sigma is None or pred_sigma <= 0.0:
                _reject("historical_invalid_numeric_fields")
                continue

            ts_dt = _parse_utc(ts_raw)
            if eff_cutoff_ts is not None and (ts_dt is None or ts_dt.timestamp() > eff_cutoff_ts):
                _reject("historical_after_cutoff_or_missing_timestamp")
                continue

            # Explicit causal commit provenance check (V45-E-04): never synthesize comm_dt from sc_dt/obs_dt
            raw_hist_comm = (
                rec.get("obs_committed_at")
                if rec.get("obs_committed_at") is not None
                else rec.get("committed_at")
            )
            has_raw_hist_comm = raw_hist_comm is not None and str(raw_hist_comm).strip() != ""
            hist_comm_dt = _parse_utc(raw_hist_comm) if has_raw_hist_comm else None
            # Reject if either obs_committed_at or committed_at is unparseable or post-cutoff
            bad_comm_field = False
            for comm_key in ("obs_committed_at", "committed_at"):
                raw_k_val = rec.get(comm_key)
                if raw_k_val is not None and str(raw_k_val).strip():
                    c_dt = _parse_utc(raw_k_val)
                    if c_dt is None or (eff_cutoff_ts is not None and c_dt.timestamp() > eff_cutoff_ts):
                        _reject("historical_committed_after_cutoff")
                        bad_comm_field = True
                        break
            if bad_comm_field:
                continue

            if hist_comm_dt is None:
                if strict_causal_mode:
                    degraded_unprovenanced_excluded_count += 1
                    _reject("historical_degraded_unprovenanced_missing_committed_at")
                    continue
                hist_prov_status = "degraded_unprovenanced"
                hist_is_provenanced = False
                degraded_unprovenanced_admitted_count += 1
            else:
                hist_prov_status = "provenanced"
                hist_is_provenanced = True

            lead_days = _finite_float(
                rec.get("actual_lead_days")
                if rec.get("actual_lead_days") is not None
                else rec.get("horizon_days")
            )
            obs_sigma = _finite_float(rec.get("obs_sigma"))
            exp_errs = self._extract_expert_errors(rec, y_obs=y_obs)
            bitemp = _extract_bitemporal_timestamps(rec)
            admitted_raw.append({
                "origin": "historical_walkforward_oos",
                "obs_id": obs_id,
                "canonical_obs_key": f"{obs_id}::{channel}",
                "forecast_id": str(rec.get("forecast_id") or f"wf_{obs_id}"),
                "model_version": str(rec.get("model_version") or "walkforward_oos"),
                "channel": channel,
                "crop_season_id": crop_season_id,
                "timestamp": ts_str,
                "sort_ts": ts_dt.timestamp() if ts_dt is not None else 0.0,
                "lead_days": lead_days if (lead_days is not None and lead_days >= 0.0) else float("inf"),
                "orig_idx": base_idx + offset,
                "y_obs": y_obs,
                "y_pred": y_pred,
                "pred_sigma": pred_sigma,
                "obs_sigma": obs_sigma if (obs_sigma is not None and obs_sigma > 0.0) else None,
                "y_pers": _finite_float(rec.get("y_pers")),
                "expert_errors": exp_errs,
                "causal_provenance_status": hist_prov_status,
                "is_causal_provenanced": hist_is_provenanced,
                **bitemp,
            })

        # 3. Canonical deduplication per realized (obs_id, channel)
        admitted_before_dedup = len(admitted_raw)
        if self.deduplicate_realized_observations:
            grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
            for rec in admitted_raw:
                key = (rec["obs_id"], rec["channel"])
                grouped.setdefault(key, []).append(rec)

            deduped: List[Dict[str, Any]] = []
            dedup_dropped = 0
            for key in sorted(grouped.keys()):
                bucket = grouped[key]
                bucket.sort(
                    key=lambda r: (
                        0 if r["origin"] == "prospective_verified" else 1,
                        r["lead_days"],
                        r["sort_ts"],
                        r["forecast_id"],
                        r["orig_idx"],
                    )
                )
                deduped.append(bucket[0])
                dedup_dropped += len(bucket) - 1
        else:
            deduped = list(admitted_raw)
            dedup_dropped = 0

        deduped.sort(key=lambda r: (r["sort_ts"], r["obs_id"], r["channel"], r["orig_idx"]))
        rejected_total = sum(rejected_by_reason.values())
        audit = {
            "effective_cutoff": effective_cutoff_dt.isoformat() if effective_cutoff_dt is not None else None,
            "learning_replay_mode": eff_mode,
            "raw_prospective_count": len(prospective_list),
            "raw_historical_count": len(hist_list),
            "admitted_before_dedup_count": admitted_before_dedup,
            "deduplicated_observation_count": dedup_dropped,
            "eligible_sample_count": len(deduped),
            "rejected_count": rejected_total,
            "rejected_by_reason": dict(sorted(rejected_by_reason.items())),
            "degraded_unprovenanced_excluded_count": degraded_unprovenanced_excluded_count,
            "degraded_unprovenanced_admitted_count": degraded_unprovenanced_admitted_count,
            "excluded_reused_validation_count": 0,
        }
        return deduped, audit

    @staticmethod
    def compute_dataset_manifest_hash(
        records: Sequence[Mapping[str, Any]],
        *,
        train_obs_keys: Sequence[str] = (),
        heldout_obs_keys: Sequence[str] = (),
        excluded_reused_keys: Sequence[str] = (),
    ) -> str:
        train_set = set(train_obs_keys)
        heldout_set = set(heldout_obs_keys)
        reused_set = set(excluded_reused_keys)
        entries = []
        for r in records:
            ck = str(r.get("canonical_obs_key") or "")
            if ck in heldout_set:
                split_tag = "heldout"
            elif ck in reused_set:
                split_tag = "excluded_reused_validation"
            elif ck in train_set:
                split_tag = "train"
            else:
                split_tag = "withheld"
            entries.append({
                "obs_id": str(r.get("obs_id") or ""),
                "forecast_id": str(r.get("forecast_id") or ""),
                "model_version": str(r.get("model_version") or ""),
                "channel": str(r.get("channel") or ""),
                "crop_season_id": str(r.get("crop_season_id") or ""),
                "origin": str(r.get("origin") or ""),
                "timestamp": str(r.get("timestamp") or ""),
                "split": split_tag,
            })
        entries.sort(key=lambda e: (e["timestamp"], e["obs_id"], e["channel"], e["forecast_id"]))
        return _sha256_payload({"manifest_version": "learning_dataset_manifest_v4_1", "entries": entries})


@dataclass(frozen=True)
class LearningProposalReceipt:
    """Immutable, SHA-256-sealed audit receipt for a controlled parameter learning proposal."""

    contract_version: str
    proposal_id: str
    created_at: str
    status: str
    execution_mode: str
    parameters_updated: bool
    production_promotion_blocked: bool
    plot_qualified: bool
    eligible_sample_count: int
    ignored_unverified_count: int
    train_sample_count: int
    heldout_sample_count: int
    min_verified_samples: int
    max_relative_step: float
    heldout_validation_fraction: float
    previous_parameters: Mapping[str, Any]
    candidate_parameters: Mapping[str, Any]
    effective_parameters: Mapping[str, Any]
    rollback_parameters: Mapping[str, Any]
    previous_parameter_hash: str
    candidate_parameter_hash: str
    dataset_manifest_hash: str
    validation_observation_ids: Sequence[str]
    dataset_admission_audit: Mapping[str, Any]
    kalman_replay_diagnostics: Mapping[str, Any]
    train_diagnostics: Mapping[str, Any]
    heldout_metrics: Mapping[str, Any]
    block_reasons: Tuple[str, ...]
    receipt_sha256: str
    learning_tier: int = 0
    promotion_blocked_reason: Optional[str] = None
    approved: bool = False

    def __post_init__(self) -> None:
        for f in dataclass_fields(self):
            val = getattr(self, f.name)
            if f.name == "block_reasons":
                frozen = tuple(str(x) for x in (val or ()))
            elif f.name == "validation_observation_ids":
                frozen = tuple(str(x) for x in (val or ()))
            else:
                frozen = _freeze_value(val)
            object.__setattr__(self, f.name, frozen)

    def body_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {}
        for f in dataclass_fields(self):
            if f.name == "receipt_sha256":
                continue
            d[f.name] = _unfreeze_value(getattr(self, f.name))
        d["block_reasons"] = list(self.block_reasons)
        d["validation_observation_ids"] = list(self.validation_observation_ids)
        return d

    def to_dict(self) -> Dict[str, Any]:
        d = self.body_dict()
        d["receipt_sha256"] = self.receipt_sha256
        return d

    def verify_integrity(self) -> bool:
        try:
            expected_prev = _sha256_payload(_unfreeze_value(self.previous_parameters))
            expected_cand = _sha256_payload(_unfreeze_value(self.candidate_parameters))
            expected_rb = _sha256_payload(_unfreeze_value(self.rollback_parameters))
            expected_rec = _sha256_payload(self.body_dict())
        except (TypeError, ValueError):
            return False
        return (
            self.previous_parameter_hash == expected_prev
            and self.candidate_parameter_hash == expected_cand
            and expected_rb == expected_prev
            and self.receipt_sha256 == expected_rec
        )


def verify_rollback(
    receipt: Any,
    *,
    restored_bma_weights: Optional[Mapping[str, float]] = None,
    restored_q_scale: Optional[float] = None,
    restored_r_scale: Optional[float] = None,
    restored_knkf_blend_weight: Optional[float] = None,
) -> Dict[str, Any]:
    """Deterministically verify that restored parameters match a receipt's rollback snapshot."""
    if isinstance(receipt, LearningProposalReceipt):
        rec_dict = receipt.to_dict()
    elif isinstance(receipt, Mapping):
        rec_dict = dict(receipt)
    else:
        raise TypeError("receipt must be a LearningProposalReceipt or mapping")

    rb = dict(rec_dict.get("rollback_parameters") or {})
    expected_hash = str(rec_dict.get("previous_parameter_hash") or "")

    eff_bma = rb.get("bma_weights") or {} if restored_bma_weights is None else restored_bma_weights
    eff_q = float(rb.get("q_scale", 1.0)) if restored_q_scale is None else float(restored_q_scale)
    eff_r = float(rb.get("r_scale", 1.0)) if restored_r_scale is None else float(restored_r_scale)
    eff_knkf = (
        float(rb.get("knkf_blend_weight", 0.0))
        if restored_knkf_blend_weight is None
        else float(restored_knkf_blend_weight)
    )

    restored_canon = _canonicalize_parameters(eff_bma, eff_q, eff_r, eff_knkf)
    restored_hash = _sha256_payload(restored_canon)

    return {
        "rollback_verified": bool(expected_hash) and restored_hash == expected_hash,
        "expected_parameter_hash": expected_hash,
        "restored_parameter_hash": restored_hash,
        "restored_parameters": restored_canon,
    }


class ASMAECandidateModelExecutor:
    """Tier-2 parcel-level coupled 13-state EnKF + KNKF + BMA candidate-model replay executor (V4.2-D / V4.3).

    Executes TWO deterministic coupled 13-state Ensemble Square-Root Kalman Filter passes
    (baseline vs candidate parameters) over a single parcel node (``node_ids=["plot_0"]``)
    using ASMAE's genuine 13-state physical dynamics (``_forecast_step_array``), S2/S1
    observation forward models (``predict_observation`` / ``predict_sar_observation``),
    BMA physics experts (``_water_balance`` + phenology memory + coupled EnKF), and
    strictly train-fitted KNKF lag-1 residual adjustments (frozen before held-out evaluation).

    Enforces V42-P1-04 strictly prior causal initialization + causal weather availability
    filtering and V42-P1-05 zero-elapsed-time simultaneous multi-channel assimilation.
    For production promotion qualification (Tier 3), use ``ASMAESpatialCandidateModelExecutor``.
    """

    EXECUTION_MODE = "FULL_COUPLED_13STATE_ENKF_KNKF_BMA_REPLAY"
    LEARNING_TIER = 2
    is_production_grid_replay = False
    screening_only = True
    can_qualify_production_spatial_promotion = False

    def __init__(
        self,
        *,
        trajectory: Optional[Sequence[Mapping[str, Any]]] = None,
        daily_weather: Optional[Mapping[str, Mapping[str, Any]]] = None,
        crop_context: Optional[Mapping[str, Any]] = None,
        soil_context: Optional[Mapping[str, Any]] = None,
        management_events: Optional[Sequence[Any]] = None,
        n_ensemble: int = 12,
        seed: str = "asmae_coupled_13state_executor_v4_2",
        learning_replay_mode: str = LEARNING_MODE_CAUSAL_FORECASTING_REPLAY,
        causal_learning_diagnostic_flag: Optional[str] = None,
    ) -> None:
        eff_mode = str(learning_replay_mode or LEARNING_MODE_CAUSAL_FORECASTING_REPLAY).strip().upper()
        if eff_mode not in VALID_LEARNING_REPLAY_MODES:
            raise ValueError(
                f"invalid_learning_replay_mode:{learning_replay_mode!r}:allowed={VALID_LEARNING_REPLAY_MODES}"
            )
        self.learning_replay_mode: str = eff_mode
        self.causal_learning_diagnostic_flag: Optional[str] = (
            str(causal_learning_diagnostic_flag).strip()
            if causal_learning_diagnostic_flag is not None and str(causal_learning_diagnostic_flag).strip()
            else None
        )
        self._diagnostic_record_expert_blend_enabled: bool = (
            self.causal_learning_diagnostic_flag == CAUSAL_LEARNING_DIAGNOSTIC_FLAG_V45
        )
        self.trajectory: List[Dict[str, Any]] = [
            dict(step) for step in (trajectory or ()) if isinstance(step, Mapping)
        ]
        self.daily_weather: Dict[str, Dict[str, Any]] = {
            str(k)[:10]: dict(v)
            for k, v in (daily_weather or {}).items()
            if isinstance(v, Mapping)
        }
        self.crop_context: Dict[str, Any] = dict(crop_context or {})
        self.soil_context: Dict[str, Any] = dict(soil_context or {})
        self.management_events: List[Any] = list(management_events or ())
        self.n_ensemble: int = max(4, int(n_ensemble))
        self.seed: str = str(seed or "asmae_coupled_13state_executor_v4_2")
        self._state_spans: np.ndarray = np.array(
            [max(1e-6, float(STATE_BOUNDS[name][1] - STATE_BOUNDS[name][0])) for name in STATE_NAMES],
            dtype=np.float64,
        )
        self._last_weather_excluded_count: int = 0
        self._last_causal_init_mode: str = "uninformative_physical_prior_no_provenanced_checkpoint"
        self._last_init_source_ts: Optional[str] = None
        self._last_init_provenance: Dict[str, Any] = {
            "mode": self._last_causal_init_mode,
            "checkpoint_id": None,
            "event_id": None,
            "committed_at": None,
            "acquisition_time": None,
            "input_manifest_hash": None,
            "model_config_id": None,
            "rejected_unprovenanced_count": 0,
        }

    @staticmethod
    def _make_deterministic_rng(*tokens: Any) -> random.Random:
        digest = hashlib.sha256(
            "|".join(str(tok) for tok in tokens).encode("utf-8")
        ).digest()
        return random.Random(int.from_bytes(digest[:16], "big"))

    @staticmethod
    def _normalize_weather_row(row: Mapping[str, Any]) -> Dict[str, Any]:
        out = dict(row)
        rain = _finite_float(
            row.get("precipitation_mm")
            if row.get("precipitation_mm") is not None
            else (row.get("precip_mm") if row.get("precip_mm") is not None else row.get("rain"))
        )
        if rain is not None:
            out["precipitation_mm"] = rain
        et0 = _finite_float(
            row.get("et0_mm") if row.get("et0_mm") is not None else row.get("et0")
        )
        if et0 is not None:
            out["et0_mm"] = et0
        tmax = _finite_float(
            row.get("temp_max_c") if row.get("temp_max_c") is not None else row.get("tmax_c")
        )
        if tmax is not None:
            out["temp_max_c"] = tmax
        tmin = _finite_float(
            row.get("temp_min_c") if row.get("temp_min_c") is not None else row.get("tmin_c")
        )
        if tmin is not None:
            out["temp_min_c"] = tmin
        tmean = _finite_float(
            row.get("temp_mean_c") if row.get("temp_mean_c") is not None else row.get("tmean_c")
        )
        if tmean is None and tmax is not None and tmin is not None:
            tmean = 0.5 * (tmax + tmin)
        if tmean is not None:
            out["temp_mean_c"] = tmean
        return out

    def _weather_window_for_interval(
        self,
        start_dt: Optional[datetime],
        end_dt: Optional[datetime],
        max_days: Optional[int] = None,
        *,
        knowledge_cutoff_dt: Optional[datetime] = None,
    ) -> List[Tuple[str, Dict[str, Any]]]:
        """Select weather forcing rows strictly via ``filter_causal_daily_weather_at_cutoff`` (V45-E-02).

        Covers the full ``[start_day, end_day]`` interval without a 15-day truncation.
        In ``CAUSAL_FORECASTING_REPLAY`` mode, enforces publication lag and strict
        availability fail-closed semantics.
        """
        from services.agribrain.layer05_asmae.history.historical_state_reconstructor import (
            filter_causal_daily_weather_at_cutoff,
        )

        self._last_weather_excluded_count = 0
        if not self.daily_weather or end_dt is None:
            return []
        eff_k_raw = knowledge_cutoff_dt if knowledge_cutoff_dt is not None else end_dt
        eff_k = _parse_utc(eff_k_raw)
        if eff_k is None:
            return []

        end_day = end_dt.date()
        if start_dt is not None and end_dt > start_dt:
            start_day = start_dt.date()
        else:
            start_day = end_day - timedelta(days=5)
        start_iso = start_day.isoformat()
        end_iso = end_day.isoformat()

        scoped_weather: Dict[str, Dict[str, Any]] = {}
        for d_key, raw_row in self.daily_weather.items():
            d_clean = str(d_key)[:10]
            if not (start_iso <= d_clean <= end_iso) or not isinstance(raw_row, Mapping):
                continue
            row_copy = dict(raw_row)
            if row_copy.get("available_at") is None and row_copy.get("known_from") is not None:
                row_copy["available_at"] = row_copy.get("known_from")
            scoped_weather[d_clean] = row_copy

        is_causal_mode = (self.learning_replay_mode == LEARNING_MODE_CAUSAL_FORECASTING_REPLAY)
        stats: Dict[str, Any] = {}
        filtered_wx = filter_causal_daily_weather_at_cutoff(
            scoped_weather,
            cutoff_dt=end_dt,
            knowledge_cutoff_dt=eff_k if is_causal_mode else None,
            enforce_publication_lag=is_causal_mode,
            strict_causal_availability=is_causal_mode,
            stats_out=stats,
        )
        self._last_weather_excluded_count = int(stats.get("excluded_reanalysis_lag_count") or 0)
        return [
            (day_iso, self._normalize_weather_row(filtered_wx[day_iso]))
            for day_iso in sorted(filtered_wx.keys())
        ]

    def _select_strictly_prior_trajectory_init(
        self,
        first_ts: Optional[float],
    ) -> Tuple[Optional[Dict[str, Dict[str, float]]], str, Optional[str], Optional[float]]:
        """Select a strictly causal, affirmatively provenanced prior checkpoint.

        Requires ``st_ts > 0.0 and st_ts < first_ts`` AND an explicit, non-null,
        parseable ``committed_at`` (or ``knowledge_committed_at``) timestamp with
        ``comm_dt.timestamp() <= first_ts`` (V43-P1-03). Any step lacking valid
        commit provenance is rejected. Never falls back to ``self.trajectory[0]``.
        """
        unprov_mode = "uninformative_physical_prior_no_provenanced_checkpoint"
        if not self.trajectory or first_ts is None or first_ts <= 0.0:
            self._last_causal_init_mode = unprov_mode
            self._last_init_source_ts = None
            self._last_init_provenance = {
                "mode": unprov_mode,
                "checkpoint_id": None,
                "event_id": None,
                "committed_at": None,
                "acquisition_time": None,
                "input_manifest_hash": None,
                "model_config_id": None,
                "rejected_unprovenanced_count": 0,
            }
            return None, self._last_causal_init_mode, None, None

        prior_steps: List[Tuple[float, str, str, Dict[str, Any]]] = []
        rejected_unprovenanced = 0
        for step in self.trajectory:
            raw_ts = (
                step.get("acquisition_time")
                or step.get("timestamp")
                or step.get("valid_time")
            )
            st_dt = _parse_utc(raw_ts)
            st_ts = st_dt.timestamp() if st_dt is not None else 0.0
            if not (st_ts > 0.0 and st_ts < first_ts):
                continue
            comm_raw = (
                step.get("committed_at")
                if step.get("committed_at") is not None
                else step.get("knowledge_committed_at")
            )
            comm_dt = _parse_utc(comm_raw)
            if comm_dt is None or comm_dt.timestamp() > first_ts:
                rejected_unprovenanced += 1
                continue
            prior_steps.append(
                (
                    st_ts,
                    st_dt.isoformat() if st_dt is not None else "",
                    comm_dt.isoformat(),
                    step,
                )
            )

        if not prior_steps:
            self._last_causal_init_mode = unprov_mode
            self._last_init_source_ts = None
            self._last_init_provenance = {
                "mode": unprov_mode,
                "checkpoint_id": None,
                "event_id": None,
                "committed_at": None,
                "acquisition_time": None,
                "input_manifest_hash": None,
                "model_config_id": None,
                "rejected_unprovenanced_count": rejected_unprovenanced,
            }
            return None, self._last_causal_init_mode, None, None

        prior_steps.sort(key=lambda item: item[0])
        chosen_ts, chosen_iso, chosen_comm_iso, chosen = prior_steps[-1]
        means_map = chosen.get("posterior_state_means") or chosen.get("prior_state_means") or {}
        stds_map = chosen.get("posterior_state_stds") or chosen.get("prior_state_stds") or {}
        if not isinstance(means_map, Mapping) or not means_map:
            self._last_causal_init_mode = unprov_mode
            self._last_init_source_ts = None
            self._last_init_provenance = {
                "mode": unprov_mode,
                "checkpoint_id": None,
                "event_id": None,
                "committed_at": None,
                "acquisition_time": None,
                "input_manifest_hash": None,
                "model_config_id": None,
                "rejected_unprovenanced_count": rejected_unprovenanced,
            }
            return None, self._last_causal_init_mode, None, None

        init_post: Dict[str, Dict[str, float]] = {}
        for name in STATE_NAMES:
            mv = _finite_float(means_map.get(name))
            if mv is None:
                continue
            lo, hi = STATE_BOUNDS[name]
            sv = _finite_float(stds_map.get(name)) if isinstance(stds_map, Mapping) else None
            floor_sig = max(1e-4, 0.04 * (hi - lo))
            init_post[name] = {
                "mean": max(lo, min(hi, mv)),
                "sigma": max(floor_sig, sv) if (sv is not None and sv > 0.0) else floor_sig,
            }
        if not init_post:
            self._last_causal_init_mode = unprov_mode
            self._last_init_source_ts = None
            self._last_init_provenance = {
                "mode": unprov_mode,
                "checkpoint_id": None,
                "event_id": None,
                "committed_at": None,
                "acquisition_time": None,
                "input_manifest_hash": None,
                "model_config_id": None,
                "rejected_unprovenanced_count": rejected_unprovenanced,
            }
            return None, self._last_causal_init_mode, None, None

        self._last_causal_init_mode = "strictly_prior_causal_checkpoint"
        self._last_init_source_ts = chosen_iso or datetime.fromtimestamp(chosen_ts, tz=timezone.utc).isoformat()
        self._last_init_provenance = {
            "mode": self._last_causal_init_mode,
            "checkpoint_id": chosen.get("checkpoint_id"),
            "event_id": chosen.get("event_id") or chosen.get("last_obs_event_id") or chosen.get("obs_event_id"),
            "committed_at": chosen_comm_iso,
            "acquisition_time": self._last_init_source_ts,
            "input_manifest_hash": chosen.get("input_manifest_hash"),
            "model_config_id": chosen.get("model_config_id") or chosen.get("model_version"),
            "rejected_unprovenanced_count": rejected_unprovenanced,
        }
        return init_post, self._last_causal_init_mode, self._last_init_source_ts, chosen_ts

    def _initial_posterior_from_trajectory(
        self,
        first_ts: Optional[float],
    ) -> Optional[Dict[str, Dict[str, float]]]:
        init_post, _, _, _ = self._select_strictly_prior_trajectory_init(first_ts)
        return init_post

    @staticmethod
    def _forward_predict_channel(channel: str, state_vec: Sequence[float]) -> Optional[float]:
        ch = str(channel or "").strip().lower()
        if not ch:
            return None
        state_list = [float(v) for v in state_vec]
        mapping = INDEX_STATE_REGISTRY.get(ch)
        pred: Optional[float] = None
        if ch.startswith("sar_") or ch == "delta_sar" or (mapping is not None and mapping.sensor == "S1"):
            pred = predict_sar_observation(ch, state_list)
        else:
            pred = predict_observation(ch, state_list)
        if pred is None or not math.isfinite(float(pred)):
            return None
        return float(pred)

    def _causal_management_events_for_interval(
        self,
        start_dt: Optional[datetime],
        end_dt: Optional[datetime],
        *,
        knowledge_cutoff_dt: Optional[datetime] = None,
    ) -> List[Any]:
        """Select management events strictly within ``(start_dt, end_dt]`` and known by ``eff_k``."""
        if not self.management_events or end_dt is None:
            return []
        eff_k = _parse_utc(knowledge_cutoff_dt if knowledge_cutoff_dt is not None else end_dt)
        if eff_k is None:
            return []
        selected: List[Any] = []
        for ev in self.management_events:
            if isinstance(ev, Mapping):
                raw_t = (
                    ev.get("observedAt")
                    or ev.get("observed_at")
                    or ev.get("effective_start")
                    or ev.get("timestamp")
                    or ev.get("date")
                )
                raw_k = (
                    ev.get("knowledge_time")
                    or ev.get("known_from")
                    or ev.get("recorded_at")
                    or ev.get("createdAt")
                )
            else:
                raw_t = (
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
            ev_dt = _parse_utc(raw_t)
            if ev_dt is None or ev_dt > end_dt or ev_dt > eff_k:
                continue
            if start_dt is not None and ev_dt <= start_dt:
                continue
            if raw_k is not None and str(raw_k).strip() != "":
                ev_k = _parse_utc(raw_k)
                if ev_k is None or ev_k > eff_k:
                    continue
            selected.append(ev)
        return selected

    def _propagate_coupled_ensemble(
        self,
        ensemble: np.ndarray,
        *,
        prev_dt: Optional[datetime],
        cur_dt: Optional[datetime],
        dt_days: float,
        q_scale: float,
        rng: random.Random,
        wx_rows: Optional[Sequence[Tuple[str, Dict[str, Any]]]] = None,
        knowledge_cutoff_dt: Optional[datetime] = None,
        management_events: Optional[Sequence[Any]] = None,
    ) -> np.ndarray:
        """Propagate the 13-state ensemble via ``assimilation.filter._forecast_elapsed_interval`` (V45-E-02)."""
        if dt_days <= 0.0:
            return ensemble
        var_prev = np.var(ensemble, axis=1, ddof=1, keepdims=True)
        eff_wx = (
            list(wx_rows)
            if wx_rows is not None
            else self._weather_window_for_interval(
                prev_dt,
                cur_dt,
                knowledge_cutoff_dt=knowledge_cutoff_dt or cur_dt,
            )
        )
        wx_dict: Dict[str, Dict[str, Any]] = {
            str(day_iso)[:10]: self._normalize_weather_row(wx_day)
            for day_iso, wx_day in eff_wx
        }
        eff_mgmt = (
            list(management_events)
            if management_events is not None
            else self._causal_management_events_for_interval(
                prev_dt,
                cur_dt,
                knowledge_cutoff_dt=knowledge_cutoff_dt or cur_dt,
            )
        )
        work = np.array(ensemble, dtype=np.float64, copy=True)

        eff_prev_dt: Optional[datetime] = prev_dt
        eff_cur_dt: Optional[datetime] = cur_dt
        if eff_cur_dt is not None and (eff_prev_dt is None or eff_cur_dt <= eff_prev_dt):
            eff_prev_dt = eff_cur_dt - timedelta(seconds=float(dt_days) * 86400.0)

        if eff_prev_dt is not None and eff_cur_dt is not None and eff_cur_dt > eff_prev_dt:
            work, _ = _forecast_elapsed_interval(
                work,
                eff_prev_dt,
                eff_cur_dt,
                priors={},
                crop_context=self.crop_context,
                rng=rng,
                scenes=[],
                weather_daily_series=wx_dict,
                soil_context=self.soil_context,
                management_events=eff_mgmt,
            )
            work = np.asarray(work, dtype=np.float64)
        else:
            work = _forecast_step_array(
                work,
                priors={},
                crop_context=self.crop_context,
                rng=rng,
                scenes=[],
                weather_day={},
                soil_context=self.soil_context,
                management_events=eff_mgmt,
                process_day=eff_cur_dt.date().isoformat() if eff_cur_dt is not None else None,
                delta_days=dt_days,
            )

        # Preserve exact filter.py equivalence when q_scale == 1.0
        q_val = float(q_scale)
        if abs(q_val - 1.0) <= 1e-12:
            return clamp_ensemble(work)

        prop_mean = np.mean(work, axis=1, keepdims=True)
        prop_anom = work - prop_mean
        var_prop = np.var(work, axis=1, ddof=1, keepdims=True)

        # Scale the step's process-noise variance contribution by q_scale (Q_eff = q_scale * Q_base)
        damp = 0.85 ** max(0.25, min(30.0, dt_days))
        q_base_var = np.maximum(1e-10, var_prop - damp * var_prev)
        var_target = damp * var_prev + max(0.1, q_val) * q_base_var
        scale_fac = np.where(
            var_prop > 1e-12,
            np.sqrt(np.maximum(1e-12, var_target) / np.maximum(1e-12, var_prop)),
            1.0,
        )
        scale_fac = np.clip(scale_fac, 0.40, 2.50)
        scaled = prop_mean + prop_anom * scale_fac
        return clamp_ensemble(scaled)

    def _compute_bma_prior_prediction(
        self,
        *,
        channel: str,
        x_prior_mean: np.ndarray,
        y_enkf_mean: Optional[float],
        rec: Mapping[str, Any],
        bma_weights: Mapping[str, float],
        wx_rows: Sequence[Tuple[str, Dict[str, Any]]],
        recent_ndvi: Sequence[float],
        bma_node_ids: Optional[Sequence[str]] = None,
        bma_node_weights: Optional[np.ndarray] = None,
    ) -> Tuple[Optional[float], List[str]]:
        """Combine coupled 13-state EnKF prior with canonical BMA physics experts (V45-E-01)."""
        y_obs = float(rec["y_obs"])
        eff_node_ids = list(bma_node_ids) if bma_node_ids else ["plot_0"]
        enkf_val = _finite_float(y_enkf_mean)

        # 1. Canonical physics experts via bma.physics_experts.compute_physics_experts
        phys_preds: Dict[str, float] = {}
        if enkf_val is not None:
            phys_preds["asmae_causal_calibrated"] = enkf_val

        eff_soil = dict(self.soil_context)
        has_soil_hydraulics = any(
            _finite_float(eff_soil.get(k)) is not None
            for k in (
                "field_capacity",
                "theta_fc",
                "wilting_point",
                "theta_wp",
                "root_zone_water",
                "soil_moisture",
                "sm_10_40",
            )
        )
        if has_soil_hydraulics and _finite_float(eff_soil.get("root_zone_water")) is None:
            eff_soil["root_zone_water"] = float(x_prior_mean[IDX_ROOT_ZONE_WATER])

        means_for_bma: Dict[str, List[float]] = {
            str(nid): [float(v) for v in x_prior_mean]
            for nid in eff_node_ids
        }
        bma_ctx: Dict[str, Any] = {
            "weather_daily_series": [row for _, row in wx_rows] if wx_rows else [],
            "soil_context": eff_soil,
            "crop_context": self.crop_context,
            "scenes": list(rec.get("scenes") or ()),
            "plot_timeseries": [{"ndvi": float(v)} for v in recent_ndvi] if recent_ndvi else [],
            "phenology_posterior": (
                rec.get("phenology_posterior")
                or self.crop_context.get("phenology_posterior")
                or {}
            ),
            "forecast_target_time": (
                rec.get("observed_at")
                or rec.get("acquisition_time")
                or rec.get("timestamp")
            ),
            "cutoff_time": rec.get("issued_at") or rec.get("observed_at"),
        }
        expert_specs = compute_physics_experts(means_for_bma, bma_ctx)
        for exp_name, spec in expert_specs.items():
            preds_map = spec.get("predictions") if isinstance(spec, Mapping) else None
            if not isinstance(preds_map, Mapping):
                continue
            node_preds: List[float] = []
            node_w: List[float] = []
            for idx_n, nid in enumerate(eff_node_ids):
                exp_vec = preds_map.get(str(nid))
                exp_state = x_prior_mean.copy()
                if isinstance(exp_vec, Sequence) and len(exp_vec) == N_STATES:
                    for idx_s, val_s in enumerate(exp_vec):
                        fval = _finite_float(val_s)
                        if fval is not None:
                            exp_state[idx_s] = fval
                pred_ch = self._forward_predict_channel(channel, exp_state)
                if pred_ch is None:
                    continue
                w_n = (
                    float(bma_node_weights[idx_n])
                    if bma_node_weights is not None and idx_n < len(bma_node_weights)
                    else 1.0 / float(len(eff_node_ids))
                )
                if w_n > 0.0:
                    node_preds.append(pred_ch)
                    node_w.append(w_n)
            w_norm = sum(node_w)
            if node_preds and w_norm > 0.0:
                phys_preds[str(exp_name)] = sum(w * p for w, p in zip(node_w, node_preds)) / w_norm

        # 2. Explicit versioned diagnostic record-expert blend ONLY if explicitly enabled
        if self._diagnostic_record_expert_blend_enabled and bma_weights and enkf_val is not None:
            rec_exp_errs = rec.get("expert_errors")
            if not isinstance(rec_exp_errs, Mapping) or not rec_exp_errs:
                raw_preds = rec.get("expert_preds")
                if isinstance(raw_preds, Mapping) and raw_preds:
                    rec_exp_errs = {
                        str(k): float(v) - y_obs
                        for k, v in raw_preds.items()
                        if _finite_float(v) is not None
                    }
                else:
                    rec_exp_errs = None
            if isinstance(rec_exp_errs, Mapping) and all(k in rec_exp_errs for k in bma_weights):
                w_sum = sum(max(0.0, float(v)) for v in bma_weights.values())
                if w_sum > 0.0:
                    y_bma_rec = sum(
                        (max(0.0, float(bma_weights[k])) / w_sum) * (y_obs + float(rec_exp_errs[k]))
                        for k in bma_weights
                    )
                    used_experts = sorted(str(k) for k in bma_weights.keys())
                    return 0.30 * enkf_val + 0.70 * y_bma_rec, used_experts

        # 3. Canonical BMA weight caps & renormalization via bma.posterior._apply_caps_and_renormalize
        if bma_weights:
            clean_req: Dict[str, float] = {}
            for k, v in bma_weights.items():
                fv = _finite_float(v)
                if fv is not None and fv >= 0.0:
                    clean_req[str(k)] = fv

            non_enkf_req = {k: v for k, v in clean_req.items() if k != "asmae_causal_calibrated"}
            prod_non_enkf, _ = (
                _apply_caps_and_renormalize(non_enkf_req, active_ml_experts=[])
                if non_enkf_req
                else ({}, {})
            )

            w_enkf_raw = clean_req.get("asmae_causal_calibrated", 0.0)
            sum_non_enkf_raw = sum(non_enkf_req.values())
            total_raw = w_enkf_raw + sum_non_enkf_raw

            eff_weights: Dict[str, float] = {}
            if total_raw > 0.0:
                if "asmae_causal_calibrated" in clean_req:
                    eff_weights["asmae_causal_calibrated"] = w_enkf_raw / total_raw
                non_enkf_share = sum_non_enkf_raw / total_raw
                for k, w_norm in prod_non_enkf.items():
                    if k in BMA_EXPERTS:
                        eff_weights[k] = non_enkf_share * float(w_norm)

            matched_phys = {
                k: (w, phys_preds[k])
                for k, w in eff_weights.items()
                if k in phys_preds and w > 0.0
            }
            w_tot = sum(item[0] for item in matched_phys.values())
            if w_tot > 0.0:
                y_bma_phys = sum((w / w_tot) * val for w, val in matched_phys.values())
                return float(y_bma_phys), sorted(matched_phys.keys())

            if enkf_val is not None:
                return enkf_val, ["diagnostic_fallback_enkf_only_missing_expert_inputs"]

        if enkf_val is not None:
            return enkf_val, ["asmae_coupled_13state_enkf"]
        return None, ["excluded_missing_forward_model"]

    @staticmethod
    def _fit_frozen_knkf_from_train_innovations(
        train_innov_by_ch: Mapping[str, Sequence[float]],
    ) -> Dict[str, Dict[str, float]]:
        """Fit per-channel Ridge-regularized lag-1 KNKF residual predictors strictly on train innovations."""
        models: Dict[str, Dict[str, float]] = {}
        for ch, errs_seq in train_innov_by_ch.items():
            errs = [float(e) for e in errs_seq if math.isfinite(float(e))]
            n = len(errs)
            if n < 3:
                models[ch] = {"bias": 0.0, "phi": 0.0, "mean_e": 0.0}
                continue
            mean_e = sum(errs) / float(n)
            bias = (float(n) / (float(n) + 4.0)) * mean_e
            centered = [e - mean_e for e in errs]
            num = sum(centered[i - 1] * centered[i] for i in range(1, n))
            den = sum(centered[i - 1] ** 2 for i in range(1, n)) + 1e-4
            phi = max(-0.85, min(0.85, num / den))
            models[ch] = {"bias": bias, "phi": phi, "mean_e": mean_e}
        return models

    def _extract_record_fields(self, rec: Mapping[str, Any]) -> Dict[str, Any]:
        raw_obs_ts = (
            rec.get("observed_at")
            or rec.get("acquisition_time")
            or rec.get("timestamp")
            or rec.get("scored_at")
        )
        obs_dt = _parse_utc(raw_obs_ts)
        ts_val = _finite_float(rec.get("observed_ts"))
        if ts_val is None or ts_val <= 0.0:
            ts_val = _finite_float(rec.get("sort_ts"))
        if ts_val is None or ts_val <= 0.0:
            ts_val = obs_dt.timestamp() if obs_dt is not None else 0.0
        if obs_dt is None and ts_val > 0.0:
            obs_dt = datetime.fromtimestamp(ts_val, tz=timezone.utc)

        comm_ts = _finite_float(rec.get("obs_committed_ts"))
        raw_comm = (
            rec.get("obs_committed_at")
            if rec.get("obs_committed_at") is not None
            else rec.get("committed_at")
        )
        comm_dt = _parse_utc(raw_comm)
        if comm_ts is None and comm_dt is not None:
            comm_ts = comm_dt.timestamp()
        if comm_dt is None and comm_ts is not None and comm_ts > 0.0:
            comm_dt = datetime.fromtimestamp(comm_ts, tz=timezone.utc)

        # V45-E-04: Never synthesize comm_dt = sc_dt or obs_dt when commit provenance is missing!
        is_causal_provenanced = comm_dt is not None and comm_ts is not None
        causal_provenance_status = (
            "provenanced" if is_causal_provenanced else "degraded_unprovenanced"
        )

        issued_ts = _finite_float(rec.get("issued_ts"))
        iss_dt = _parse_utc(rec.get("issued_at"))
        if issued_ts is None and iss_dt is not None:
            issued_ts = iss_dt.timestamp()
        if iss_dt is None and issued_ts is not None and issued_ts > 0.0:
            iss_dt = datetime.fromtimestamp(issued_ts, tz=timezone.utc)

        if iss_dt is not None and issued_ts is not None and issued_ts > 0.0:
            pred_k_dt = iss_dt
            pred_k_ts = float(issued_ts)
        else:
            pred_k_dt = obs_dt
            pred_k_ts = float(ts_val)

        if self.learning_replay_mode == LEARNING_MODE_CAUSAL_FORECASTING_REPLAY:
            if is_causal_provenanced and comm_ts is not None:
                avail_ts: Optional[float] = max(float(ts_val), float(comm_ts))
                avail_dt: Optional[datetime] = (
                    datetime.fromtimestamp(avail_ts, tz=timezone.utc) if avail_ts > 0.0 else obs_dt
                )
            else:
                avail_ts = None
                avail_dt = None
        else:
            avail_ts = float(ts_val)
            avail_dt = datetime.fromtimestamp(avail_ts, tz=timezone.utc) if avail_ts > 0.0 else obs_dt

        obs_id = str(
            rec.get("obs_id")
            or rec.get("observation_event_id")
            or rec.get("obs_event_id")
            or rec.get("matched_observation_event_id")
            or ""
        ).strip()
        forecast_id = str(rec.get("forecast_id") or "").strip()

        return {
            "channel": str(rec.get("channel") or "ndvi").strip().lower(),
            "y_obs": float(rec["y_obs"]),
            "pred_sigma": _finite_float(rec.get("pred_sigma")),
            "obs_sigma": _finite_float(rec.get("obs_sigma")),
            "ts": float(ts_val),
            "dt": obs_dt,
            "obs_id": obs_id,
            "forecast_id": forecast_id,
            "observed_at": obs_dt.isoformat() if obs_dt is not None else (str(raw_obs_ts) if raw_obs_ts else None),
            "obs_committed_at": comm_dt.isoformat() if comm_dt is not None else (str(raw_comm) if raw_comm else None),
            "obs_committed_ts": float(comm_ts) if comm_ts is not None else None,
            "issued_at": iss_dt.isoformat() if iss_dt is not None else None,
            "issued_ts": float(issued_ts) if issued_ts is not None else None,
            "pred_k_ts": float(pred_k_ts),
            "pred_k_dt": pred_k_dt,
            "avail_ts": avail_ts,
            "avail_dt": avail_dt,
            "is_causal_provenanced": is_causal_provenanced,
            "causal_provenance_status": causal_provenance_status,
        }

    @staticmethod
    def _compute_obs_variance(info: Mapping[str, Any], *, r_scale: float) -> float:
        ch = str(info["channel"])
        obs_sig = info["obs_sigma"]
        pred_sig = info["pred_sigma"]
        if obs_sig is not None and obs_sig > 0.0:
            r_obs = obs_sig * obs_sig
        else:
            phys_sig = float(
                compute_observation_noise(ch, cloud_fraction=0.05, valid_support_fraction=0.95)
            )
            r_obs = max(1e-8, phys_sig * phys_sig)
            if pred_sig is not None and pred_sig > 0.0:
                r_obs = min(r_obs, max(1e-8, 0.75 * pred_sig * pred_sig))
        return max(1e-10, r_scale * r_obs)

    @staticmethod
    def _group_items_by_prediction_cutoff(
        items: Sequence[Dict[str, Any]],
        *,
        max_gap_seconds: float = 60.0,
    ) -> List[Dict[str, Any]]:
        """Group items chronologically by prediction knowledge cutoff (pred_k_ts) and obs_ts."""
        sorted_items = sorted(
            items,
            key=lambda it: (
                float(it["info"]["pred_k_ts"]),
                float(it["info"]["ts"]),
                str(it["info"]["obs_id"]),
                str(it["info"]["channel"]),
                int(it["orig_idx"]),
            ),
        )
        groups: List[Dict[str, Any]] = []
        for it in sorted_items:
            info = it["info"]
            pk_ts = float(info["pred_k_ts"])
            obs_ts = float(info["ts"])
            obs_id = str(info["obs_id"])
            if groups:
                last = groups[-1]
                same_pk = (
                    pk_ts > 0.0
                    and float(last["pred_k_ts"]) > 0.0
                    and abs(pk_ts - float(last["pred_k_ts"])) <= max_gap_seconds
                )
                same_obs_t = (
                    obs_ts > 0.0
                    and float(last["obs_ts"]) > 0.0
                    and abs(obs_ts - float(last["obs_ts"])) <= max_gap_seconds
                )
                same_id = bool(obs_id) and obs_id == str(last["obs_id"])
                if (same_pk and same_obs_t) or (same_id and same_pk and same_obs_t):
                    last["items"].append(it)
                    continue
            groups.append({
                "obs_id": obs_id,
                "pred_k_ts": pk_ts,
                "pred_k_dt": info["pred_k_dt"],
                "obs_ts": obs_ts,
                "obs_dt": info["dt"],
                "items": [it],
            })
        return groups

    @staticmethod
    def _group_items_for_assimilation(
        items: Sequence[Dict[str, Any]],
        *,
        max_gap_seconds: float = 60.0,
    ) -> List[Dict[str, Any]]:
        """Group eligible observations by physical acquisition instant (obs_ts) for EnSRF assimilation."""
        sorted_items = sorted(
            items,
            key=lambda it: (
                float(it["info"]["ts"]),
                str(it["info"]["obs_id"]),
                str(it["info"]["channel"]),
                int(it["orig_idx"]),
            ),
        )
        groups: List[Dict[str, Any]] = []
        for it in sorted_items:
            info = it["info"]
            obs_ts = float(info["ts"])
            obs_id = str(info["obs_id"])
            if groups:
                last = groups[-1]
                last_ts = float(last["obs_ts"])
                same_instant = obs_ts > 0.0 and last_ts > 0.0 and abs(obs_ts - last_ts) <= max_gap_seconds
                same_obs = bool(obs_id) and obs_id == str(last["obs_id"]) and abs(obs_ts - last_ts) <= max_gap_seconds
                if same_instant or same_obs:
                    last["items"].append(it)
                    continue
            groups.append({
                "obs_id": obs_id,
                "obs_ts": obs_ts,
                "obs_dt": info["dt"],
                "items": [it],
            })
        return groups

    def _execute_bitemporal_replay_pass(
        self,
        *,
        train_records: Sequence[Mapping[str, Any]],
        heldout_records: Sequence[Mapping[str, Any]],
        params: Mapping[str, Any],
        pass_tag: str,
        init_ensemble_fn: Callable[[Optional[float], random.Random], Tuple[np.ndarray, Dict[str, Any]]],
        init_rng_tag: str,
        step_rng_tag: str,
        rng_dims: Tuple[int, ...],
        eval_forward_fn: Callable[[np.ndarray, str, Mapping[str, Any]], Tuple[Optional[np.ndarray], Optional[float], Optional[float], float, np.ndarray]],
        apply_update_fn: Callable[[np.ndarray, str, float, float, Mapping[str, Any]], Tuple[np.ndarray, float, float, np.ndarray]],
        bma_node_ids: Optional[Sequence[str]] = None,
        bma_node_weights: Optional[np.ndarray] = None,
        track_management_events: bool = False,
    ) -> Dict[str, Any]:
        """Execute a strict bitemporal knowledge-time replay pass across Tier 2, Tier 3, or Tier 4."""
        q_scale = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, _require_finite_float(params.get("q_scale", 1.0), "q_scale")))
        r_scale = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, _require_finite_float(params.get("r_scale", 1.0), "r_scale")))
        bma_weights = dict(params.get("bma_weights") or {})
        knkf_weight = max(_KNKF_MIN_WEIGHT, min(_KNKF_MAX_WEIGHT, _require_finite_float(params.get("knkf_blend_weight", 0.0), "knkf_blend_weight")))
        is_causal_mode = (self.learning_replay_mode == LEARNING_MODE_CAUSAL_FORECASTING_REPLAY)

        init_rng = self._make_deterministic_rng(self.seed, init_rng_tag, *rng_dims)

        all_items: List[Dict[str, Any]] = []
        train_items: List[Dict[str, Any]] = []
        heldout_items: List[Dict[str, Any]] = []
        degraded_unprovenanced_excluded_count = 0
        degraded_unprovenanced_admitted_count = 0
        excluded_observations_audit: List[Dict[str, Any]] = []

        for idx, rec in enumerate(train_records):
            info = self._extract_record_fields(rec)
            if not info["is_causal_provenanced"]:
                if is_causal_mode:
                    degraded_unprovenanced_excluded_count += 1
                    excluded_observations_audit.append({
                        "obs_id": info["obs_id"],
                        "channel": info["channel"],
                        "causal_provenance_status": "degraded_unprovenanced",
                        "reason": "excluded_degraded_unprovenanced_missing_committed_at",
                    })
                    continue
                degraded_unprovenanced_admitted_count += 1
            item = {
                "rec": rec,
                "info": info,
                "is_heldout": False,
                "orig_idx": idx,
                "r_eff": self._compute_obs_variance(info, r_scale=r_scale),
                "train_innov": None,
                "was_deferred_at_prediction": False,
            }
            train_items.append(item)
            all_items.append(item)

        base_ho_idx = len(train_records)
        for offset, rec in enumerate(heldout_records):
            info = self._extract_record_fields(rec)
            if not info["is_causal_provenanced"]:
                if is_causal_mode:
                    degraded_unprovenanced_excluded_count += 1
                    excluded_observations_audit.append({
                        "obs_id": info["obs_id"],
                        "channel": info["channel"],
                        "causal_provenance_status": "degraded_unprovenanced",
                        "reason": "excluded_degraded_unprovenanced_missing_committed_at",
                    })
                    continue
                degraded_unprovenanced_admitted_count += 1
            item = {
                "rec": rec,
                "info": info,
                "is_heldout": True,
                "orig_idx": base_ho_idx + offset,
                "r_eff": self._compute_obs_variance(info, r_scale=r_scale),
                "train_innov": None,
                "was_deferred_at_prediction": False,
            }
            heldout_items.append(item)
            all_items.append(item)

        first_item = train_items[0] if train_items else (heldout_items[0] if heldout_items else None)
        if first_item is not None:
            cand_ts = [t for t in (first_item["info"]["ts"], first_item["info"]["pred_k_ts"]) if t > 0.0]
            first_ts: Optional[float] = min(cand_ts) if cand_ts else first_item["info"]["ts"]
        else:
            first_ts = None

        init_ens_snapshot, init_meta = init_ensemble_fn(first_ts, init_rng)
        init_ens_snapshot = clamp_ensemble(np.asarray(init_ens_snapshot, dtype=np.float64))
        causal_init_mode = init_meta["causal_init_mode"]
        init_source_ts_iso = init_meta["init_source_ts_iso"]
        init_source_ts_epoch = init_meta["init_source_ts_epoch"]

        def _make_step_rng() -> random.Random:
            return self._make_deterministic_rng(self.seed, step_rng_tag, *rng_dims)

        ensemble = init_ens_snapshot.copy()
        step_rng = _make_step_rng()
        cur_state_ts: Optional[float] = init_source_ts_epoch
        cur_state_dt: Optional[datetime] = (
            datetime.fromtimestamp(init_source_ts_epoch, tz=timezone.utc)
            if init_source_ts_epoch is not None
            else None
        )
        last_assimilated_obs_ts: Optional[float] = None
        assimilated_item_ids: set[int] = set()
        counted_assimilated_ids: set[int] = set()

        prev_innov_by_ch: Dict[str, float] = {}
        recent_ndvi: List[float] = []
        experts_used: set[str] = set()

        propagation_steps_executed = 0
        channel_updates_executed = 0
        simultaneous_event_groups_count = 0
        total_event_groups_count = 0
        weather_days_excluded_causal = 0
        management_events_applied = 0
        excluded_missing_forward_model_count = 0
        excluded_forbidden_or_not_assimilated_count = 0
        ht_spatial_updates_count = 0
        proxy_scalar_only_updates_count = 0
        self._last_step_update_meta: Dict[str, Any] = {
            "mode": "proxy_scalar_only",
            "proxy_scalar_only": True,
            "excluded_reason": None,
        }

        heldout_crps: List[float] = []
        heldout_sq_err: List[float] = []
        heldout_cov1 = 0
        heldout_cov2 = 0
        heldout_gains: List[float] = []
        heldout_gain_13_l2: List[float] = []
        heldout_post_means_13: List[np.ndarray] = []
        heldout_predictions: List[Dict[str, Any]] = []
        spatial_node_obs_stds: List[float] = []

        # Deferred buffer & withheld observation tracking (V44-F)
        obs_pool: List[Dict[str, Any]] = []
        deferred_late_observations: List[Dict[str, Any]] = []
        withheld_obs_details: Dict[str, Dict[str, Any]] = {}
        deferred_assimilated_later_ids: set[str] = set()

        def _advance_ens(
            ens_arr: np.ndarray,
            cur_ts: Optional[float],
            cur_dt: Optional[datetime],
            target_ts: float,
            target_dt: Optional[datetime],
            *,
            knowledge_cutoff_dt: Optional[datetime],
            rng_obj: random.Random,
            count_metrics: bool,
        ) -> Tuple[np.ndarray, Optional[float], Optional[datetime], List[Tuple[str, Dict[str, Any]]]]:
            nonlocal propagation_steps_executed, weather_days_excluded_causal, management_events_applied
            if cur_ts is not None and target_ts > cur_ts and cur_ts > 0.0:
                dt_days = max(0.0, (target_ts - cur_ts) / 86400.0)
                wx_start_dt = cur_dt
            else:
                dt_days = 0.0
                wx_start_dt = cur_dt

            wx_rows = self._weather_window_for_interval(
                wx_start_dt,
                target_dt,
                knowledge_cutoff_dt=knowledge_cutoff_dt,
            )
            if count_metrics:
                weather_days_excluded_causal += int(self._last_weather_excluded_count)

            out_ens = ens_arr
            if dt_days > 0.0:
                mgmt_slice = self._causal_management_events_for_interval(
                    wx_start_dt, target_dt, knowledge_cutoff_dt=knowledge_cutoff_dt
                )
                if count_metrics and track_management_events:
                    management_events_applied += len(mgmt_slice)
                out_ens = self._propagate_coupled_ensemble(
                    ens_arr,
                    prev_dt=wx_start_dt,
                    cur_dt=target_dt,
                    dt_days=dt_days,
                    q_scale=q_scale,
                    rng=rng_obj,
                    wx_rows=wx_rows,
                    knowledge_cutoff_dt=knowledge_cutoff_dt,
                    management_events=mgmt_slice,
                )
                if count_metrics:
                    propagation_steps_executed += 1

            new_ts = target_ts if target_ts > 0.0 else cur_ts
            new_dt = target_dt if target_dt is not None else cur_dt
            return out_ens, new_ts, new_dt, wx_rows

        def _is_item_eligible_at(item: Mapping[str, Any], pred_k_ts: float) -> bool:
            info = item["info"]
            if is_causal_mode:
                avail_ts = info.get("avail_ts")
                if avail_ts is None:
                    return False
                return float(avail_ts) <= pred_k_ts and float(info["ts"]) <= pred_k_ts
            return float(info["ts"]) <= pred_k_ts

        def _assimilate_obs_group(
            obs_group: Mapping[str, Any],
            *,
            knowledge_cutoff_dt: Optional[datetime],
            count_metrics: bool,
        ) -> None:
            nonlocal ensemble, cur_state_ts, cur_state_dt, last_assimilated_obs_ts
            nonlocal channel_updates_executed, excluded_missing_forward_model_count
            nonlocal excluded_forbidden_or_not_assimilated_count
            nonlocal ht_spatial_updates_count, proxy_scalar_only_updates_count

            g_items = list(obs_group.get("items") or ())
            if not g_items:
                return
            g_ts = float(obs_group["obs_ts"])
            g_dt: Optional[datetime] = obs_group.get("obs_dt")
            if g_dt is None and g_ts > 0.0:
                g_dt = datetime.fromtimestamp(g_ts, tz=timezone.utc)

            eff_k = knowledge_cutoff_dt if (is_causal_mode and knowledge_cutoff_dt is not None) else g_dt
            ensemble, cur_state_ts, cur_state_dt, wx_rows = _advance_ens(
                ensemble,
                cur_state_ts,
                cur_state_dt,
                g_ts,
                g_dt,
                knowledge_cutoff_dt=eff_k,
                rng_obj=step_rng,
                count_metrics=count_metrics,
            )

            # Compute prior BMA baseline on pre-assimilation ensemble for prev_innov_by_ch
            prior_ens = ensemble.copy()
            staged: List[Tuple[Dict[str, Any], float]] = []
            for it in g_items:
                info = it["info"]
                ch = info["channel"]
                y_ens_fwd, y_enkf_mean, p_obs_fwd, _, parcel_mean = eval_forward_fn(prior_ens, ch, it["rec"])
                if (
                    y_ens_fwd is None
                    or y_enkf_mean is None
                    or p_obs_fwd is None
                    or not math.isfinite(float(y_enkf_mean))
                    or not math.isfinite(float(p_obs_fwd))
                ):
                    if count_metrics:
                        excluded_missing_forward_model_count += 1
                        excluded_observations_audit.append({
                            "obs_id": info["obs_id"],
                            "channel": ch,
                            "reason": "excluded_missing_forward_model",
                        })
                    continue
                y_prior_bma, step_experts = self._compute_bma_prior_prediction(
                    channel=ch,
                    x_prior_mean=parcel_mean,
                    y_enkf_mean=y_enkf_mean,
                    rec=it["rec"],
                    bma_weights=bma_weights,
                    wx_rows=wx_rows,
                    recent_ndvi=recent_ndvi,
                    bma_node_ids=bma_node_ids,
                    bma_node_weights=bma_node_weights,
                )
                if y_prior_bma is None or not math.isfinite(float(y_prior_bma)):
                    if count_metrics:
                        excluded_missing_forward_model_count += 1
                    continue
                experts_used.update(step_experts)
                if it["train_innov"] is None:
                    it["train_innov"] = info["y_obs"] - y_prior_bma
                staged.append((it, float(y_prior_bma)))

            for it, y_prior_bma in staged:
                info = it["info"]
                ch = info["channel"]
                y_obs = info["y_obs"]
                self._last_step_update_meta = {
                    "mode": "proxy_scalar_only",
                    "proxy_scalar_only": True,
                    "excluded_reason": None,
                }
                ensemble, k_obs_gain, k_l2, parcel_post_13 = apply_update_fn(
                    ensemble, ch, y_obs, float(it["r_eff"]), it["rec"]
                )
                upd_meta = dict(self._last_step_update_meta or {})
                excl_reason = upd_meta.get("excluded_reason")
                oidx = int(it["orig_idx"])
                assimilated_item_ids.add(oidx)
                if excl_reason == "excluded_missing_forward_model":
                    if count_metrics:
                        excluded_missing_forward_model_count += 1
                        excluded_observations_audit.append({
                            "obs_id": info["obs_id"],
                            "channel": ch,
                            "reason": "excluded_missing_forward_model",
                        })
                    continue
                if excl_reason == "excluded_forbidden_or_not_assimilated":
                    if count_metrics:
                        excluded_forbidden_or_not_assimilated_count += 1
                        excluded_observations_audit.append({
                            "obs_id": info["obs_id"],
                            "channel": ch,
                            "reason": "excluded_forbidden_or_not_assimilated",
                        })
                    continue

                if oidx not in counted_assimilated_ids:
                    counted_assimilated_ids.add(oidx)
                    channel_updates_executed += 1
                    if upd_meta.get("mode") == "ht_per_pixel_ensrf" and not upd_meta.get("proxy_scalar_only"):
                        ht_spatial_updates_count += 1
                    else:
                        proxy_scalar_only_updates_count += 1
                    if it["was_deferred_at_prediction"]:
                        deferred_assimilated_later_ids.add(info["obs_id"] or f"idx_{oidx}")
                    if it["is_heldout"]:
                        heldout_gains.append(float(k_obs_gain))
                        heldout_gain_13_l2.append(float(k_l2))
                        heldout_post_means_13.append(parcel_post_13.copy())

                prev_innov_by_ch[ch] = y_obs - y_prior_bma
                if ch == "ndvi":
                    recent_ndvi.append(y_obs)
                    if len(recent_ndvi) > 10:
                        recent_ndvi.pop(0)

            if g_ts > 0.0:
                last_assimilated_obs_ts = (
                    g_ts if last_assimilated_obs_ts is None else max(last_assimilated_obs_ts, g_ts)
                )

        def _sync_assimilated_state_to_cutoff(
            pred_k_ts: float,
            pred_k_dt: Optional[datetime],
            exclude_indices: set[int],
            forecast_ids_at_step: Sequence[str],
        ) -> List[str]:
            nonlocal ensemble, step_rng, cur_state_ts, cur_state_dt, last_assimilated_obs_ts
            nonlocal assimilated_item_ids, deferred_late_observations

            eligible_items: List[Dict[str, Any]] = []
            withheld_here: List[str] = []
            new_deferred_buf: List[Dict[str, Any]] = []

            for it in obs_pool:
                oidx = int(it["orig_idx"])
                if oidx in exclude_indices:
                    continue
                if _is_item_eligible_at(it, pred_k_ts):
                    eligible_items.append(it)
                else:
                    info = it["info"]
                    if float(info["ts"]) <= pred_k_ts:
                        it["was_deferred_at_prediction"] = True
                        new_deferred_buf.append(it)
                        w_key = info["obs_id"] or f"idx_{oidx}"
                        withheld_here.append(w_key)
                        entry = withheld_obs_details.setdefault(
                            w_key,
                            {
                                "obs_id": info["obs_id"],
                                "observed_at": info["observed_at"],
                                "obs_committed_at": info["obs_committed_at"],
                                "withheld_at_forecast_ids": [],
                                "withheld_at_cutoffs": [],
                            },
                        )
                        for fid in forecast_ids_at_step:
                            if fid and fid not in entry["withheld_at_forecast_ids"]:
                                entry["withheld_at_forecast_ids"].append(fid)
                        cutoff_iso = pred_k_dt.isoformat() if pred_k_dt is not None else None
                        if cutoff_iso and cutoff_iso not in entry["withheld_at_cutoffs"]:
                            entry["withheld_at_cutoffs"].append(cutoff_iso)

            deferred_late_observations = new_deferred_buf
            target_ids = {int(it["orig_idx"]) for it in eligible_items}
            if target_ids == assimilated_item_ids:
                return withheld_here

            is_superset = assimilated_item_ids.issubset(target_ids)
            newly_added = [it for it in eligible_items if int(it["orig_idx"]) not in assimilated_item_ids]
            min_new_obs_ts = min((float(it["info"]["ts"]) for it in newly_added), default=float("inf"))
            ref_ts = max(float(last_assimilated_obs_ts or 0.0), float(cur_state_ts or 0.0))
            out_of_order = ref_ts > 0.0 and min_new_obs_ts < ref_ts - 60.0

            if is_superset and not out_of_order:
                for obs_g in self._group_items_for_assimilation(newly_added):
                    _assimilate_obs_group(
                        obs_g,
                        knowledge_cutoff_dt=pred_k_dt,
                        count_metrics=True,
                    )
            else:
                # Out-of-order late arrival unlocked at pred_k_ts: clean causal rebuild from initial snapshot
                ensemble = init_ens_snapshot.copy()
                step_rng = _make_step_rng()
                cur_state_ts = init_source_ts_epoch
                cur_state_dt = (
                    datetime.fromtimestamp(init_source_ts_epoch, tz=timezone.utc)
                    if init_source_ts_epoch is not None
                    else None
                )
                last_assimilated_obs_ts = None
                assimilated_item_ids = set()
                prev_innov_by_ch.clear()
                recent_ndvi.clear()
                for obs_g in self._group_items_for_assimilation(eligible_items):
                    _assimilate_obs_group(
                        obs_g,
                        knowledge_cutoff_dt=pred_k_dt,
                        count_metrics=False,
                    )

            return withheld_here

        def _process_prediction_group(ev_group: Mapping[str, Any], *, is_heldout: bool) -> None:
            nonlocal ensemble, cur_state_ts, cur_state_dt
            nonlocal heldout_cov1, heldout_cov2, total_event_groups_count, simultaneous_event_groups_count
            nonlocal excluded_missing_forward_model_count

            g_items = list(ev_group.get("items") or ())
            if not g_items:
                return
            total_event_groups_count += 1
            if len(g_items) > 1:
                simultaneous_event_groups_count += 1

            pred_k_ts = float(ev_group["pred_k_ts"])
            pred_k_dt: Optional[datetime] = ev_group.get("pred_k_dt")
            if pred_k_dt is None and pred_k_ts > 0.0:
                pred_k_dt = datetime.fromtimestamp(pred_k_ts, tz=timezone.utc)

            obs_ts = float(ev_group["obs_ts"])
            obs_dt: Optional[datetime] = ev_group.get("obs_dt")
            if obs_dt is None and obs_ts > 0.0:
                obs_dt = datetime.fromtimestamp(obs_ts, tz=timezone.utc)

            exclude_indices = {int(it["orig_idx"]) for it in g_items}
            fids_step = [str(it["info"]["forecast_id"] or "") for it in g_items]
            withheld_here = _sync_assimilated_state_to_cutoff(
                pred_k_ts,
                pred_k_dt,
                exclude_indices,
                fids_step,
            )

            eff_k_dt = pred_k_dt if is_causal_mode else obs_dt

            # Fit KNKF strictly on train innovations causally available at pred_k_ts
            if is_heldout and knkf_weight > 0.0:
                eligible_train_innov: Dict[str, List[float]] = {}
                for t_it in train_items:
                    if _is_item_eligible_at(t_it, pred_k_ts) and t_it["train_innov"] is not None:
                        eligible_train_innov.setdefault(t_it["info"]["channel"], []).append(
                            float(t_it["train_innov"])
                        )
                frozen_knkf_models = self._fit_frozen_knkf_from_train_innovations(eligible_train_innov)
            else:
                frozen_knkf_models = {}

            # Advance state causally and obtain prior ensemble for target valid time obs_ts
            if obs_ts > pred_k_ts + 60.0 and pred_k_ts > 0.0:
                # Forecast issued at pred_k_dt for future target obs_dt: keep persistent state at pred_k_dt
                ensemble, cur_state_ts, cur_state_dt, _ = _advance_ens(
                    ensemble,
                    cur_state_ts,
                    cur_state_dt,
                    pred_k_ts,
                    pred_k_dt,
                    knowledge_cutoff_dt=eff_k_dt,
                    rng_obj=step_rng,
                    count_metrics=True,
                )
                fc_rng = self._make_deterministic_rng(
                    self.seed,
                    pass_tag,
                    "forecast_copy",
                    round(pred_k_ts, 3),
                    round(obs_ts, 3),
                    *rng_dims,
                )
                prior_ens, _, _, wx_rows = _advance_ens(
                    ensemble.copy(),
                    cur_state_ts,
                    cur_state_dt,
                    obs_ts,
                    obs_dt,
                    knowledge_cutoff_dt=eff_k_dt,
                    rng_obj=fc_rng,
                    count_metrics=False,
                )
            else:
                ensemble, cur_state_ts, cur_state_dt, wx_rows = _advance_ens(
                    ensemble,
                    cur_state_ts,
                    cur_state_dt,
                    obs_ts,
                    obs_dt,
                    knowledge_cutoff_dt=eff_k_dt,
                    rng_obj=step_rng,
                    count_metrics=True,
                )
                prior_ens = ensemble.copy()

            # Score all simultaneous channels against the SAME pre-assimilation prior!
            for it in g_items:
                info = it["info"]
                ch = info["channel"]
                y_obs = info["y_obs"]

                y_ens_fwd, y_enkf_prior_mean, p_prior_obs, sp_std, prior_parcel_mean = eval_forward_fn(
                    prior_ens, ch, it["rec"]
                )
                if (
                    y_ens_fwd is None
                    or y_enkf_prior_mean is None
                    or p_prior_obs is None
                    or not math.isfinite(float(y_enkf_prior_mean))
                    or not math.isfinite(float(p_prior_obs))
                ):
                    excluded_missing_forward_model_count += 1
                    excluded_observations_audit.append({
                        "obs_id": info["obs_id"],
                        "channel": ch,
                        "reason": "excluded_missing_forward_model",
                    })
                    continue

                spatial_node_obs_stds.append(sp_std)

                y_prior_bma, step_experts = self._compute_bma_prior_prediction(
                    channel=ch,
                    x_prior_mean=prior_parcel_mean,
                    y_enkf_mean=y_enkf_prior_mean,
                    rec=it["rec"],
                    bma_weights=bma_weights,
                    wx_rows=wx_rows,
                    recent_ndvi=recent_ndvi,
                    bma_node_ids=bma_node_ids,
                    bma_node_weights=bma_node_weights,
                )
                if y_prior_bma is None or not math.isfinite(float(y_prior_bma)):
                    excluded_missing_forward_model_count += 1
                    continue
                experts_used.update(step_experts)

                if is_heldout and knkf_weight > 0.0:
                    km = frozen_knkf_models.get(ch) or {}
                    bias_c = float(km.get("bias", 0.0))
                    phi_c = float(km.get("phi", 0.0))
                    mean_e_c = float(km.get("mean_e", 0.0))
                    prev_e = float(prev_innov_by_ch.get(ch, mean_e_c))
                    knkf_rhat = bias_c + phi_c * (prev_e - mean_e_c)
                    y_prior_pred = float(y_prior_bma) + knkf_weight * knkf_rhat
                else:
                    y_prior_pred = float(y_prior_bma)

                r_eff = float(it["r_eff"])
                s_prior = max(1e-10, float(p_prior_obs) + r_eff)
                sigma_prior = math.sqrt(s_prior)

                it["train_innov"] = y_obs - float(y_prior_bma)

                if is_heldout:
                    innov_score = y_obs - y_prior_pred
                    heldout_crps.append(_gaussian_crps(y_obs, y_prior_pred, sigma_prior))
                    heldout_sq_err.append(innov_score * innov_score)
                    abs_z = abs(innov_score) / sigma_prior
                    if abs_z <= 1.0:
                        heldout_cov1 += 1
                    if abs_z <= 2.0:
                        heldout_cov2 += 1
                    has_ht_op = (
                        isinstance(it["rec"], Mapping)
                        and getattr(it["rec"].get("operator"), "H_matrix", None) is not None
                        and it["rec"].get("scene") is not None
                    )
                    heldout_predictions.append({
                        "forecast_id": info["forecast_id"],
                        "obs_id": info["obs_id"],
                        "channel": ch,
                        "observed_at": info["observed_at"],
                        "obs_committed_at": info["obs_committed_at"],
                        "issued_at": info["issued_at"],
                        "prediction_knowledge_cutoff": pred_k_dt.isoformat() if pred_k_dt is not None else None,
                        "y_obs": y_obs,
                        "y_pred": float(y_prior_pred),
                        "pred_sigma": float(sigma_prior),
                        "deferred_obs_ids_at_prediction": list(withheld_here),
                        "causal_provenance_status": info["causal_provenance_status"],
                        "proxy_scalar_only": not bool(has_ht_op),
                    })

            for it in g_items:
                obs_pool.append(it)

        train_pred_groups = self._group_items_by_prediction_cutoff(train_items)
        heldout_pred_groups = self._group_items_by_prediction_cutoff(heldout_items)

        for ev_g in train_pred_groups:
            _process_prediction_group(ev_g, is_heldout=False)

        for ev_g in heldout_pred_groups:
            _process_prediction_group(ev_g, is_heldout=True)

        # Final post-prediction flush: assimilate any remaining observations once all predictions are scored
        remaining_unassimilated = [
            it for it in obs_pool if int(it["orig_idx"]) not in counted_assimilated_ids
        ]
        if remaining_unassimilated:
            max_avail_ts = max(
                (float(it["info"]["avail_ts"]) for it in obs_pool if it["info"]["avail_ts"] is not None),
                default=0.0,
            )
            final_k_dt = (
                datetime.fromtimestamp(max_avail_ts, tz=timezone.utc) if max_avail_ts > 0.0 else None
            )
            min_rem_obs_ts = min(float(it["info"]["ts"]) for it in remaining_unassimilated)
            if last_assimilated_obs_ts is not None and min_rem_obs_ts < float(last_assimilated_obs_ts) - 60.0:
                ensemble = init_ens_snapshot.copy()
                step_rng = _make_step_rng()
                cur_state_ts = init_source_ts_epoch
                cur_state_dt = (
                    datetime.fromtimestamp(init_source_ts_epoch, tz=timezone.utc)
                    if init_source_ts_epoch is not None
                    else None
                )
                last_assimilated_obs_ts = None
                assimilated_item_ids = set()
                prev_innov_by_ch.clear()
                recent_ndvi.clear()
                for obs_g in self._group_items_for_assimilation(obs_pool):
                    _assimilate_obs_group(obs_g, knowledge_cutoff_dt=final_k_dt, count_metrics=False)
            else:
                for obs_g in self._group_items_for_assimilation(remaining_unassimilated):
                    _assimilate_obs_group(obs_g, knowledge_cutoff_dt=final_k_dt, count_metrics=False)

        n_ho = max(1, len(heldout_crps))
        withheld_ids_sorted = sorted(withheld_obs_details.keys())
        if ht_spatial_updates_count > 0 and proxy_scalar_only_updates_count == 0:
            upd_prov_mode = "ht_per_pixel_ensrf"
            proxy_scalar_only_flag = False
        elif ht_spatial_updates_count > 0 and proxy_scalar_only_updates_count > 0:
            upd_prov_mode = "mixed_ht_and_proxy_scalar_only"
            proxy_scalar_only_flag = True
        else:
            upd_prov_mode = "proxy_scalar_only"
            proxy_scalar_only_flag = True

        return {
            "pass_tag": pass_tag,
            "learning_replay_mode": self.learning_replay_mode,
            "is_causal_forecasting_replay": is_causal_mode,
            "bitemporal_knowledge_causality_enforced": is_causal_mode,
            "causal_learning_diagnostic_flag": self.causal_learning_diagnostic_flag,
            "diagnostic_record_expert_blend_enabled": self._diagnostic_record_expert_blend_enabled,
            "production_filter_equivalence_preserved": (
                abs(q_scale - 1.0) <= 1e-12
                and abs(r_scale - 1.0) <= 1e-12
                and not self._diagnostic_record_expert_blend_enabled
            ),
            "late_arriving_observations_withheld_from_causal_predictions": len(withheld_ids_sorted),
            "late_arriving_observation_ids_withheld": withheld_ids_sorted,
            "late_arriving_observations_withheld_details": [
                withheld_obs_details[k] for k in withheld_ids_sorted
            ],
            "deferred_late_observations_assimilated_later_count": len(deferred_assimilated_later_ids),
            "degraded_unprovenanced_excluded_count": degraded_unprovenanced_excluded_count,
            "degraded_unprovenanced_admitted_count": degraded_unprovenanced_admitted_count,
            "excluded_missing_forward_model_count": excluded_missing_forward_model_count,
            "excluded_forbidden_or_not_assimilated_count": excluded_forbidden_or_not_assimilated_count,
            "excluded_observations_audit": excluded_observations_audit,
            "ht_spatial_updates_count": ht_spatial_updates_count,
            "proxy_scalar_only_updates_count": proxy_scalar_only_updates_count,
            "proxy_scalar_only": proxy_scalar_only_flag,
            "update_provenance_mode": upd_prov_mode,
            "heldout_predictions": heldout_predictions,
            "metrics": {
                "crps": round(sum(heldout_crps) / n_ho, 6),
                "rmse": round(math.sqrt(sum(heldout_sq_err) / n_ho), 6),
                "coverage_1sigma": round(heldout_cov1 / n_ho, 4),
                "coverage_2sigma": round(heldout_cov2 / n_ho, 4),
            },
            "mean_kalman_gain": round(sum(heldout_gains) / max(1, len(heldout_gains)), 6),
            "mean_kalman_gain_13state_l2": round(
                sum(heldout_gain_13_l2) / max(1, len(heldout_gain_13_l2)), 6
            ),
            "heldout_post_means_13": heldout_post_means_13,
            "bma_experts_used": sorted(experts_used),
            "causal_initialization_mode": causal_init_mode,
            "initialization_source_timestamp": init_source_ts_iso,
            "frozen_checkpoint_id": init_meta.get("frozen_checkpoint_id"),
            "frozen_checkpoint_committed_at": init_meta.get("frozen_checkpoint_committed_at"),
            "frozen_checkpoint_manifest_hash": init_meta.get("frozen_checkpoint_manifest_hash"),
            "observation_supported_covariance_used": bool(
                init_meta.get("observation_supported_covariance_used", False)
            ),
            "init_provenance": copy.deepcopy(init_meta.get("init_provenance") or self._last_init_provenance),
            "weather_days_excluded_causal_availability": weather_days_excluded_causal,
            "propagation_steps_executed": propagation_steps_executed,
            "channel_updates_executed": channel_updates_executed,
            "simultaneous_event_groups_count": simultaneous_event_groups_count,
            "event_groups_count": total_event_groups_count,
            "mean_spatial_node_obs_std": round(
                sum(spatial_node_obs_stds) / max(1, len(spatial_node_obs_stds)), 6
            ),
            "management_events_applied": management_events_applied,
        }

    def _run_coupled_pass(
        self,
        *,
        train_records: Sequence[Mapping[str, Any]],
        heldout_records: Sequence[Mapping[str, Any]],
        params: Mapping[str, Any],
        pass_tag: str,
    ) -> Dict[str, Any]:
        def _init_tier2(
            first_ts: Optional[float], init_rng: random.Random
        ) -> Tuple[np.ndarray, Dict[str, Any]]:
            init_post, causal_init_mode, init_source_ts_iso, init_source_ts_epoch = (
                self._select_strictly_prior_trajectory_init(first_ts)
            )
            ens, _ = initialize_ensemble(
                node_ids=["plot_0"],
                n_ensemble=self.n_ensemble,
                priors={},
                crop_context=self.crop_context,
                rng=init_rng,
                scenes=[],
                initial_posterior=init_post,
                return_array=True,
            )
            return clamp_ensemble(np.asarray(ens, dtype=np.float64)), {
                "causal_init_mode": causal_init_mode,
                "init_source_ts_iso": init_source_ts_iso,
                "init_source_ts_epoch": init_source_ts_epoch,
                "init_provenance": copy.deepcopy(self._last_init_provenance),
            }

        def _eval_tier2(
            ens_arr: np.ndarray, ch: str, _rec: Mapping[str, Any]
        ) -> Tuple[Optional[np.ndarray], Optional[float], Optional[float], float, np.ndarray]:
            x_mat = ens_arr[0]
            parcel_mean = np.mean(x_mat, axis=0)
            y_vals = [self._forward_predict_channel(ch, x_mat[m]) for m in range(self.n_ensemble)]
            if any(v is None for v in y_vals):
                return None, None, None, 0.0, parcel_mean
            y_ens = np.array([float(v) for v in y_vals], dtype=np.float64)
            y_mean = float(np.mean(y_ens))
            a_y = y_ens - y_mean
            p_obs = max(1e-8, float(np.dot(a_y, a_y) / max(1, self.n_ensemble - 1)))
            return y_ens, y_mean, p_obs, 0.0, parcel_mean

        def _update_tier2(
            ens_arr: np.ndarray, ch: str, y_obs: float, r_eff: float, _rec: Mapping[str, Any]
        ) -> Tuple[np.ndarray, float, float, np.ndarray]:
            x_mat = ens_arr[0]
            x_bar = np.mean(x_mat, axis=0)
            allowed_mask, has_allowed = _allowed_state_update_mask(ch)
            if not has_allowed:
                self._last_step_update_meta = {
                    "mode": "excluded_forbidden_or_not_assimilated",
                    "proxy_scalar_only": True,
                    "excluded_reason": "excluded_forbidden_or_not_assimilated",
                }
                return ens_arr, 0.0, 0.0, x_bar.copy()

            y_vals = [self._forward_predict_channel(ch, x_mat[m]) for m in range(self.n_ensemble)]
            if any(v is None for v in y_vals):
                self._last_step_update_meta = {
                    "mode": "excluded_missing_forward_model",
                    "proxy_scalar_only": True,
                    "excluded_reason": "excluded_missing_forward_model",
                }
                return ens_arr, 0.0, 0.0, x_bar.copy()

            a_x = x_mat - x_bar[None, :]
            y_ens = np.array([float(v) for v in y_vals], dtype=np.float64)
            y_enkf_mean = float(np.mean(y_ens))
            a_y = y_ens - y_enkf_mean
            p_obs_cur = max(1e-8, float(np.dot(a_y, a_y) / max(1, self.n_ensemble - 1)))
            s_t = max(1e-10, p_obs_cur + r_eff)
            p_xy = (a_x.T @ a_y) / float(max(1, self.n_ensemble - 1))
            k_vec = p_xy / s_t
            k_vec = np.where(allowed_mask, k_vec, 0.0)
            k_obs_gain = p_obs_cur / s_t
            alpha_ensrf = 1.0 / (1.0 + math.sqrt(max(0.0, r_eff) / s_t))
            innov_enkf = y_obs - y_enkf_mean
            x_post_mean = x_bar + k_vec * innov_enkf
            a_x_post = a_x - alpha_ensrf * np.outer(a_y, k_vec)
            x_post = np.empty_like(ens_arr)
            x_post[0] = x_post_mean[None, :] + a_x_post
            new_ens = clamp_ensemble(x_post)
            self._last_step_update_meta = {
                "mode": "proxy_scalar_only",
                "proxy_scalar_only": True,
                "excluded_reason": None,
            }
            return new_ens, float(k_obs_gain), float(np.linalg.norm(k_vec)), np.mean(new_ens[0], axis=0).copy()

        return self._execute_bitemporal_replay_pass(
            train_records=train_records,
            heldout_records=heldout_records,
            params=params,
            pass_tag=pass_tag,
            init_ensemble_fn=_init_tier2,
            init_rng_tag="init",
            step_rng_tag="propagate",
            rng_dims=(self.n_ensemble,),
            eval_forward_fn=_eval_tier2,
            apply_update_fn=_update_tier2,
            track_management_events=False,
        )

    def __call__(
        self,
        *,
        train_records: Sequence[Mapping[str, Any]],
        heldout_records: Sequence[Mapping[str, Any]],
        baseline_params: Optional[Mapping[str, Any]] = None,
        candidate_params: Optional[Mapping[str, Any]] = None,
        baseline_parameters: Optional[Mapping[str, Any]] = None,
        candidate_parameters: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Run baseline and candidate Tier-2 parcel coupled 13-state EnKF + KNKF + BMA replay passes."""
        base_p = baseline_params if baseline_params is not None else baseline_parameters
        cand_p = candidate_params if candidate_params is not None else candidate_parameters
        if base_p is None or cand_p is None:
            raise ValueError("Both baseline_params and candidate_params are required")

        base_out = self._run_coupled_pass(
            train_records=train_records,
            heldout_records=heldout_records,
            params=base_p,
            pass_tag="baseline",
        )
        cand_out = self._run_coupled_pass(
            train_records=train_records,
            heldout_records=heldout_records,
            params=cand_p,
            pass_tag="candidate",
        )

        base_posts = base_out["heldout_post_means_13"]
        cand_posts = cand_out["heldout_post_means_13"]
        n_cmp = min(len(base_posts), len(cand_posts))
        if n_cmp > 0:
            step_sq_shifts = [
                float(np.sum(((cand_posts[i] - base_posts[i]) / self._state_spans) ** 2)) / float(N_STATES)
                for i in range(n_cmp)
            ]
            shift_l2 = math.sqrt(sum(step_sq_shifts) / float(n_cmp))
        else:
            shift_l2 = 0.0

        all_experts = sorted(
            set(base_out["bma_experts_used"]) | set(cand_out["bma_experts_used"])
        )
        knkf_applied = round(
            max(_KNKF_MIN_WEIGHT, min(_KNKF_MAX_WEIGHT, float(cand_p.get("knkf_blend_weight", 0.0)))),
            6,
        )

        return {
            "execution_mode": self.EXECUTION_MODE,
            "learning_tier": self.LEARNING_TIER,
            "learning_replay_mode": self.learning_replay_mode,
            "is_causal_forecasting_replay": cand_out["is_causal_forecasting_replay"],
            "bitemporal_knowledge_causality_enforced": cand_out["bitemporal_knowledge_causality_enforced"],
            "late_arriving_observations_withheld_from_causal_predictions": int(
                cand_out["late_arriving_observations_withheld_from_causal_predictions"]
            ),
            "heldout_predictions": list(cand_out["heldout_predictions"]),
            "baseline_eval": dict(base_out["metrics"]),
            "candidate_eval": dict(cand_out["metrics"]),
            "baseline": dict(base_out["metrics"]),
            "candidate": dict(cand_out["metrics"]),
            "kalman_replay_diagnostics": {
                "learning_tier": self.LEARNING_TIER,
                "learning_replay_mode": self.learning_replay_mode,
                "is_causal_forecasting_replay": cand_out["is_causal_forecasting_replay"],
                "bitemporal_knowledge_causality_enforced": cand_out["bitemporal_knowledge_causality_enforced"],
                "causal_learning_diagnostic_flag": cand_out["causal_learning_diagnostic_flag"],
                "production_filter_equivalence_preserved": cand_out["production_filter_equivalence_preserved"],
                "proxy_scalar_only": cand_out["proxy_scalar_only"],
                "update_provenance_mode": cand_out["update_provenance_mode"],
                "ht_spatial_updates_count": int(cand_out["ht_spatial_updates_count"]),
                "proxy_scalar_only_updates_count": int(cand_out["proxy_scalar_only_updates_count"]),
                "degraded_unprovenanced_excluded_count": int(cand_out["degraded_unprovenanced_excluded_count"]),
                "degraded_unprovenanced_admitted_count": int(cand_out["degraded_unprovenanced_admitted_count"]),
                "excluded_missing_forward_model_count": int(cand_out["excluded_missing_forward_model_count"]),
                "excluded_forbidden_or_not_assimilated_count": int(cand_out["excluded_forbidden_or_not_assimilated_count"]),
                "late_arriving_observations_withheld_from_causal_predictions": int(
                    cand_out["late_arriving_observations_withheld_from_causal_predictions"]
                ),
                "late_arriving_observation_ids_withheld": list(
                    cand_out["late_arriving_observation_ids_withheld"]
                ),
                "late_arriving_observations_withheld_details": list(
                    cand_out["late_arriving_observations_withheld_details"]
                ),
                "deferred_late_observations_assimilated_later_count": int(
                    cand_out["deferred_late_observations_assimilated_later_count"]
                ),
                "heldout_predictions_baseline": list(base_out["heldout_predictions"]),
                "heldout_predictions_candidate": list(cand_out["heldout_predictions"]),
                "is_full_spatial_ensemble_replay": False,
                "is_production_grid_replay": False,
                "screening_only": True,
                "can_qualify_production_spatial_promotion": False,
                "n_spatial_nodes": 1,
                "n_states": N_STATES,
                "n_ensemble": self.n_ensemble,
                "causal_initialization_mode": cand_out["causal_initialization_mode"],
                "initialization_source_timestamp": cand_out["initialization_source_timestamp"],
                "init_provenance": dict(cand_out.get("init_provenance") or {}),
                "weather_days_excluded_causal_availability": max(
                    int(base_out["weather_days_excluded_causal_availability"]),
                    int(cand_out["weather_days_excluded_causal_availability"]),
                ),
                "propagation_steps_executed": int(cand_out["propagation_steps_executed"]),
                "channel_updates_executed": int(cand_out["channel_updates_executed"]),
                "simultaneous_event_groups_count": int(cand_out["simultaneous_event_groups_count"]),
                "event_groups_count": int(cand_out["event_groups_count"]),
                "mean_kalman_gain_baseline": base_out["mean_kalman_gain"],
                "mean_kalman_gain_candidate": cand_out["mean_kalman_gain"],
                "mean_kalman_gain_13state_l2_baseline": base_out["mean_kalman_gain_13state_l2"],
                "mean_kalman_gain_13state_l2_candidate": cand_out["mean_kalman_gain_13state_l2"],
                "posterior_mean_shift_l2": round(shift_l2, 6),
                "train_warmup_steps": len(train_records),
                "heldout_steps_replayed": len(heldout_records),
                "bma_experts_used": all_experts,
                "knkf_blend_weight_applied": knkf_applied,
            },
        }


class ASMAESpatialCandidateModelExecutor(ASMAECandidateModelExecutor):
    """Tier-3 intermediate multi-node spatial screening executor (V4.3-D / V4.4).

    Executes the coupled 13-state physical ensemble across a multi-node spatial
    parcel sub-grid (``n_spatial_nodes >= 4``, default ``2x2 = 4`` or derived from
    ``canonical_grid`` / ``polygon_geojson``) for fast multi-node spatial screening.
    Because it uses a coarse screening sub-grid with synthetic microzone offsets,
    ``is_production_grid_replay = False``, ``screening_only = True``, and
    ``can_qualify_production_spatial_promotion = False``.
    For production spatial promotion qualification (Tier 4), use
    ``ASMAEProductionGridCandidateModelExecutor``.
    """

    EXECUTION_MODE = "TIER3_FULL_SPATIAL_ASMAE_ENKF_KNKF_BMA_REPLAY"
    LEARNING_TIER = 3
    is_production_grid_replay = False
    screening_only = True
    can_qualify_production_spatial_promotion = False

    def __init__(
        self,
        *,
        trajectory: Optional[Sequence[Mapping[str, Any]]] = None,
        daily_weather: Optional[Mapping[str, Mapping[str, Any]]] = None,
        crop_context: Optional[Mapping[str, Any]] = None,
        soil_context: Optional[Mapping[str, Any]] = None,
        management_events: Optional[Sequence[Any]] = None,
        polygon_geojson: Optional[Mapping[str, Any]] = None,
        canonical_grid: Optional[Mapping[str, Any]] = None,
        n_zone_rows: int = 2,
        n_zone_cols: int = 2,
        n_ensemble: int = 12,
        seed: str = "asmae_tier3_spatial_executor_v4_3",
        learning_replay_mode: str = LEARNING_MODE_CAUSAL_FORECASTING_REPLAY,
        causal_learning_diagnostic_flag: Optional[str] = None,
    ) -> None:
        super().__init__(
            trajectory=trajectory,
            daily_weather=daily_weather,
            crop_context=crop_context,
            soil_context=soil_context,
            management_events=management_events,
            n_ensemble=n_ensemble,
            seed=seed,
            learning_replay_mode=learning_replay_mode,
            causal_learning_diagnostic_flag=causal_learning_diagnostic_flag,
        )
        self.polygon_geojson: Optional[Dict[str, Any]] = (
            dict(polygon_geojson) if isinstance(polygon_geojson, Mapping) else None
        )
        self.canonical_grid: Optional[Dict[str, Any]] = (
            dict(canonical_grid) if isinstance(canonical_grid, Mapping) else None
        )
        rows, cols, node_ids, node_weights = self._build_spatial_nodes(
            canonical_grid=self.canonical_grid,
            polygon_geojson=self.polygon_geojson,
            n_zone_rows=n_zone_rows,
            n_zone_cols=n_zone_cols,
        )
        self.n_zone_rows: int = rows
        self.n_zone_cols: int = cols
        self.node_ids: List[str] = node_ids
        self.node_weights: np.ndarray = node_weights

    @staticmethod
    def _build_spatial_nodes(
        *,
        canonical_grid: Optional[Mapping[str, Any]],
        polygon_geojson: Optional[Mapping[str, Any]],
        n_zone_rows: int,
        n_zone_cols: int,
    ) -> Tuple[int, int, List[str], np.ndarray]:
        rows = max(2, min(4, int(n_zone_rows)))
        cols = max(2, min(4, int(n_zone_cols)))

        # Adapt sub-grid shape cleanly from canonical_grid dimensions when supplied (capped <= 3x3 for speed)
        if isinstance(canonical_grid, Mapping):
            gh = _finite_float(canonical_grid.get("height"))
            gw = _finite_float(canonical_grid.get("width"))
            if gh is not None and gw is not None and gh >= 4 and gw >= 4:
                rows = max(2, min(3, int(round(gh / 10.0)) or 2))
                cols = max(2, min(3, int(round(gw / 10.0)) or 2))
        elif isinstance(polygon_geojson, Mapping):
            geom = (
                polygon_geojson.get("geometry")
                if polygon_geojson.get("type") == "Feature"
                else polygon_geojson
            )
            coords: List[Tuple[float, float]] = []

            def _walk(node: Any) -> None:
                if isinstance(node, (list, tuple)):
                    if (
                        len(node) >= 2
                        and isinstance(node[0], (int, float))
                        and isinstance(node[1], (int, float))
                    ):
                        coords.append((float(node[0]), float(node[1])))
                    else:
                        for ch in node:
                            _walk(ch)

            if isinstance(geom, Mapping):
                _walk(geom.get("coordinates"))
            if len(coords) >= 3:
                xs = [p[0] for p in coords]
                ys = [p[1] for p in coords]
                span_x = max(1e-6, max(xs) - min(xs))
                span_y = max(1e-6, max(ys) - min(ys))
                aspect = span_x / span_y
                if aspect >= 1.6:
                    rows, cols = 2, 3
                elif aspect <= 0.625:
                    rows, cols = 3, 2

        node_ids = [f"cell_{r}_{c}" for r in range(rows) for c in range(cols)]
        n_nodes = len(node_ids)
        weights = np.full(n_nodes, 1.0 / float(n_nodes), dtype=np.float64)

        # Weight cells by valid interior mask fraction when canonical_grid provides inside_mask
        if isinstance(canonical_grid, Mapping) and canonical_grid.get("inside_mask") is not None:
            try:
                mask = np.asarray(canonical_grid["inside_mask"], dtype=bool)
                if mask.ndim == 2 and mask.shape[0] >= rows and mask.shape[1] >= cols:
                    row_splits = np.array_split(np.arange(mask.shape[0]), rows)
                    col_splits = np.array_split(np.arange(mask.shape[1]), cols)
                    raw_w: List[float] = []
                    for r_idx in range(rows):
                        for c_idx in range(cols):
                            sub = mask[np.ix_(row_splits[r_idx], col_splits[c_idx])]
                            raw_w.append(max(0.05, float(np.sum(sub))))
                    w_arr = np.asarray(raw_w, dtype=np.float64)
                    if float(np.sum(w_arr)) > 0.0:
                        weights = w_arr / float(np.sum(w_arr))
            except Exception:
                pass

        return rows, cols, node_ids, weights

    def _apply_spatial_heterogeneity(
        self,
        ensemble: np.ndarray,
        rng: random.Random,
    ) -> np.ndarray:
        """Apply deterministic zero-weighted-mean microzone heterogeneity across spatial nodes."""
        n_nodes = ensemble.shape[0]
        if n_nodes <= 1:
            return ensemble
        work = np.array(ensemble, dtype=np.float64, copy=True)
        # Smooth spatial gradient + mild microzone texture on biophysical/hydrological states
        hetero_indices = (IDX_VIGOR, IDX_LAI, IDX_CANOPY_WATER, IDX_ROOT_ZONE_WATER, IDX_BARE_SOIL)
        for s_idx in hetero_indices:
            span = float(self._state_spans[s_idx])
            raw_offsets = np.array(
                [rng.gauss(0.0, 0.025 * span) for _ in range(n_nodes)],
                dtype=np.float64,
            )
            # Keep parcel-weighted mean identical to initialized prior
            w_mean = float(np.dot(self.node_weights, raw_offsets))
            offsets = raw_offsets - w_mean
            work[:, :, s_idx] += offsets[:, None]
        return clamp_ensemble(work)

    def _run_spatial_coupled_pass(
        self,
        *,
        train_records: Sequence[Mapping[str, Any]],
        heldout_records: Sequence[Mapping[str, Any]],
        params: Mapping[str, Any],
        pass_tag: str,
    ) -> Dict[str, Any]:
        n_nodes = len(self.node_ids)

        def _init_tier3(
            first_ts: Optional[float], init_rng: random.Random
        ) -> Tuple[np.ndarray, Dict[str, Any]]:
            hetero_rng = self._make_deterministic_rng(self.seed, "spatial_hetero", n_nodes, self.n_ensemble)
            init_post, causal_init_mode, init_source_ts_iso, init_source_ts_epoch = (
                self._select_strictly_prior_trajectory_init(first_ts)
            )
            ens, _ = initialize_ensemble(
                node_ids=self.node_ids,
                n_ensemble=self.n_ensemble,
                priors={},
                crop_context=self.crop_context,
                rng=init_rng,
                scenes=[],
                initial_posterior=init_post,
                return_array=True,
            )
            ens = self._apply_spatial_heterogeneity(
                clamp_ensemble(np.asarray(ens, dtype=np.float64)),
                hetero_rng,
            )
            return ens, {
                "causal_init_mode": causal_init_mode,
                "init_source_ts_iso": init_source_ts_iso,
                "init_source_ts_epoch": init_source_ts_epoch,
                "init_provenance": copy.deepcopy(self._last_init_provenance),
            }

        def _evaluate_spatial_forward(
            ens_arr: np.ndarray, ch: str
        ) -> Tuple[Optional[np.ndarray], Optional[float], Optional[float], float]:
            """Evaluate per-node forward operator h_ch(X[n, m]) -> parcel ensemble, mean, prior_var, spatial_std."""
            y_node_ens = np.empty((n_nodes, self.n_ensemble), dtype=np.float64)
            for n_idx in range(n_nodes):
                for m_idx in range(self.n_ensemble):
                    pred_v = self._forward_predict_channel(ch, ens_arr[n_idx, m_idx])
                    if pred_v is None:
                        return None, None, None, 0.0
                    y_node_ens[n_idx, m_idx] = pred_v
            y_ens = np.tensordot(self.node_weights, y_node_ens, axes=([0], [0]))  # shape (M,)
            y_mean = float(np.mean(y_ens))
            a_y = y_ens - y_mean
            p_ens_var = max(1e-8, float(np.dot(a_y, a_y) / max(1, self.n_ensemble - 1)))
            node_means = np.mean(y_node_ens, axis=1)
            spatial_var = float(np.sum(self.node_weights * (node_means - y_mean) ** 2))
            p_total_obs = max(1e-8, p_ens_var + 0.25 * spatial_var)
            return y_ens, y_mean, p_total_obs, math.sqrt(max(0.0, spatial_var))

        def _eval_tier3(
            ens_arr: np.ndarray, ch: str, _rec: Mapping[str, Any]
        ) -> Tuple[Optional[np.ndarray], Optional[float], Optional[float], float, np.ndarray]:
            y_ens, y_mean, p_total_obs, sp_std = _evaluate_spatial_forward(ens_arr, ch)
            node_means = np.mean(ens_arr, axis=1)
            parcel_mean = np.tensordot(self.node_weights, node_means, axes=([0], [0]))
            return y_ens, y_mean, p_total_obs, sp_std, parcel_mean

        def _update_tier3(
            ens_arr: np.ndarray, ch: str, y_obs: float, r_eff: float, _rec: Mapping[str, Any]
        ) -> Tuple[np.ndarray, float, float, np.ndarray]:
            node_means_prior = np.mean(ens_arr, axis=1)
            parcel_prior = np.tensordot(self.node_weights, node_means_prior, axes=([0], [0]))
            allowed_mask, has_allowed = _allowed_state_update_mask(ch)
            if not has_allowed:
                self._last_step_update_meta = {
                    "mode": "excluded_forbidden_or_not_assimilated",
                    "proxy_scalar_only": True,
                    "excluded_reason": "excluded_forbidden_or_not_assimilated",
                }
                return ens_arr, 0.0, 0.0, parcel_prior.copy()

            y_ens, y_enkf_mean, p_obs_cur, _ = _evaluate_spatial_forward(ens_arr, ch)
            if y_ens is None or y_enkf_mean is None or p_obs_cur is None:
                self._last_step_update_meta = {
                    "mode": "excluded_missing_forward_model",
                    "proxy_scalar_only": True,
                    "excluded_reason": "excluded_missing_forward_model",
                }
                return ens_arr, 0.0, 0.0, parcel_prior.copy()

            a_y = y_ens - y_enkf_mean
            s_t = max(1e-10, p_obs_cur + r_eff)
            k_obs_gain = p_obs_cur / s_t
            alpha_ensrf = 1.0 / (1.0 + math.sqrt(max(0.0, r_eff) / s_t))
            innov_enkf = y_obs - y_enkf_mean

            x_post = np.empty_like(ens_arr)
            node_k_l2s: List[float] = []
            for n_idx in range(n_nodes):
                x_mat_n = ens_arr[n_idx]
                x_bar_n = np.mean(x_mat_n, axis=0)
                a_x_n = x_mat_n - x_bar_n[None, :]
                p_xy_n = (a_x_n.T @ a_y) / float(max(1, self.n_ensemble - 1))
                k_vec_n = p_xy_n / s_t
                k_vec_n = np.where(allowed_mask, k_vec_n, 0.0)
                x_post_mean_n = x_bar_n + k_vec_n * innov_enkf
                a_x_post_n = a_x_n - alpha_ensrf * np.outer(a_y, k_vec_n)
                x_post[n_idx] = x_post_mean_n[None, :] + a_x_post_n
                node_k_l2s.append(float(np.linalg.norm(k_vec_n)))

            new_ens = clamp_ensemble(x_post)
            post_node_means = np.mean(new_ens, axis=1)
            parcel_post_13 = np.tensordot(self.node_weights, post_node_means, axes=([0], [0]))
            mean_k_l2 = float(sum(node_k_l2s) / max(1, len(node_k_l2s)))
            self._last_step_update_meta = {
                "mode": "proxy_scalar_only",
                "proxy_scalar_only": True,
                "excluded_reason": None,
            }
            return new_ens, float(k_obs_gain), mean_k_l2, parcel_post_13.copy()

        return self._execute_bitemporal_replay_pass(
            train_records=train_records,
            heldout_records=heldout_records,
            params=params,
            pass_tag=pass_tag,
            init_ensemble_fn=_init_tier3,
            init_rng_tag="spatial_init",
            step_rng_tag="spatial_propagate",
            rng_dims=(n_nodes, self.n_ensemble),
            eval_forward_fn=_eval_tier3,
            apply_update_fn=_update_tier3,
            bma_node_ids=self.node_ids,
            bma_node_weights=self.node_weights,
            track_management_events=True,
        )

    def __call__(
        self,
        *,
        train_records: Sequence[Mapping[str, Any]],
        heldout_records: Sequence[Mapping[str, Any]],
        baseline_params: Optional[Mapping[str, Any]] = None,
        candidate_params: Optional[Mapping[str, Any]] = None,
        baseline_parameters: Optional[Mapping[str, Any]] = None,
        candidate_parameters: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Run baseline and candidate Tier-3 multi-node spatial 13-state EnKF + KNKF + BMA replay passes."""
        base_p = baseline_params if baseline_params is not None else baseline_parameters
        cand_p = candidate_params if candidate_params is not None else candidate_parameters
        if base_p is None or cand_p is None:
            raise ValueError("Both baseline_params and candidate_params are required")

        base_out = self._run_spatial_coupled_pass(
            train_records=train_records,
            heldout_records=heldout_records,
            params=base_p,
            pass_tag="baseline",
        )
        cand_out = self._run_spatial_coupled_pass(
            train_records=train_records,
            heldout_records=heldout_records,
            params=cand_p,
            pass_tag="candidate",
        )

        base_posts = base_out["heldout_post_means_13"]
        cand_posts = cand_out["heldout_post_means_13"]
        n_cmp = min(len(base_posts), len(cand_posts))
        if n_cmp > 0:
            step_sq_shifts = [
                float(np.sum(((cand_posts[i] - base_posts[i]) / self._state_spans) ** 2)) / float(N_STATES)
                for i in range(n_cmp)
            ]
            shift_l2 = math.sqrt(sum(step_sq_shifts) / float(n_cmp))
        else:
            shift_l2 = 0.0

        all_experts = sorted(
            set(base_out["bma_experts_used"]) | set(cand_out["bma_experts_used"])
        )
        knkf_applied = round(
            max(_KNKF_MIN_WEIGHT, min(_KNKF_MAX_WEIGHT, float(cand_p.get("knkf_blend_weight", 0.0)))),
            6,
        )

        return {
            "execution_mode": self.EXECUTION_MODE,
            "learning_tier": self.LEARNING_TIER,
            "learning_replay_mode": self.learning_replay_mode,
            "is_causal_forecasting_replay": cand_out["is_causal_forecasting_replay"],
            "bitemporal_knowledge_causality_enforced": cand_out["bitemporal_knowledge_causality_enforced"],
            "late_arriving_observations_withheld_from_causal_predictions": int(
                cand_out["late_arriving_observations_withheld_from_causal_predictions"]
            ),
            "heldout_predictions": list(cand_out["heldout_predictions"]),
            "baseline_eval": dict(base_out["metrics"]),
            "candidate_eval": dict(cand_out["metrics"]),
            "baseline": dict(base_out["metrics"]),
            "candidate": dict(cand_out["metrics"]),
            "kalman_replay_diagnostics": {
                "learning_tier": self.LEARNING_TIER,
                "learning_replay_mode": self.learning_replay_mode,
                "is_causal_forecasting_replay": cand_out["is_causal_forecasting_replay"],
                "bitemporal_knowledge_causality_enforced": cand_out["bitemporal_knowledge_causality_enforced"],
                "causal_learning_diagnostic_flag": cand_out["causal_learning_diagnostic_flag"],
                "production_filter_equivalence_preserved": cand_out["production_filter_equivalence_preserved"],
                "proxy_scalar_only": cand_out["proxy_scalar_only"],
                "update_provenance_mode": cand_out["update_provenance_mode"],
                "ht_spatial_updates_count": int(cand_out["ht_spatial_updates_count"]),
                "proxy_scalar_only_updates_count": int(cand_out["proxy_scalar_only_updates_count"]),
                "degraded_unprovenanced_excluded_count": int(cand_out["degraded_unprovenanced_excluded_count"]),
                "degraded_unprovenanced_admitted_count": int(cand_out["degraded_unprovenanced_admitted_count"]),
                "excluded_missing_forward_model_count": int(cand_out["excluded_missing_forward_model_count"]),
                "excluded_forbidden_or_not_assimilated_count": int(cand_out["excluded_forbidden_or_not_assimilated_count"]),
                "late_arriving_observations_withheld_from_causal_predictions": int(
                    cand_out["late_arriving_observations_withheld_from_causal_predictions"]
                ),
                "late_arriving_observation_ids_withheld": list(
                    cand_out["late_arriving_observation_ids_withheld"]
                ),
                "late_arriving_observations_withheld_details": list(
                    cand_out["late_arriving_observations_withheld_details"]
                ),
                "deferred_late_observations_assimilated_later_count": int(
                    cand_out["deferred_late_observations_assimilated_later_count"]
                ),
                "heldout_predictions_baseline": list(base_out["heldout_predictions"]),
                "heldout_predictions_candidate": list(cand_out["heldout_predictions"]),
                "is_full_spatial_ensemble_replay": True,
                "is_production_grid_replay": False,
                "screening_only": True,
                "can_qualify_production_spatial_promotion": False,
                "n_spatial_nodes": len(self.node_ids),
                "spatial_node_ids": list(self.node_ids),
                "spatial_grid_shape": [self.n_zone_rows, self.n_zone_cols],
                "mean_spatial_node_obs_std": cand_out["mean_spatial_node_obs_std"],
                "management_events_applied": int(cand_out["management_events_applied"]),
                "n_states": N_STATES,
                "n_ensemble": self.n_ensemble,
                "causal_initialization_mode": cand_out["causal_initialization_mode"],
                "initialization_source_timestamp": cand_out["initialization_source_timestamp"],
                "init_provenance": dict(cand_out.get("init_provenance") or {}),
                "weather_days_excluded_causal_availability": max(
                    int(base_out["weather_days_excluded_causal_availability"]),
                    int(cand_out["weather_days_excluded_causal_availability"]),
                ),
                "propagation_steps_executed": int(cand_out["propagation_steps_executed"]),
                "channel_updates_executed": int(cand_out["channel_updates_executed"]),
                "simultaneous_event_groups_count": int(cand_out["simultaneous_event_groups_count"]),
                "event_groups_count": int(cand_out["event_groups_count"]),
                "mean_kalman_gain_baseline": base_out["mean_kalman_gain"],
                "mean_kalman_gain_candidate": cand_out["mean_kalman_gain"],
                "mean_kalman_gain_13state_l2_baseline": base_out["mean_kalman_gain_13state_l2"],
                "mean_kalman_gain_13state_l2_candidate": cand_out["mean_kalman_gain_13state_l2"],
                "posterior_mean_shift_l2": round(shift_l2, 6),
                "train_warmup_steps": len(train_records),
                "heldout_steps_replayed": len(heldout_records),
                "bma_experts_used": all_experts,
                "knkf_blend_weight_applied": knkf_applied,
            },
        }


_SPATIALLY_SUPPORTED_STATE_NAMES: Tuple[str, ...] = (
    "vigor",
    "lai",
    "chlorophyll",
    "canopy_water",
    "root_zone_water",
    "surface_wetness_event",
    "structure",
    "bare_soil_fraction",
    "phenology_progress",
    "stress_memory",
)
_STATE_INDEX_BY_NAME: Dict[str, int] = {name: idx for idx, name in enumerate(STATE_NAMES)}


def _build_canonical_grid_from_polygon(polygon_geojson: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    from .historical_state_reconstructor import build_canonical_parcel_grid

    return build_canonical_parcel_grid(dict(polygon_geojson))


def _vectorized_forward_predict_channel(channel: str, state_arr: np.ndarray) -> Optional[np.ndarray]:
    """Vectorized physical observation operator h_ch(X) delegated to ``filter._predict_observation_array`` (V45-E-03)."""
    ch = str(channel or "").strip().lower()
    if not ch:
        return None
    arr = np.asarray(state_arr, dtype=np.float64)
    squeeze_1d = False
    if arr.ndim == 1:
        if arr.shape[0] < N_STATES:
            return None
        arr = arr[None, :]
        squeeze_1d = True
    mapping = INDEX_STATE_REGISTRY.get(ch)
    sensor = (
        mapping.sensor
        if mapping is not None
        else ("S1" if ch.startswith("sar_") or ch == "delta_sar" else "S2")
    )
    pred = _predict_observation_array(ch, arr, sensor)
    if pred is None:
        return None
    out = np.asarray(pred, dtype=np.float64)
    if not np.all(np.isfinite(out)):
        return None
    return out[0] if squeeze_1d else out


class ASMAEProductionGridCandidateModelExecutor(ASMAESpatialCandidateModelExecutor):
    """Tier-4 adaptive production parcel-grid ASMAE 13-state EnKF + KNKF + BMA replay executor (V4.4-E).

    Operates directly over all observation-supported interior cells of the parcel's
    real canonical grid (``inside_mask``), initializes strictly from affirmatively
    provenanced prior frozen historical spatial checkpoints (or explicitly
    uninformative uniform physical prior with zero ``rng.gauss`` synthetic spatial
    heterogeneity), applies per-channel native-resolution support masks in ``H(x)``,
    causal weather forcing, and zero-``dt`` simultaneous multi-channel assimilation
    across vectorized ``(n_cells, n_ensemble, 13)`` arrays.
    """

    EXECUTION_MODE = "TIER4_PRODUCTION_PARCEL_GRID_ASMAE_ENKF_KNKF_BMA_REPLAY"
    LEARNING_TIER = 4
    is_production_grid_replay = True
    screening_only = False
    can_qualify_production_spatial_promotion = True
    synthetic_heterogeneity_used = False

    def __init__(
        self,
        *,
        canonical_grid: Optional[Mapping[str, Any]] = None,
        frozen_checkpoints: Optional[Sequence[Any]] = None,
        polygon_geojson: Optional[Mapping[str, Any]] = None,
        trajectory: Optional[Sequence[Mapping[str, Any]]] = None,
        daily_weather: Optional[Mapping[str, Mapping[str, Any]]] = None,
        crop_context: Optional[Mapping[str, Any]] = None,
        soil_context: Optional[Mapping[str, Any]] = None,
        management_events: Optional[Sequence[Any]] = None,
        native_support_masks: Optional[Mapping[str, Any]] = None,
        spatial_operators: Optional[Mapping[str, Any]] = None,
        n_ensemble: int = 12,
        max_active_cells: int = 4096,
        seed: str = "asmae_tier4_production_grid_executor_v4_4",
        learning_replay_mode: str = LEARNING_MODE_CAUSAL_FORECASTING_REPLAY,
        causal_learning_diagnostic_flag: Optional[str] = None,
    ) -> None:
        self.polygon_geojson: Optional[Dict[str, Any]] = (
            dict(polygon_geojson) if isinstance(polygon_geojson, Mapping) else None
        )
        eff_grid: Optional[Dict[str, Any]] = (
            dict(canonical_grid) if isinstance(canonical_grid, Mapping) else None
        )
        if eff_grid is None and self.polygon_geojson is not None:
            eff_grid = _build_canonical_grid_from_polygon(self.polygon_geojson)
        elif eff_grid is not None and eff_grid.get("inside_mask") is None and self.polygon_geojson is not None:
            built_grid = _build_canonical_grid_from_polygon(self.polygon_geojson)
            if built_grid is not None:
                merged_grid = dict(built_grid)
                merged_grid.update({k: v for k, v in eff_grid.items() if v is not None})
                eff_grid = merged_grid

        if eff_grid is None:
            raise ValueError(
                "ASMAEProductionGridCandidateModelExecutor requires canonical_grid or polygon_geojson"
            )

        height = int(eff_grid.get("height") or 0)
        width = int(eff_grid.get("width") or 0)
        raw_mask = eff_grid.get("inside_mask")
        if raw_mask is not None:
            inside_mask = np.asarray(raw_mask, dtype=bool)
            if inside_mask.ndim != 2:
                raise ValueError("canonical_grid.inside_mask must be a 2D boolean array")
            height, width = int(inside_mask.shape[0]), int(inside_mask.shape[1])
        elif height > 0 and width > 0:
            inside_mask = np.ones((height, width), dtype=bool)
        else:
            raise ValueError("canonical_grid must provide valid height, width, and inside_mask")

        active_rc = np.argwhere(inside_mask)
        total_interior = int(active_rc.shape[0])
        if total_interior <= 0:
            raise ValueError("canonical_grid inside_mask contains zero active interior cells")

        # Preserve full active interior geometry directly when <= max_active_cells;
        # deterministically sub-block conserve area only for very large grids.
        cap = max(64, int(max_active_cells))
        if total_interior <= cap:
            self.active_rc: np.ndarray = active_rc.astype(np.int64)
            self._cell_map_2d: np.ndarray = np.full((height, width), -1, dtype=np.int64)
            self._cell_map_2d[self.active_rc[:, 0], self.active_rc[:, 1]] = np.arange(
                total_interior, dtype=np.int64
            )
            self._subblock_stride: int = 1
            self.modeled_spatial_cells: int = total_interior
            cell_counts = np.ones(total_interior, dtype=np.float64)
            node_ids = [f"cell_{int(r)}_{int(c)}" for r, c in self.active_rc]
        else:
            stride = max(2, int(math.ceil(math.sqrt(float(total_interior) / float(cap)))))
            self._subblock_stride = stride
            block_keys = np.stack([active_rc[:, 0] // stride, active_rc[:, 1] // stride], axis=1)
            uniq_blocks, inverse_idx, counts = np.unique(
                block_keys, axis=0, return_inverse=True, return_counts=True
            )
            n_blocks = int(uniq_blocks.shape[0])
            self.modeled_spatial_cells = n_blocks
            self.active_rc = np.stack(
                [
                    np.minimum(height - 1, uniq_blocks[:, 0] * stride + stride // 2),
                    np.minimum(width - 1, uniq_blocks[:, 1] * stride + stride // 2),
                ],
                axis=1,
            ).astype(np.int64)
            self._cell_map_2d = np.full((height, width), -1, dtype=np.int64)
            self._cell_map_2d[active_rc[:, 0], active_rc[:, 1]] = inverse_idx
            cell_counts = counts.astype(np.float64)
            node_ids = [f"block_{int(br)}_{int(bc)}" for br, bc in uniq_blocks]

        # Initialize Tier-2 base (skipping Tier-3 coarse sub-grid overrides cleanly)
        ASMAECandidateModelExecutor.__init__(
            self,
            trajectory=trajectory,
            daily_weather=daily_weather,
            crop_context=crop_context,
            soil_context=soil_context,
            management_events=management_events,
            n_ensemble=n_ensemble,
            seed=seed,
            learning_replay_mode=learning_replay_mode,
            causal_learning_diagnostic_flag=causal_learning_diagnostic_flag,
        )
        self.spatial_operators: Dict[str, Any] = (
            dict(spatial_operators) if isinstance(spatial_operators, Mapping) else {}
        )
        self.canonical_grid: Dict[str, Any] = eff_grid
        self.grid_height: int = height
        self.grid_width: int = width
        self.inside_mask: np.ndarray = inside_mask
        self.total_grid_cells: int = height * width
        self.active_interior_cells: int = total_interior
        self.n_zone_rows: int = height
        self.n_zone_cols: int = width
        self.node_ids: List[str] = node_ids
        self.cell_weights: np.ndarray = cell_counts / float(np.sum(cell_counts))
        self.node_weights: np.ndarray = self.cell_weights

        res_m = _finite_float(eff_grid.get("resolution_m")) or 10.0
        cw_m = _finite_float(eff_grid.get("cell_width_m"))
        ch_m = _finite_float(eff_grid.get("cell_height_m"))
        explicit_area = _finite_float(eff_grid.get("cell_area_m2"))
        if explicit_area is not None and explicit_area > 0.0:
            self.cell_area_m2: float = round(explicit_area, 4)
        elif cw_m is not None and ch_m is not None and cw_m > 0.0 and ch_m > 0.0:
            self.cell_area_m2 = round(cw_m * ch_m, 4)
        else:
            self.cell_area_m2 = round(res_m * res_m, 4)

        crs_str = str(eff_grid.get("crs") or "EPSG:4326")
        tf_raw = eff_grid.get("transform") or eff_grid.get("affine_transform")
        explicit_gid = eff_grid.get("grid_id") or eff_grid.get("grid_identity_hash")
        if explicit_gid:
            self.grid_id: str = str(explicit_gid)
        else:
            mask_u8 = np.ascontiguousarray(inside_mask, dtype=np.uint8)
            grid_digest = hashlib.sha256(
                json.dumps(
                    {
                        "crs": crs_str,
                        "height": height,
                        "width": width,
                        "transform": list(tf_raw) if tf_raw is not None else None,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
                + mask_u8.tobytes()
            ).hexdigest()[:24]
            self.grid_id = f"grid_{grid_digest}"

        self.frozen_checkpoints: List[Any] = list(frozen_checkpoints or ())

        merged_support: Dict[str, Any] = {}
        grid_support = eff_grid.get("native_support_masks")
        if isinstance(grid_support, Mapping):
            for k, v in grid_support.items():
                merged_support[str(k).strip().lower()] = v
        if isinstance(native_support_masks, Mapping):
            for k, v in native_support_masks.items():
                merged_support[str(k).strip().lower()] = v
        self.native_support_masks: Dict[str, Any] = merged_support
        self._support_weights_cache: Dict[str, np.ndarray] = {}
        self._observed_support_channels: set[str] = set()
        for ch_k, mask_spec in self.native_support_masks.items():
            self._support_weights_cache[ch_k] = self._compile_support_weights(mask_spec)
            self._observed_support_channels.add(ch_k)

    def _apply_spatial_heterogeneity(
        self,
        ensemble: np.ndarray,
        rng: random.Random,
    ) -> np.ndarray:
        """Tier-4 strictly forbids synthetic rng.gauss spatial heterogeneity."""
        return ensemble

    @staticmethod
    def _checkpoint_field(cp: Any, key: str, default: Any = None) -> Any:
        if isinstance(cp, Mapping):
            return cp.get(key, default)
        return getattr(cp, key, default)

    def _compile_support_weights(self, mask_spec: Any) -> np.ndarray:
        """Compile a 2D/1D/block native support mask into normalized weights over modeled cells."""
        n_cells = self.modeled_spatial_cells
        if mask_spec is None:
            return self.cell_weights

        raw_arr: Optional[np.ndarray] = None
        block_size = 0
        if isinstance(mask_spec, Mapping):
            if mask_spec.get("mask") is not None:
                raw_arr = np.asarray(mask_spec["mask"], dtype=np.float64)
            elif mask_spec.get("weights") is not None:
                raw_arr = np.asarray(mask_spec["weights"], dtype=np.float64)
            if mask_spec.get("block_size_cells") is not None:
                block_size = max(1, int(mask_spec["block_size_cells"]))
            elif mask_spec.get("resolution_m") is not None:
                res_m = float(mask_spec["resolution_m"])
                base_res = _finite_float(self.canonical_grid.get("resolution_m")) or 10.0
                if res_m > base_res:
                    block_size = max(1, int(round(res_m / base_res)))
        else:
            raw_arr = np.asarray(mask_spec, dtype=np.float64)

        cell_w = np.zeros(n_cells, dtype=np.float64)
        if raw_arr is not None:
            if raw_arr.ndim == 2 and raw_arr.shape == (self.grid_height, self.grid_width):
                valid_vals = np.where(np.isfinite(raw_arr) & (raw_arr > 0.0), raw_arr, 0.0)
                idx_map = self._cell_map_2d
                valid_px = idx_map >= 0
                np.add.at(cell_w, idx_map[valid_px], valid_vals[valid_px])
            elif raw_arr.ndim == 1 and raw_arr.shape[0] == n_cells:
                cell_w = np.where(np.isfinite(raw_arr) & (raw_arr > 0.0), raw_arr, 0.0)
            elif raw_arr.ndim == 1 and raw_arr.shape[0] == self.active_interior_cells:
                active_rc = np.argwhere(self.inside_mask)
                idx_vals = self._cell_map_2d[active_rc[:, 0], active_rc[:, 1]]
                valid_vals = np.where(np.isfinite(raw_arr) & (raw_arr > 0.0), raw_arr, 0.0)
                np.add.at(cell_w, idx_vals, valid_vals)
        elif block_size > 1:
            # Coarse native block support: weight each coarse block equally across
            # the active interior cells inside that block.
            b_rows = self.active_rc[:, 0] // block_size
            b_cols = self.active_rc[:, 1] // block_size
            b_keys = np.stack([b_rows, b_cols], axis=1)
            _, inv, counts = np.unique(b_keys, axis=0, return_inverse=True, return_counts=True)
            cell_w = 1.0 / np.maximum(1.0, counts[inv].astype(np.float64))

        tot = float(np.sum(cell_w))
        if tot > 0.0:
            return cell_w / tot
        return self.cell_weights

    def _support_weights_for_channel(
        self,
        ch: str,
        rec: Optional[Mapping[str, Any]] = None,
    ) -> np.ndarray:
        if isinstance(rec, Mapping):
            rec_mask = rec.get("native_support_mask") or rec.get("support_mask")
            if rec_mask is not None:
                self._observed_support_channels.add(ch)
                return self._compile_support_weights(rec_mask)
        cached = self._support_weights_cache.get(ch)
        if cached is not None:
            return cached
        return self.cell_weights

    def _map_spatial_field_to_cells(
        self,
        field_arr: Any,
        *,
        expected_k: Optional[int] = None,
    ) -> Optional[np.ndarray]:
        """Map a spatial array shaped (K, H, W), (H, W, K), (H, W), or (K, n_cells) to (n_cells, K)."""
        if field_arr is None:
            return None
        arr = np.asarray(field_arr, dtype=np.float64)
        H, W = self.grid_height, self.grid_width
        n_cells = self.modeled_spatial_cells
        if arr.ndim == 2 and arr.shape == (H, W):
            arr = arr[None, :, :]
        if arr.ndim == 3 and arr.shape[1:] == (H, W):
            k_dim = arr.shape[0]
            if self._subblock_stride == 1:
                out = arr[:, self.active_rc[:, 0], self.active_rc[:, 1]].T  # (n_cells, k_dim)
            else:
                out = np.zeros((n_cells, k_dim), dtype=np.float64)
                counts = np.zeros(n_cells, dtype=np.float64)
                valid_px = self._cell_map_2d >= 0
                px_idx = self._cell_map_2d[valid_px]
                px_vals = arr[:, valid_px].T  # (n_interior, k_dim)
                np.add.at(out, px_idx, np.where(np.isfinite(px_vals), px_vals, 0.0))
                np.add.at(counts, px_idx, 1.0)
                out /= np.maximum(1.0, counts[:, None])
            return out if (expected_k is None or k_dim == expected_k) else out
        if arr.ndim == 3 and arr.shape[:2] == (H, W):
            return self._map_spatial_field_to_cells(np.moveaxis(arr, -1, 0), expected_k=expected_k)
        if arr.ndim == 2 and arr.shape == (n_cells, expected_k or N_STATES):
            return arr
        if arr.ndim == 2 and arr.shape[1] == n_cells:
            return arr.T
        return None

    def _select_strictly_prior_spatial_checkpoint(
        self,
        first_ts: Optional[float],
    ) -> Tuple[Optional[Dict[str, Any]], int]:
        """Select latest strictly prior frozen checkpoint with affirmative commit provenance."""
        if not self.frozen_checkpoints or first_ts is None or first_ts <= 0.0:
            return None, 0

        candidates: List[Tuple[float, float, str, str, Any]] = []
        rejected = 0
        for cp in self.frozen_checkpoints:
            raw_valid = (
                self._checkpoint_field(cp, "cutoff_valid_time")
                or self._checkpoint_field(cp, "last_obs_time")
                or self._checkpoint_field(cp, "acquisition_time")
                or self._checkpoint_field(cp, "timestamp")
                or self._checkpoint_field(cp, "valid_time")
            )
            st_dt = _parse_utc(raw_valid)
            st_ts = st_dt.timestamp() if st_dt is not None else 0.0
            if not (st_ts > 0.0 and st_ts < first_ts):
                continue

            comm_raw = self._checkpoint_field(cp, "committed_at")
            if comm_raw is None:
                comm_raw = self._checkpoint_field(cp, "knowledge_committed_at")
            if comm_raw is None:
                seg = self._checkpoint_field(cp, "trajectory_segment")
                if isinstance(seg, Sequence) and not isinstance(seg, (str, bytes)) and seg:
                    last_seg = seg[-1]
                    if isinstance(last_seg, Mapping):
                        comm_raw = (
                            last_seg.get("committed_at")
                            if last_seg.get("committed_at") is not None
                            else last_seg.get("knowledge_committed_at")
                        )
            comm_dt = _parse_utc(comm_raw)
            if comm_dt is None or comm_dt.timestamp() > first_ts:
                rejected += 1
                continue

            candidates.append(
                (
                    st_ts,
                    comm_dt.timestamp(),
                    st_dt.isoformat() if st_dt is not None else "",
                    comm_dt.isoformat(),
                    cp,
                )
            )

        if not candidates:
            return None, rejected

        candidates.sort(key=lambda item: (item[0], item[1]))
        st_ts, _, st_iso, comm_iso, chosen = candidates[-1]
        return (
            {
                "checkpoint": chosen,
                "st_ts": st_ts,
                "st_iso": st_iso,
                "committed_at": comm_iso,
                "checkpoint_id": self._checkpoint_field(chosen, "checkpoint_id")
                or self._checkpoint_field(chosen, "event_id"),
                "input_manifest_hash": self._checkpoint_field(chosen, "input_manifest_hash"),
                "model_config_id": self._checkpoint_field(chosen, "model_config_id")
                or self._checkpoint_field(chosen, "model_version"),
            },
            rejected,
        )

    def _initialize_production_grid_ensemble(
        self,
        *,
        first_ts: Optional[float],
        init_rng: random.Random,
    ) -> Tuple[np.ndarray, Dict[str, Any]]:
        """Initialize (n_cells, n_ensemble, 13) strictly from provenanced frozen checkpoint or uniform prior."""
        n_cells = self.modeled_spatial_cells
        n_ens = self.n_ensemble
        unprov_mode = "uninformative_physical_prior_no_provenanced_checkpoint"

        chosen_meta, rejected_frozen = self._select_strictly_prior_spatial_checkpoint(first_ts)
        if chosen_meta is not None:
            cp = chosen_meta["checkpoint"]
            state_means_map = self._checkpoint_field(cp, "state_means") or {}
            state_stds_map = self._checkpoint_field(cp, "state_stds") or {}

            base_ens, _ = initialize_ensemble(
                node_ids=["plot_0"],
                n_ensemble=n_ens,
                priors={},
                crop_context=self.crop_context,
                rng=init_rng,
                scenes=[],
                initial_posterior=None,
                return_array=True,
            )
            base_ens = clamp_ensemble(np.asarray(base_ens, dtype=np.float64))
            default_mean = np.mean(base_ens[0], axis=0)

            mu_parcel = default_mean.copy()
            sig_parcel = np.array(
                [max(1e-4, 0.04 * float(self._state_spans[i])) for i in range(N_STATES)],
                dtype=np.float64,
            )
            for s_idx, s_name in enumerate(STATE_NAMES):
                lo, hi = STATE_BOUNDS[s_name]
                if isinstance(state_means_map, Mapping):
                    mv = _finite_float(state_means_map.get(s_name))
                    if mv is not None:
                        mu_parcel[s_idx] = max(lo, min(hi, mv))
                if isinstance(state_stds_map, Mapping):
                    sv = _finite_float(state_stds_map.get(s_name))
                    if sv is not None and sv > 0.0:
                        sig_parcel[s_idx] = max(sig_parcel[s_idx], sv)

            cell_means = np.broadcast_to(mu_parcel[None, :], (n_cells, N_STATES)).copy()
            cell_stds = np.broadcast_to(sig_parcel[None, :], (n_cells, N_STATES)).copy()

            # Load per-cell latent means or anomalies from checkpoint
            per_cell_means = (
                self._checkpoint_field(cp, "per_cell_means")
                or self._checkpoint_field(cp, "cell_means")
            )
            mapped_means = self._map_spatial_field_to_cells(per_cell_means, expected_k=N_STATES)
            if mapped_means is not None and mapped_means.shape == (n_cells, N_STATES):
                valid_m = np.isfinite(mapped_means)
                cell_means[valid_m] = mapped_means[valid_m]
            else:
                spatial_delta_raw = self._checkpoint_field(cp, "spatial_delta")
                mapped_delta = self._map_spatial_field_to_cells(spatial_delta_raw)
                if mapped_delta is not None:
                    k_d = mapped_delta.shape[1]
                    if k_d == N_STATES:
                        cell_means += np.where(np.isfinite(mapped_delta), mapped_delta, 0.0)
                    elif k_d == len(_SPATIALLY_SUPPORTED_STATE_NAMES):
                        for d_i, s_name in enumerate(_SPATIALLY_SUPPORTED_STATE_NAMES):
                            s_idx = _STATE_INDEX_BY_NAME[s_name]
                            d_col = mapped_delta[:, d_i]
                            cell_means[:, s_idx] += np.where(np.isfinite(d_col), d_col, 0.0)
                else:
                    per_node_means = self._checkpoint_field(cp, "per_node_means")
                    if isinstance(per_node_means, Mapping) and per_node_means:
                        for c_i, nid in enumerate(self.node_ids):
                            vec = per_node_means.get(nid)
                            if isinstance(vec, Sequence) and len(vec) == N_STATES:
                                for s_i, val in enumerate(vec):
                                    fv = _finite_float(val)
                                    if fv is not None:
                                        cell_means[c_i, s_i] = fv

            spatial_var_raw = self._checkpoint_field(cp, "spatial_var")
            mapped_var = self._map_spatial_field_to_cells(spatial_var_raw)
            obs_cov_used = False
            if mapped_var is not None:
                k_v = mapped_var.shape[1]
                if k_v == N_STATES:
                    v_safe = np.where(np.isfinite(mapped_var) & (mapped_var > 0.0), mapped_var, cell_stds ** 2)
                    cell_stds = np.maximum(cell_stds * 0.25, np.sqrt(v_safe))
                    obs_cov_used = True
                elif k_v == len(_SPATIALLY_SUPPORTED_STATE_NAMES):
                    for v_i, s_name in enumerate(_SPATIALLY_SUPPORTED_STATE_NAMES):
                        s_idx = _STATE_INDEX_BY_NAME[s_name]
                        v_col = mapped_var[:, v_i]
                        valid_v = np.isfinite(v_col) & (v_col > 0.0)
                        cell_stds[valid_v, s_idx] = np.maximum(
                            cell_stds[valid_v, s_idx] * 0.25,
                            np.sqrt(v_col[valid_v]),
                        )
                    obs_cov_used = True

            # Build observation-supported covariance ensemble perturbations
            gen = np.random.default_rng(init_rng.getrandbits(128))
            z = gen.standard_normal((n_cells, n_ens, N_STATES))
            z -= np.mean(z, axis=1, keepdims=True)
            z_std = np.std(z, axis=1, ddof=1, keepdims=True)
            z = np.where(z_std > 1e-9, z / z_std, z)

            sp_cov_raw = self._checkpoint_field(cp, "spatial_covariance")
            st_cov_raw = self._checkpoint_field(cp, "state_covariance")
            pert: Optional[np.ndarray] = None

            if sp_cov_raw is not None:
                sp_cov = np.asarray(sp_cov_raw, dtype=np.float64)
                if sp_cov.shape == (n_cells, n_cells) and n_cells <= 1024:
                    sym_cov = 0.5 * (sp_cov + sp_cov.T)
                    eigvals, eigvecs = np.linalg.eigh(sym_cov)
                    l_cell = eigvecs @ np.diag(np.sqrt(np.maximum(0.0, eigvals)))
                    corr_z = np.einsum("ij,jmk->imk", l_cell, z)
                    corr_z -= np.mean(corr_z, axis=1, keepdims=True)
                    pert = corr_z * cell_stds[:, None, :]
                    obs_cov_used = True
                elif sp_cov.shape == (N_STATES, N_STATES):
                    sym_cov = 0.5 * (sp_cov + sp_cov.T)
                    eigvals, eigvecs = np.linalg.eigh(sym_cov)
                    l_13 = eigvecs @ np.diag(np.sqrt(np.maximum(0.0, eigvals)))
                    pert = np.einsum("nmk,dk->nmd", z, l_13)
                    obs_cov_used = True

            if pert is None and st_cov_raw is not None:
                st_cov = np.asarray(st_cov_raw, dtype=np.float64)
                if st_cov.shape == (N_STATES, N_STATES) and np.all(np.isfinite(st_cov)):
                    sym_cov = 0.5 * (st_cov + st_cov.T)
                    eigvals, eigvecs = np.linalg.eigh(sym_cov)
                    l_13 = eigvecs @ np.diag(np.sqrt(np.maximum(0.0, eigvals)))
                    pert = np.einsum("nmk,dk->nmd", z, l_13)
                    obs_cov_used = True

            if pert is None:
                pert = z * cell_stds[:, None, :]

            pert -= np.mean(pert, axis=1, keepdims=True)
            ensemble = clamp_ensemble(cell_means[:, None, :] + pert)

            self._last_causal_init_mode = "strictly_prior_frozen_spatial_checkpoint"
            self._last_init_source_ts = chosen_meta["st_iso"]
            self._last_init_provenance = {
                "mode": self._last_causal_init_mode,
                "source_type": "frozen_spatial_checkpoint",
                "checkpoint_id": chosen_meta["checkpoint_id"],
                "event_id": self._checkpoint_field(cp, "last_obs_event_id"),
                "committed_at": chosen_meta["committed_at"],
                "acquisition_time": chosen_meta["st_iso"],
                "input_manifest_hash": chosen_meta["input_manifest_hash"],
                "model_config_id": chosen_meta["model_config_id"],
                "rejected_unprovenanced_count": rejected_frozen,
                "observation_supported_covariance_used": obs_cov_used,
            }
            return ensemble, {
                "causal_init_mode": self._last_causal_init_mode,
                "init_source_ts_iso": chosen_meta["st_iso"],
                "init_source_ts_epoch": chosen_meta["st_ts"],
                "frozen_checkpoint_id": chosen_meta["checkpoint_id"],
                "frozen_checkpoint_committed_at": chosen_meta["committed_at"],
                "frozen_checkpoint_manifest_hash": chosen_meta["input_manifest_hash"],
                "observation_supported_covariance_used": obs_cov_used,
                "init_provenance": copy.deepcopy(self._last_init_provenance),
            }

        # Fallback: strictly prior provenanced trajectory step (if any), else uninformative uniform prior
        init_post, causal_init_mode, init_source_ts_iso, init_source_ts_epoch = (
            self._select_strictly_prior_trajectory_init(first_ts)
        )
        base_ens, _ = initialize_ensemble(
            node_ids=["plot_0"],
            n_ensemble=n_ens,
            priors={},
            crop_context=self.crop_context,
            rng=init_rng,
            scenes=[],
            initial_posterior=init_post,
            return_array=True,
        )
        base_ens = clamp_ensemble(np.asarray(base_ens, dtype=np.float64))
        # Uniform physical prior across all active interior cells — ZERO rng.gauss synthetic heterogeneity!
        ensemble = np.broadcast_to(base_ens, (n_cells, n_ens, N_STATES)).copy()
        if rejected_frozen > 0:
            self._last_init_provenance["rejected_unprovenanced_count"] = (
                int(self._last_init_provenance.get("rejected_unprovenanced_count") or 0)
                + rejected_frozen
            )
        self._last_init_provenance["source_type"] = (
            "trajectory_checkpoint" if init_post is not None else "uninformative_physical_prior"
        )
        self._last_init_provenance["observation_supported_covariance_used"] = False
        if init_post is None:
            causal_init_mode = unprov_mode
        return ensemble, {
            "causal_init_mode": causal_init_mode,
            "init_source_ts_iso": init_source_ts_iso,
            "init_source_ts_epoch": init_source_ts_epoch,
            "frozen_checkpoint_id": self._last_init_provenance.get("checkpoint_id"),
            "frozen_checkpoint_committed_at": self._last_init_provenance.get("committed_at"),
            "frozen_checkpoint_manifest_hash": self._last_init_provenance.get("input_manifest_hash"),
            "observation_supported_covariance_used": False,
            "init_provenance": copy.deepcopy(self._last_init_provenance),
        }

    def _run_production_grid_pass(
        self,
        *,
        train_records: Sequence[Mapping[str, Any]],
        heldout_records: Sequence[Mapping[str, Any]],
        params: Mapping[str, Any],
        pass_tag: str,
    ) -> Dict[str, Any]:
        n_cells = self.modeled_spatial_cells

        def _init_tier4(
            first_ts: Optional[float], init_rng: random.Random
        ) -> Tuple[np.ndarray, Dict[str, Any]]:
            return self._initialize_production_grid_ensemble(
                first_ts=first_ts,
                init_rng=init_rng,
            )

        def _evaluate_grid_forward(
            ens_arr: np.ndarray,
            ch: str,
            w_ch: np.ndarray,
        ) -> Tuple[Optional[np.ndarray], Optional[float], Optional[float], float]:
            """Vectorized mask-weighted observation operator H_ch(X) across (n_cells, n_ensemble, 13)."""
            y_cell_ens = _vectorized_forward_predict_channel(ch, ens_arr)  # (n_cells, n_ensemble)
            if y_cell_ens is None or not np.all(np.isfinite(y_cell_ens)):
                return None, None, None, 0.0
            y_ens = w_ch @ y_cell_ens  # (n_ensemble,)
            y_mean = float(np.mean(y_ens))
            a_y = y_ens - y_mean
            p_ens_var = max(1e-8, float(np.dot(a_y, a_y) / max(1, self.n_ensemble - 1)))
            cell_means = np.mean(y_cell_ens, axis=1)
            spatial_var = float(np.sum(w_ch * (cell_means - y_mean) ** 2))
            p_total_obs = max(1e-8, p_ens_var + 0.25 * spatial_var)
            return y_ens, y_mean, p_total_obs, math.sqrt(max(0.0, spatial_var))

        def _eval_tier4(
            ens_arr: np.ndarray, ch: str, rec: Mapping[str, Any]
        ) -> Tuple[Optional[np.ndarray], Optional[float], Optional[float], float, np.ndarray]:
            w_ch = self._support_weights_for_channel(ch, rec)
            y_ens, y_mean, p_total_obs, sp_std = _evaluate_grid_forward(ens_arr, ch, w_ch)
            cell_means = np.mean(ens_arr, axis=1)
            parcel_mean = self.cell_weights @ cell_means
            return y_ens, y_mean, p_total_obs, sp_std, parcel_mean

        def _update_tier4(
            ens_arr: np.ndarray, ch: str, y_obs: float, r_eff: float, rec: Mapping[str, Any]
        ) -> Tuple[np.ndarray, float, float, np.ndarray]:
            prior_cell_means = np.mean(ens_arr, axis=1)
            parcel_prior_13 = self.cell_weights @ prior_cell_means

            allowed_mask, has_allowed = _allowed_state_update_mask(ch)
            if not has_allowed:
                self._last_step_update_meta = {
                    "mode": "excluded_forbidden_or_not_assimilated",
                    "proxy_scalar_only": True,
                    "excluded_reason": "excluded_forbidden_or_not_assimilated",
                }
                return ens_arr, 0.0, 0.0, parcel_prior_13.copy()

            # Route through canonical assimilation.filter.update_step_ht when spatial operator + scene exist
            rec_map = rec if isinstance(rec, Mapping) else {}
            obs_id_key = str(
                rec_map.get("obs_id")
                or rec_map.get("observation_event_id")
                or rec_map.get("obs_event_id")
                or ""
            ).strip()
            op = (
                rec_map.get("operator")
                or self.spatial_operators.get(obs_id_key)
                or self.spatial_operators.get(ch)
            )
            sc = rec_map.get("scene")
            if op is not None and sc is not None and getattr(op, "H_matrix", None) is not None:
                ht_rng = self._make_deterministic_rng(self.seed, pass_tag, "tier4_ht", obs_id_key, ch)
                updated_ens, reports = update_step_ht(
                    ens_arr.copy(),
                    sc,
                    op,
                    ht_rng,
                    node_ids=self.node_ids,
                )
                updated_arr = clamp_ensemble(np.asarray(updated_ens, dtype=np.float64))
                ch_report = next(
                    (r for r in reports if str(r.get("obs_name") or "").lower() == ch),
                    None,
                )
                if ch_report is not None and not ch_report.get("update_applied", False):
                    rep_mode = str(ch_report.get("mode") or "")
                    if rep_mode == "excluded_missing_forward_model":
                        excl_reason = "excluded_missing_forward_model"
                    elif rep_mode == "excluded_forbidden_or_not_assimilated":
                        excl_reason = "excluded_forbidden_or_not_assimilated"
                    else:
                        excl_reason = None
                    if excl_reason is not None:
                        self._last_step_update_meta = {
                            "mode": excl_reason,
                            "proxy_scalar_only": False,
                            "excluded_reason": excl_reason,
                        }
                        return ens_arr, 0.0, 0.0, parcel_prior_13.copy()

                # Defensive enforcement: guarantee forbidden/NOT_ASSIMILATED states are unchanged
                if not np.all(allowed_mask):
                    updated_arr[:, :, ~allowed_mask] = ens_arr[:, :, ~allowed_mask]
                    updated_arr = clamp_ensemble(updated_arr)

                post_cell_means = np.mean(updated_arr, axis=1)
                parcel_post_13 = self.cell_weights @ post_cell_means
                delta_l2 = float(np.mean(np.linalg.norm(post_cell_means - prior_cell_means, axis=1)))
                self._last_step_update_meta = {
                    "mode": "ht_per_pixel_ensrf",
                    "proxy_scalar_only": False,
                    "excluded_reason": None,
                }
                return updated_arr, 1.0 if ch_report and ch_report.get("update_applied") else 0.0, delta_l2, parcel_post_13.copy()

            w_ch = self._support_weights_for_channel(ch, rec)
            y_ens, y_enkf_mean, p_obs_cur, _ = _evaluate_grid_forward(ens_arr, ch, w_ch)
            if y_ens is None or y_enkf_mean is None or p_obs_cur is None:
                self._last_step_update_meta = {
                    "mode": "excluded_missing_forward_model",
                    "proxy_scalar_only": True,
                    "excluded_reason": "excluded_missing_forward_model",
                }
                return ens_arr, 0.0, 0.0, parcel_prior_13.copy()

            a_y = y_ens - y_enkf_mean
            s_t = max(1e-10, p_obs_cur + r_eff)
            k_obs_gain = p_obs_cur / s_t
            alpha_ensrf = 1.0 / (1.0 + math.sqrt(max(0.0, r_eff) / s_t))
            innov_enkf = y_obs - y_enkf_mean

            x_bar = np.mean(ens_arr, axis=1)  # (n_cells, 13)
            a_x = ens_arr - x_bar[:, None, :]  # (n_cells, n_ensemble, 13)
            p_xy = np.einsum("nmk,m->nk", a_x, a_y) / float(max(1, self.n_ensemble - 1))  # (n_cells, 13)
            k_mat = p_xy / s_t  # (n_cells, 13)
            # Strictly zero Kalman updates on forbidden or NOT_ASSIMILATED states (V45-E-03)
            k_mat[:, ~allowed_mask] = 0.0
            x_post_mean = x_bar + k_mat * innov_enkf  # (n_cells, 13)
            a_x_post = a_x - alpha_ensrf * (a_y[None, :, None] * k_mat[:, None, :])
            new_ens = clamp_ensemble(x_post_mean[:, None, :] + a_x_post)
            post_cell_means = np.mean(new_ens, axis=1)
            parcel_post_13 = self.cell_weights @ post_cell_means
            k_l2 = float(np.mean(np.linalg.norm(k_mat, axis=1)))
            self._last_step_update_meta = {
                "mode": "proxy_scalar_only",
                "proxy_scalar_only": True,
                "excluded_reason": None,
            }
            return new_ens, float(k_obs_gain), k_l2, parcel_post_13.copy()

        return self._execute_bitemporal_replay_pass(
            train_records=train_records,
            heldout_records=heldout_records,
            params=params,
            pass_tag=pass_tag,
            init_ensemble_fn=_init_tier4,
            init_rng_tag="prod_grid_init",
            step_rng_tag="prod_grid_propagate",
            rng_dims=(n_cells, self.n_ensemble),
            eval_forward_fn=_eval_tier4,
            apply_update_fn=_update_tier4,
            bma_node_ids=["plot_0"],
            bma_node_weights=None,
            track_management_events=True,
        )

    def run_episode(
        self,
        *,
        train_records: Sequence[Mapping[str, Any]],
        heldout_records: Sequence[Mapping[str, Any]],
        baseline_params: Optional[Mapping[str, Any]] = None,
        candidate_params: Optional[Mapping[str, Any]] = None,
        baseline_parameters: Optional[Mapping[str, Any]] = None,
        candidate_parameters: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Run baseline and candidate Tier-4 adaptive production-grid 13-state EnKF + KNKF + BMA replay."""
        base_p = baseline_params if baseline_params is not None else baseline_parameters
        cand_p = candidate_params if candidate_params is not None else candidate_parameters
        if base_p is None or cand_p is None:
            raise ValueError("Both baseline_params and candidate_params are required")

        base_out = self._run_production_grid_pass(
            train_records=train_records,
            heldout_records=heldout_records,
            params=base_p,
            pass_tag="baseline",
        )
        cand_out = self._run_production_grid_pass(
            train_records=train_records,
            heldout_records=heldout_records,
            params=cand_p,
            pass_tag="candidate",
        )

        base_posts = base_out["heldout_post_means_13"]
        cand_posts = cand_out["heldout_post_means_13"]
        n_cmp = min(len(base_posts), len(cand_posts))
        if n_cmp > 0:
            step_sq_shifts = [
                float(np.sum(((cand_posts[i] - base_posts[i]) / self._state_spans) ** 2)) / float(N_STATES)
                for i in range(n_cmp)
            ]
            shift_l2 = math.sqrt(sum(step_sq_shifts) / float(n_cmp))
        else:
            shift_l2 = 0.0

        all_experts = sorted(
            set(base_out["bma_experts_used"]) | set(cand_out["bma_experts_used"])
        )
        knkf_applied = round(
            max(_KNKF_MIN_WEIGHT, min(_KNKF_MAX_WEIGHT, float(cand_p.get("knkf_blend_weight", 0.0)))),
            6,
        )
        native_channels = sorted(self._observed_support_channels)
        grid_shape = [self.grid_height, self.grid_width]
        can_qualify = bool(cand_out["is_causal_forecasting_replay"])

        diagnostics = {
            "learning_tier": self.LEARNING_TIER,
            "learning_replay_mode": self.learning_replay_mode,
            "is_causal_forecasting_replay": cand_out["is_causal_forecasting_replay"],
            "bitemporal_knowledge_causality_enforced": cand_out["bitemporal_knowledge_causality_enforced"],
            "causal_learning_diagnostic_flag": cand_out["causal_learning_diagnostic_flag"],
            "production_filter_equivalence_preserved": cand_out["production_filter_equivalence_preserved"],
            "proxy_scalar_only": cand_out["proxy_scalar_only"],
            "update_provenance_mode": cand_out["update_provenance_mode"],
            "ht_spatial_updates_count": int(cand_out["ht_spatial_updates_count"]),
            "proxy_scalar_only_updates_count": int(cand_out["proxy_scalar_only_updates_count"]),
            "degraded_unprovenanced_excluded_count": int(cand_out["degraded_unprovenanced_excluded_count"]),
            "degraded_unprovenanced_admitted_count": int(cand_out["degraded_unprovenanced_admitted_count"]),
            "excluded_missing_forward_model_count": int(cand_out["excluded_missing_forward_model_count"]),
            "excluded_forbidden_or_not_assimilated_count": int(cand_out["excluded_forbidden_or_not_assimilated_count"]),
            "late_arriving_observations_withheld_from_causal_predictions": int(
                cand_out["late_arriving_observations_withheld_from_causal_predictions"]
            ),
            "late_arriving_observation_ids_withheld": list(
                cand_out["late_arriving_observation_ids_withheld"]
            ),
            "late_arriving_observations_withheld_details": list(
                cand_out["late_arriving_observations_withheld_details"]
            ),
            "deferred_late_observations_assimilated_later_count": int(
                cand_out["deferred_late_observations_assimilated_later_count"]
            ),
            "heldout_predictions_baseline": list(base_out["heldout_predictions"]),
            "heldout_predictions_candidate": list(cand_out["heldout_predictions"]),
            "is_full_spatial_ensemble_replay": True,
            "is_production_grid_replay": True,
            "screening_only": False,
            "can_qualify_production_spatial_promotion": can_qualify,
            "synthetic_heterogeneity_used": False,
            "grid_id": self.grid_id,
            "grid_shape": grid_shape,
            "spatial_grid_shape": grid_shape,
            "total_grid_cells": self.total_grid_cells,
            "active_interior_cells": self.active_interior_cells,
            "modeled_spatial_cells": self.modeled_spatial_cells,
            "subblock_conserved": self._subblock_stride > 1,
            "n_spatial_nodes": self.modeled_spatial_cells,
            "cell_area_m2": self.cell_area_m2,
            "native_support_channels": native_channels,
            "frozen_checkpoint_id": cand_out["frozen_checkpoint_id"],
            "frozen_checkpoint_committed_at": cand_out["frozen_checkpoint_committed_at"],
            "frozen_checkpoint_manifest_hash": cand_out["frozen_checkpoint_manifest_hash"],
            "observation_supported_covariance_used": cand_out["observation_supported_covariance_used"],
            "init_provenance": cand_out["init_provenance"],
            "mean_spatial_node_obs_std": cand_out["mean_spatial_node_obs_std"],
            "management_events_applied": int(cand_out["management_events_applied"]),
            "n_states": N_STATES,
            "n_ensemble": self.n_ensemble,
            "causal_initialization_mode": cand_out["causal_initialization_mode"],
            "initialization_source_timestamp": cand_out["initialization_source_timestamp"],
            "weather_days_excluded_causal_availability": max(
                int(base_out["weather_days_excluded_causal_availability"]),
                int(cand_out["weather_days_excluded_causal_availability"]),
            ),
            "propagation_steps_executed": int(cand_out["propagation_steps_executed"]),
            "channel_updates_executed": int(cand_out["channel_updates_executed"]),
            "simultaneous_event_groups_count": int(cand_out["simultaneous_event_groups_count"]),
            "event_groups_count": int(cand_out["event_groups_count"]),
            "mean_kalman_gain_baseline": base_out["mean_kalman_gain"],
            "mean_kalman_gain_candidate": cand_out["mean_kalman_gain"],
            "mean_kalman_gain_13state_l2_baseline": base_out["mean_kalman_gain_13state_l2"],
            "mean_kalman_gain_13state_l2_candidate": cand_out["mean_kalman_gain_13state_l2"],
            "posterior_mean_shift_l2": round(shift_l2, 6),
            "train_warmup_steps": len(train_records),
            "heldout_steps_replayed": len(heldout_records),
            "bma_experts_used": all_experts,
            "knkf_blend_weight_applied": knkf_applied,
        }

        return {
            "execution_mode": self.EXECUTION_MODE,
            "learning_tier": self.LEARNING_TIER,
            "learning_replay_mode": self.learning_replay_mode,
            "is_causal_forecasting_replay": cand_out["is_causal_forecasting_replay"],
            "bitemporal_knowledge_causality_enforced": cand_out["bitemporal_knowledge_causality_enforced"],
            "proxy_scalar_only": cand_out["proxy_scalar_only"],
            "update_provenance_mode": cand_out["update_provenance_mode"],
            "late_arriving_observations_withheld_from_causal_predictions": int(
                cand_out["late_arriving_observations_withheld_from_causal_predictions"]
            ),
            "heldout_predictions": list(cand_out["heldout_predictions"]),
            "is_production_grid_replay": True,
            "can_qualify_production_spatial_promotion": can_qualify,
            "synthetic_heterogeneity_used": False,
            "grid_id": self.grid_id,
            "grid_shape": grid_shape,
            "active_interior_cells": self.active_interior_cells,
            "cell_area_m2": self.cell_area_m2,
            "native_support_channels": native_channels,
            "frozen_checkpoint_id": cand_out["frozen_checkpoint_id"],
            "frozen_checkpoint_committed_at": cand_out["frozen_checkpoint_committed_at"],
            "frozen_checkpoint_manifest_hash": cand_out["frozen_checkpoint_manifest_hash"],
            "observation_supported_covariance_used": cand_out["observation_supported_covariance_used"],
            "init_provenance": cand_out["init_provenance"],
            "baseline_eval": dict(base_out["metrics"]),
            "candidate_eval": dict(cand_out["metrics"]),
            "baseline": dict(base_out["metrics"]),
            "candidate": dict(cand_out["metrics"]),
            "kalman_replay_diagnostics": diagnostics,
        }

    def __call__(
        self,
        *,
        train_records: Sequence[Mapping[str, Any]],
        heldout_records: Sequence[Mapping[str, Any]],
        baseline_params: Optional[Mapping[str, Any]] = None,
        candidate_params: Optional[Mapping[str, Any]] = None,
        baseline_parameters: Optional[Mapping[str, Any]] = None,
        candidate_parameters: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        return self.run_episode(
            train_records=train_records,
            heldout_records=heldout_records,
            baseline_params=baseline_params,
            candidate_params=candidate_params,
            baseline_parameters=baseline_parameters,
            candidate_parameters=candidate_parameters,
        )


class ControlledScientificLearner:
    """Bounded, held-out gated scientific learner for ASMAE noise scales, KNKF & BMA weights (V4-E / V4.1-D)."""

    def __init__(
        self,
        *,
        causal_learning_diagnostic_flag: Optional[str] = None,
    ) -> None:
        self.causal_learning_diagnostic_flag: Optional[str] = (
            str(causal_learning_diagnostic_flag).strip()
            if causal_learning_diagnostic_flag is not None and str(causal_learning_diagnostic_flag).strip()
            else None
        )

    @staticmethod
    def verify_rollback(
        receipt: Any,
        *,
        restored_bma_weights: Optional[Mapping[str, float]] = None,
        restored_q_scale: Optional[float] = None,
        restored_r_scale: Optional[float] = None,
        restored_knkf_blend_weight: Optional[float] = None,
    ) -> Dict[str, Any]:
        return verify_rollback(
            receipt,
            restored_bma_weights=restored_bma_weights,
            restored_q_scale=restored_q_scale,
            restored_r_scale=restored_r_scale,
            restored_knkf_blend_weight=restored_knkf_blend_weight,
        )

    @staticmethod
    def _model_prediction_for_record(
        rec: Mapping[str, Any],
        *,
        bma_weights: Mapping[str, float],
        use_bma_for_mean: bool,
    ) -> float:
        y_obs = float(rec["y_obs"])
        if use_bma_for_mean and rec.get("expert_errors"):
            errs_map: Mapping[str, float] = rec["expert_errors"]
            if bma_weights and all(k in errs_map for k in bma_weights):
                bma_err = sum(float(bma_weights[k]) * float(errs_map[k]) for k in bma_weights)
                return y_obs + bma_err
        return float(rec["y_pred"])

    @staticmethod
    def _fit_knkf_residual_models(
        train_records: Sequence[Dict[str, Any]],
        *,
        bma_weights: Mapping[str, float],
        use_bma_for_mean: bool,
        cur_knkf: float,
        max_step: float,
    ) -> Tuple[Dict[str, Dict[str, float]], float, float]:
        """Fit per-channel Ridge-regularized lag-1 KNKF residual predictors strictly on train_records.

        Returns ``(per_channel_models, proposed_knkf_blend_weight, train_r2)``.
        """
        by_ch: Dict[str, List[float]] = {}
        for r in train_records:
            ch = str(r.get("channel") or "default")
            y_model = ControlledScientificLearner._model_prediction_for_record(
                r, bma_weights=bma_weights, use_bma_for_mean=use_bma_for_mean
            )
            by_ch.setdefault(ch, []).append(float(r["y_obs"]) - y_model)

        models: Dict[str, Dict[str, float]] = {}
        all_e: List[float] = []
        all_rhat: List[float] = []

        for ch, errs in by_ch.items():
            n = len(errs)
            if n < 3:
                models[ch] = {"bias": 0.0, "phi": 0.0}
                continue
            mean_e = sum(errs) / n
            # Ridge shrinkage on mean bias
            bias = (n / (n + 4.0)) * mean_e
            centered = [e - mean_e for e in errs]
            num = sum(centered[i - 1] * centered[i] for i in range(1, n))
            den = sum(centered[i - 1] ** 2 for i in range(1, n)) + 1e-4
            phi = max(-0.85, min(0.85, num / den))
            models[ch] = {"bias": bias, "phi": phi}

            prev_e = 0.0
            for e in errs:
                rhat = bias + phi * (prev_e - mean_e)
                all_e.append(e)
                all_rhat.append(rhat)
                prev_e = e
            models[ch]["mean_e"] = mean_e

        if len(all_e) < 3:
            return models, cur_knkf, 0.0

        mse_base = sum(e * e for e in all_e) / len(all_e)
        rhat_sq = sum(rh * rh for rh in all_rhat)
        dot_er = sum(e * rh for e, rh in zip(all_e, all_rhat))

        # Evaluate raw R^2 of the KNKF residual predictor on train_records
        if mse_base <= 1e-12 or rhat_sq <= 1e-12 or dot_er <= 0.0:
            return models, max(_KNKF_MIN_WEIGHT, cur_knkf - max_step) if cur_knkf > 0.0 else 0.0, 0.0

        # Closed-form ridge optimum w* in [0.0, 0.35]
        ridge_pen = 0.20 * len(all_e) * mse_base
        w_opt = max(_KNKF_MIN_WEIGHT, min(_KNKF_MAX_WEIGHT, dot_er / (rhat_sq + ridge_pen)))
        # Compute achieved train R^2 with unit residual vs w_opt
        mse_knkf = sum((e - w_opt * rh) ** 2 for e, rh in zip(all_e, all_rhat)) / len(all_e)
        train_r2 = max(0.0, 1.0 - (mse_knkf / max(1e-12, mse_base)))

        if train_r2 < 0.05:
            # Weak residual signal: do not inflate KNKF blend weight
            w_target = 0.0
        else:
            w_target = w_opt

        lo_w = max(_KNKF_MIN_WEIGHT, cur_knkf - max_step)
        hi_w = min(_KNKF_MAX_WEIGHT, cur_knkf + max_step)
        cand_knkf = max(lo_w, min(hi_w, w_target))
        return models, round(cand_knkf, 6), round(train_r2, 6)

    @staticmethod
    def _compute_channel_ref_dt_days(records: Sequence[Dict[str, Any]]) -> Dict[str, float]:
        by_ch_ts: Dict[str, List[float]] = {}
        for r in records:
            ch = str(r.get("channel") or "default")
            ts = float(r.get("sort_ts") or 0.0)
            if ts > 0.0:
                by_ch_ts.setdefault(ch, []).append(ts)
        ref_dts: Dict[str, float] = {}
        for ch, ts_list in by_ch_ts.items():
            dts = [
                (ts_list[i] - ts_list[i - 1]) / 86400.0
                for i in range(1, len(ts_list))
                if ts_list[i] > ts_list[i - 1]
            ]
            if dts:
                dts.sort()
                ref_dts[ch] = max(0.5, min(30.0, dts[len(dts) // 2]))
            else:
                ref_dts[ch] = 5.0
        return ref_dts

    @classmethod
    def _run_single_sequential_filter(
        cls,
        *,
        train_records: Sequence[Dict[str, Any]],
        heldout_records: Sequence[Dict[str, Any]],
        bma_weights: Mapping[str, float],
        q_scale: float,
        r_scale: float,
        knkf_blend_weight: float,
        knkf_models: Mapping[str, Mapping[str, float]],
        ref_dt_by_channel: Mapping[str, float],
        use_bma_for_mean: bool,
    ) -> Dict[str, Any]:
        """Run actual chronological sequential Kalman/EnKF + KNKF + BMA recursion.

        Groups simultaneous multi-channel acquisitions at the same instant so physical
        time advances ONCE per acquisition event (never between co-acquired channels)
        and all simultaneous channels are scored against pre-assimilation prior states
        before measurement updates execute at ``dt_days = 0.0`` (V42-P1-05).
        """
        # Per-channel filter state: {ch: (x_post, P_post, last_ts, prev_model_innov)}
        ch_state: Dict[str, Tuple[float, float, float, float]] = {}

        train_z2_vals: List[float] = []
        heldout_crps: List[float] = []
        heldout_sq_err: List[float] = []
        heldout_cov1 = 0
        heldout_cov2 = 0
        heldout_gains: List[float] = []
        heldout_post_means: List[float] = []

        propagation_steps_executed = 0
        channel_updates_executed = 0
        simultaneous_event_groups_count = 0
        total_event_groups_count = 0
        prev_event_ts: Optional[float] = None

        train_groups = _group_records_into_acquisition_events(train_records)
        heldout_groups = _group_records_into_acquisition_events(heldout_records)
        combined_groups: List[Tuple[bool, Dict[str, Any]]] = (
            [(False, g) for g in train_groups]
            + [(True, g) for g in heldout_groups]
        )

        for is_heldout, ev_group in combined_groups:
            recs = list(ev_group.get("records") or ())
            if not recs:
                continue
            total_event_groups_count += 1
            if len(recs) > 1:
                simultaneous_event_groups_count += 1

            event_ts = float(ev_group.get("sort_ts") or 0.0)
            if prev_event_ts is not None and event_ts > prev_event_ts and prev_event_ts > 0.0:
                propagation_steps_executed += 1

            # Phase A: Score all simultaneous channels strictly against pre-assimilation prior state
            prior_state_snapshot = dict(ch_state)
            staged_updates: List[Tuple[str, float, float, float, float, float, float, float]] = []

            for rec in recs:
                ch = str(rec.get("channel") or "default")
                y_obs = float(rec["y_obs"])
                ts = float(rec.get("sort_ts") or 0.0)
                sigma0 = max(1e-6, float(rec["pred_sigma"]))
                v0 = sigma0 * sigma0
                ref_dt = float(ref_dt_by_channel.get(ch, 5.0))

                obs_sigma = rec.get("obs_sigma")
                if obs_sigma is not None and float(obs_sigma) > 0.0:
                    r0_step = min(0.85 * v0, float(obs_sigma) ** 2)
                else:
                    r0_step = _DEFAULT_OBS_VAR_FRAC * v0

                y_model = cls._model_prediction_for_record(
                    rec, bma_weights=bma_weights, use_bma_for_mean=use_bma_for_mean
                )
                knkf_m = knkf_models.get(ch) or {}
                bias_c = float(knkf_m.get("bias", 0.0))
                phi_c = float(knkf_m.get("phi", 0.0))
                mean_e_c = float(knkf_m.get("mean_e", 0.0))

                if ch not in prior_state_snapshot:
                    rho_t = 0.0
                    q0_step = max(1e-10, v0 - r0_step)
                    knkf_corr = float(knkf_blend_weight) * bias_c
                    x_prior = y_model + knkf_corr
                    p_prior = max(1e-10, (float(q_scale) ** 2) * q0_step)
                else:
                    x_prev, p_prev, prev_ts, prev_model_innov = prior_state_snapshot[ch]
                    if ts > prev_ts and prev_ts > 0.0:
                        dt_days = max(0.0, min(60.0, (ts - prev_ts) / 86400.0))
                    else:
                        dt_days = 0.0
                    if dt_days <= 0.0:
                        # Zero elapsed time: no synthetic dt=5.0 jump
                        dt_ratio = 0.0
                        rho_t = _STATE_CARRY_RHO0
                        q0_step = 0.0
                    else:
                        dt_ratio = max(0.5, min(2.5, dt_days / max(0.25, ref_dt)))
                        rho_t = _STATE_CARRY_RHO0 * math.exp(-dt_days / _STATE_CARRY_TAU_DAYS)
                        q0_base = max(1e-10, v0 - r0_step - (rho_t * rho_t) * min(p_prev, 0.5 * v0))
                        q0_step = max(1e-10, q0_base * dt_ratio)
                    knkf_rhat = bias_c + phi_c * (prev_model_innov - mean_e_c)
                    knkf_corr = float(knkf_blend_weight) * knkf_rhat
                    x_prior = rho_t * x_prev + (1.0 - rho_t) * y_model + knkf_corr
                    p_prior = max(1e-10, (rho_t * rho_t) * p_prev + (float(q_scale) ** 2) * q0_step)

                r_step = max(1e-10, (float(r_scale) ** 2) * r0_step)
                s_innov = max(1e-10, p_prior + r_step)
                sigma_prior = math.sqrt(s_innov)

                innov = y_obs - x_prior
                abs_z = abs(innov) / sigma_prior

                if is_heldout:
                    heldout_crps.append(_gaussian_crps(y_obs, x_prior, sigma_prior))
                    heldout_sq_err.append(innov * innov)
                    if abs_z <= 1.0:
                        heldout_cov1 += 1
                    if abs_z <= 2.0:
                        heldout_cov2 += 1
                else:
                    train_z2_vals.append((innov / sigma_prior) ** 2)

                staged_updates.append((ch, y_obs, y_model, ts, x_prior, p_prior, s_innov, innov))

            # Phase B: Execute measurement updates at dt_days = 0.0 after all simultaneous priors are scored
            for ch, y_obs, y_model, ts, x_prior, p_prior, s_innov, innov in staged_updates:
                k_gain = p_prior / s_innov
                x_post = x_prior + k_gain * innov
                p_post = max(1e-10, (1.0 - k_gain) * p_prior)
                channel_updates_executed += 1

                if is_heldout:
                    heldout_gains.append(k_gain)
                    heldout_post_means.append(x_post)

                ch_state[ch] = (x_post, p_post, ts, y_obs - y_model)

            if event_ts > 0.0:
                prev_event_ts = event_ts

        n_ho = max(1, len(heldout_crps))
        return {
            "crps": round(sum(heldout_crps) / n_ho, 6),
            "rmse": round(math.sqrt(sum(heldout_sq_err) / n_ho), 6),
            "coverage_1sigma": round(heldout_cov1 / n_ho, 4),
            "coverage_2sigma": round(heldout_cov2 / n_ho, 4),
            "mean_kalman_gain": round(sum(heldout_gains) / max(1, len(heldout_gains)), 6),
            "heldout_post_means": heldout_post_means,
            "train_mean_z2": sum(train_z2_vals) / max(1, len(train_z2_vals)),
            "propagation_steps_executed": propagation_steps_executed,
            "channel_updates_executed": channel_updates_executed,
            "simultaneous_event_groups_count": simultaneous_event_groups_count,
            "event_groups_count": total_event_groups_count,
        }

    @classmethod
    def _run_sequential_enkf_knkf_bma_replay(
        cls,
        *,
        train_records: Sequence[Dict[str, Any]],
        heldout_records: Sequence[Dict[str, Any]],
        baseline_parameters: Mapping[str, Any],
        candidate_parameters: Mapping[str, Any],
        knkf_models: Mapping[str, Mapping[str, float]],
        use_bma_for_mean: bool,
    ) -> Dict[str, Any]:
        """Run Tier-1 reduced-order scalar sequential Kalman/KNKF+BMA replay for baseline vs candidate."""
        ref_dt = cls._compute_channel_ref_dt_days(train_records)
        base_out = cls._run_single_sequential_filter(
            train_records=train_records,
            heldout_records=heldout_records,
            bma_weights=baseline_parameters["bma_weights"],
            q_scale=float(baseline_parameters["q_scale"]),
            r_scale=float(baseline_parameters["r_scale"]),
            knkf_blend_weight=float(baseline_parameters.get("knkf_blend_weight", 0.0)),
            knkf_models=knkf_models,
            ref_dt_by_channel=ref_dt,
            use_bma_for_mean=use_bma_for_mean,
        )
        cand_out = cls._run_single_sequential_filter(
            train_records=train_records,
            heldout_records=heldout_records,
            bma_weights=candidate_parameters["bma_weights"],
            q_scale=float(candidate_parameters["q_scale"]),
            r_scale=float(candidate_parameters["r_scale"]),
            knkf_blend_weight=float(candidate_parameters.get("knkf_blend_weight", 0.0)),
            knkf_models=knkf_models,
            ref_dt_by_channel=ref_dt,
            use_bma_for_mean=use_bma_for_mean,
        )

        base_posts = base_out["heldout_post_means"]
        cand_posts = cand_out["heldout_post_means"]
        n_cmp = min(len(base_posts), len(cand_posts))
        if n_cmp > 0:
            shift_l2 = math.sqrt(
                sum((cand_posts[i] - base_posts[i]) ** 2 for i in range(n_cmp)) / n_cmp
            )
        else:
            shift_l2 = 0.0

        return {
            "baseline": {
                "crps": base_out["crps"],
                "rmse": base_out["rmse"],
                "coverage_1sigma": base_out["coverage_1sigma"],
                "coverage_2sigma": base_out["coverage_2sigma"],
            },
            "candidate": {
                "crps": cand_out["crps"],
                "rmse": cand_out["rmse"],
                "coverage_1sigma": cand_out["coverage_1sigma"],
                "coverage_2sigma": cand_out["coverage_2sigma"],
            },
            "kalman_replay_diagnostics": {
                "learning_tier": 1,
                "is_full_spatial_ensemble_replay": False,
                "n_spatial_nodes": 1,
                "propagation_steps_executed": int(cand_out["propagation_steps_executed"]),
                "channel_updates_executed": int(cand_out["channel_updates_executed"]),
                "simultaneous_event_groups_count": int(cand_out["simultaneous_event_groups_count"]),
                "event_groups_count": int(cand_out["event_groups_count"]),
                "mean_kalman_gain_baseline": base_out["mean_kalman_gain"],
                "mean_kalman_gain_candidate": cand_out["mean_kalman_gain"],
                "posterior_mean_shift_l2": round(shift_l2, 6),
                "train_warmup_steps": len(train_records),
                "heldout_steps_replayed": len(heldout_records),
            },
        }

    def propose_controlled_update(
        self,
        *,
        current_bma_weights: Mapping[str, float],
        current_q_scale: float = 1.0,
        current_r_scale: float = 1.0,
        prospective_score_receipts: Sequence[Any] = (),
        historical_walkforward_residuals: Sequence[Any] = (),
        min_verified_samples: int = 15,
        max_relative_step: float = 0.15,
        heldout_validation_fraction: float = 0.30,
        plot_qualified: bool = False,
        as_of_time: Optional[str] = None,
        knowledge_cutoff_K: Optional[str] = None,
        previously_used_validation_obs_ids: Sequence[str] = (),
        knkf_blend_weight: float = 0.0,
        candidate_model_executor: Optional[Callable[..., Dict[str, Any]]] = None,
        require_tier3_spatial_qualification: bool = False,
        require_production_grid_qualification: bool = True,
        causal_learning_diagnostic_flag: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Propose, sequentially held-out validate, and cryptographically seal a controlled parameter update."""
        min_samples = max(4, int(min_verified_samples))
        max_step = max(0.01, min(0.50, _require_finite_float(max_relative_step, "max_relative_step")))
        val_frac = max(0.10, min(0.50, _require_finite_float(heldout_validation_fraction, "heldout_validation_fraction")))
        cur_q = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, _require_finite_float(current_q_scale, "current_q_scale")))
        cur_r = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, _require_finite_float(current_r_scale, "current_r_scale")))
        cur_knkf = max(_KNKF_MIN_WEIGHT, min(_KNKF_MAX_WEIGHT, _require_finite_float(knkf_blend_weight, "knkf_blend_weight")))

        raw_diag_flag = (
            causal_learning_diagnostic_flag
            if causal_learning_diagnostic_flag is not None
            else (
                getattr(candidate_model_executor, "causal_learning_diagnostic_flag", None)
                or self.causal_learning_diagnostic_flag
            )
        )
        eff_diag_flag: Optional[str] = (
            str(raw_diag_flag).strip()
            if raw_diag_flag is not None and str(raw_diag_flag).strip()
            else None
        )
        if eff_diag_flag is not None and eff_diag_flag != CAUSAL_LEARNING_DIAGNOSTIC_FLAG_V45:
            raise ValueError(
                f"invalid_causal_learning_diagnostic_flag:{eff_diag_flag!r}:expected={CAUSAL_LEARNING_DIAGNOSTIC_FLAG_V45!r}"
            )
        diag_qr_enabled = (eff_diag_flag == CAUSAL_LEARNING_DIAGNOSTIC_FLAG_V45)

        # Resolve effective bitemporal cutoff if supplied (fail-closed on invalid timestamps)
        cutoff_candidates: List[datetime] = []
        if as_of_time is not None and str(as_of_time).strip():
            dt_t = _parse_utc(as_of_time)
            if dt_t is None:
                raise ValueError(f"Invalid as_of_time UTC timestamp: {as_of_time!r}")
            cutoff_candidates.append(dt_t)
        if knowledge_cutoff_K is not None and str(knowledge_cutoff_K).strip():
            dt_k = _parse_utc(knowledge_cutoff_K)
            if dt_k is None:
                raise ValueError(f"Invalid knowledge_cutoff_K UTC timestamp: {knowledge_cutoff_K!r}")
            cutoff_candidates.append(dt_k)
        eff_cutoff_dt: Optional[datetime] = min(cutoff_candidates) if cutoff_candidates else None

        prev_params = _canonicalize_parameters(current_bma_weights, cur_q, cur_r, cur_knkf)
        prev_hash = _sha256_payload(prev_params)
        rollback_params = copy.deepcopy(prev_params)
        now_iso = datetime.now(timezone.utc).isoformat()

        eff_admission_mode = str(
            getattr(candidate_model_executor, "learning_replay_mode", LEARNING_MODE_CAUSAL_FORECASTING_REPLAY)
            or LEARNING_MODE_CAUSAL_FORECASTING_REPLAY
        ).strip().upper()
        if eff_admission_mode not in VALID_LEARNING_REPLAY_MODES:
            eff_admission_mode = LEARNING_MODE_CAUSAL_FORECASTING_REPLAY

        # 1. Authoritative Learning Dataset Admission Contract (V4-P1-06 / V45-E-04)
        contract = LearningDatasetAdmissionContract(
            effective_cutoff_iso=eff_cutoff_dt.isoformat() if eff_cutoff_dt is not None else None,
            learning_replay_mode=eff_admission_mode,
        )
        eligible, admission_audit = contract.admit_records(
            prospective_score_receipts=prospective_score_receipts,
            historical_walkforward_residuals=historical_walkforward_residuals,
            effective_cutoff_dt=eff_cutoff_dt,
            learning_replay_mode=eff_admission_mode,
        )
        ignored_count = int(admission_audit["rejected_count"])

        # 2. Minimum verified sample floor
        if len(eligible) < min_samples:
            admission_audit["train_event_count"] = 0
            admission_audit["heldout_event_count"] = 0
            admission_audit["event_level_split_enforced"] = True
            manifest_hash = contract.compute_dataset_manifest_hash(eligible)
            block_reasons = (f"insufficient_verified_samples:{len(eligible)}<{min_samples}",)
            receipt = self._build_receipt(
                created_at=now_iso,
                status="WITHHELD_INSUFFICIENT_EVIDENCE",
                execution_mode="WITHHELD_NOT_EXECUTED",
                learning_tier=0,
                parameters_updated=False,
                production_promotion_blocked=True,
                plot_qualified=bool(plot_qualified),
                eligible_sample_count=len(eligible),
                ignored_unverified_count=ignored_count,
                train_sample_count=0,
                heldout_sample_count=0,
                min_verified_samples=min_samples,
                max_relative_step=max_step,
                heldout_validation_fraction=val_frac,
                previous_parameters=prev_params,
                candidate_parameters=copy.deepcopy(prev_params),
                effective_parameters=copy.deepcopy(prev_params),
                rollback_parameters=rollback_params,
                previous_parameter_hash=prev_hash,
                dataset_manifest_hash=manifest_hash,
                validation_observation_ids=[],
                dataset_admission_audit=admission_audit,
                kalman_replay_diagnostics={},
                train_diagnostics={"mean_z2": None},
                heldout_metrics={},
                block_reasons=block_reasons,
            )
            return receipt.to_dict()

        # 3. Event-level strictly chronological train / held-out tail split (V42-P1-05)
        # Co-acquired multi-channel records (e.g. NDVI/NDMI/NDRE from one S2 scene)
        # NEVER split across train_records and heldout_records.
        n_total = len(eligible)
        event_groups = _group_records_into_acquisition_events(eligible)
        n_events = len(event_groups)
        if n_events >= 4:
            n_heldout_events = max(2, min(n_events - 2, int(round(n_events * val_frac))))
            split_event_idx = n_events - n_heldout_events
            train_events = event_groups[:split_event_idx]
            raw_tail_events = event_groups[split_event_idx:]
        elif n_events >= 2:
            n_heldout_events = max(1, min(n_events - 1, int(round(n_events * val_frac))))
            split_event_idx = n_events - n_heldout_events
            train_events = event_groups[:split_event_idx]
            raw_tail_events = event_groups[split_event_idx:]
        else:
            train_events = event_groups
            raw_tail_events = []

        train_records: List[Dict[str, Any]] = [r for ev in train_events for r in ev["records"]]
        raw_tail: List[Dict[str, Any]] = [r for ev in raw_tail_events for r in ev["records"]]

        prior_val_set = {
            str(x).strip()
            for x in (previously_used_validation_obs_ids or ())
            if str(x).strip()
        }
        heldout_records: List[Dict[str, Any]] = []
        excluded_reused_keys: List[str] = []
        for r in raw_tail:
            if r["obs_id"] in prior_val_set or r["canonical_obs_key"] in prior_val_set:
                excluded_reused_keys.append(r["canonical_obs_key"])
            else:
                heldout_records.append(r)

        heldout_events_fresh = _group_records_into_acquisition_events(heldout_records)
        excluded_reused_count = len(excluded_reused_keys)
        admission_audit["excluded_reused_validation_count"] = excluded_reused_count
        admission_audit["train_event_count"] = len(train_events)
        admission_audit["heldout_event_count"] = len(heldout_events_fresh)
        admission_audit["event_level_split_enforced"] = True

        manifest_hash = contract.compute_dataset_manifest_hash(
            eligible,
            train_obs_keys=[r["canonical_obs_key"] for r in train_records],
            heldout_obs_keys=[r["canonical_obs_key"] for r in heldout_records],
            excluded_reused_keys=excluded_reused_keys,
        )
        validation_obs_ids = [r["obs_id"] for r in heldout_records]

        if len(heldout_records) < 2:
            block_reasons_list = [
                f"insufficient_fresh_validation_samples:{len(heldout_records)}<2"
            ]
            if excluded_reused_count > 0:
                block_reasons_list.append(
                    f"validation_reuse_prevented:{excluded_reused_count}_observations_previously_validated"
                )
            receipt = self._build_receipt(
                created_at=now_iso,
                status="WITHHELD_INSUFFICIENT_EVIDENCE",
                execution_mode="WITHHELD_NOT_EXECUTED",
                learning_tier=0,
                parameters_updated=False,
                production_promotion_blocked=True,
                plot_qualified=bool(plot_qualified),
                eligible_sample_count=n_total,
                ignored_unverified_count=ignored_count,
                train_sample_count=len(train_records),
                heldout_sample_count=len(heldout_records),
                min_verified_samples=min_samples,
                max_relative_step=max_step,
                heldout_validation_fraction=val_frac,
                previous_parameters=prev_params,
                candidate_parameters=copy.deepcopy(prev_params),
                effective_parameters=copy.deepcopy(prev_params),
                rollback_parameters=rollback_params,
                previous_parameter_hash=prev_hash,
                dataset_manifest_hash=manifest_hash,
                validation_observation_ids=validation_obs_ids,
                dataset_admission_audit=admission_audit,
                kalman_replay_diagnostics={},
                train_diagnostics={"mean_z2": None},
                heldout_metrics={},
                block_reasons=tuple(block_reasons_list),
            )
            return receipt.to_dict()

        n_train = len(train_records)
        n_heldout = len(heldout_records)

        # 4. Fit bounded Dirichlet-regularized BMA expert weights strictly on train_records
        cur_w = dict(prev_params["bma_weights"])
        cand_w = dict(cur_w)
        bma_updated = False
        experts = sorted(cur_w.keys())
        train_with_experts = [
            r for r in train_records
            if r.get("expert_errors") and all(e in r["expert_errors"] for e in experts)
        ]
        heldout_with_experts = [
            r for r in heldout_records
            if r.get("expert_errors") and all(e in r["expert_errors"] for e in experts)
        ]
        if len(experts) >= 2 and len(train_with_experts) >= 2:
            inv_mse: Dict[str, float] = {}
            for exp in experts:
                mse_e = (
                    sum(float(r["expert_errors"][exp]) ** 2 for r in train_with_experts)
                    / len(train_with_experts)
                )
                inv_mse[exp] = 1.0 / max(1e-6, mse_e)
            inv_total = sum(inv_mse.values())
            emp_w = {exp: inv_mse[exp] / inv_total for exp in experts}

            alpha_prior = 4.0
            n_exp_obs = float(len(train_with_experts))
            reg_w = {
                exp: (n_exp_obs * emp_w[exp] + alpha_prior * cur_w[exp]) / (n_exp_obs + alpha_prior)
                for exp in experts
            }
            min_floor = min(_MIN_EXPERT_WEIGHT, 1.0 / len(experts))
            lower_b = {exp: max(min_floor, cur_w[exp] - max_step) for exp in experts}
            upper_b = {exp: min(1.0, cur_w[exp] + max_step) for exp in experts}
            cand_w = _project_bounded_simplex(reg_w, lower_b, upper_b)
            bma_updated = any(abs(cand_w[e] - cur_w[e]) > 1e-6 for e in experts)

        use_bma_eval = bool(
            len(experts) >= 2
            and len(train_with_experts) == n_train
            and len(heldout_with_experts) == n_heldout
        )

        # 5. Fit bounded EnKF Q/R scales & KNKF residual blend weight strictly on train_records
        knkf_models, cand_knkf, knkf_train_r2 = self._fit_knkf_residual_models(
            train_records,
            bma_weights=cand_w if use_bma_eval else cur_w,
            use_bma_for_mean=use_bma_eval,
            cur_knkf=cur_knkf,
            max_step=max_step,
        )

        ref_dt_train = self._compute_channel_ref_dt_days(train_records)
        base_train_replay = self._run_single_sequential_filter(
            train_records=train_records,
            heldout_records=[],
            bma_weights=prev_params["bma_weights"],
            q_scale=cur_q,
            r_scale=cur_r,
            knkf_blend_weight=cur_knkf,
            knkf_models=knkf_models,
            ref_dt_by_channel=ref_dt_train,
            use_bma_for_mean=use_bma_eval,
        )
        mean_z2 = float(base_train_replay["train_mean_z2"])

        if diag_qr_enabled:
            if mean_z2 > 1.25:
                q_mult = min(1.0 + max_step, math.sqrt(mean_z2))
                r_mult = min(1.0 + max_step, 1.0 + 0.5 * (q_mult - 1.0))
            elif mean_z2 < 0.75:
                q_mult = max(1.0 - max_step, math.sqrt(max(0.05, mean_z2)))
                r_mult = max(1.0 - max_step, 1.0 + 0.5 * (q_mult - 1.0))
            else:
                q_mult = 1.0
                r_mult = 1.0
        else:
            q_mult = 1.0
            r_mult = 1.0

        cand_q = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, cur_q * q_mult))
        cand_r = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, cur_r * r_mult))
        cand_params = _canonicalize_parameters(cand_w, cand_q, cand_r, cand_knkf)

        # 6. Genuine Out-of-Sample Candidate Execution (4-Tier Learning Architecture, V4.3-D / V4.4-E)
        #    Tier 1: Reduced-order scalar Kalman/KNKF+BMA replay (candidate_model_executor=None)
        #    Tier 2: Single-node parcel coupled 13-state screening (ASMAECandidateModelExecutor)
        #    Tier 3: Multi-node spatial screening replay (ASMAESpatialCandidateModelExecutor)
        #    Tier 4: Production parcel-grid spatial replay (ASMAEProductionGridCandidateModelExecutor)
        if candidate_model_executor is not None:
            base_p_copy = copy.deepcopy(prev_params)
            cand_p_copy = copy.deepcopy(cand_params)
            if isinstance(candidate_model_executor, ASMAECandidateModelExecutor):
                replay_out = candidate_model_executor(
                    train_records=train_records,
                    heldout_records=heldout_records,
                    baseline_params=base_p_copy,
                    candidate_params=cand_p_copy,
                )
            else:
                try:
                    sig_params = inspect.signature(candidate_model_executor).parameters
                except (TypeError, ValueError):
                    sig_params = {}
                if "baseline_params" in sig_params and "baseline_parameters" not in sig_params:
                    replay_out = candidate_model_executor(
                        train_records=train_records,
                        heldout_records=heldout_records,
                        baseline_params=base_p_copy,
                        candidate_params=cand_p_copy,
                    )
                else:
                    replay_out = candidate_model_executor(
                        train_records=train_records,
                        heldout_records=heldout_records,
                        baseline_parameters=base_p_copy,
                        candidate_parameters=cand_p_copy,
                    )

            base_eval = dict(replay_out.get("baseline_eval") or replay_out["baseline"])
            cand_eval = dict(replay_out.get("candidate_eval") or replay_out["candidate"])
            kalman_diag = dict(replay_out.get("kalman_replay_diagnostics") or {})

            if isinstance(candidate_model_executor, ASMAEProductionGridCandidateModelExecutor):
                execution_mode = (
                    str(replay_out.get("execution_mode") or "").strip()
                    or ASMAEProductionGridCandidateModelExecutor.EXECUTION_MODE
                )
                learning_tier = 4
                replay_mode_exec = str(
                    kalman_diag.get("learning_replay_mode")
                    or replay_out.get("learning_replay_mode")
                    or candidate_model_executor.learning_replay_mode
                ).strip().upper()
                is_causal_exec = bool(
                    kalman_diag.get(
                        "is_causal_forecasting_replay",
                        replay_mode_exec == LEARNING_MODE_CAUSAL_FORECASTING_REPLAY,
                    )
                )
                kalman_diag["learning_tier"] = 4
                kalman_diag["learning_replay_mode"] = replay_mode_exec
                kalman_diag["is_causal_forecasting_replay"] = is_causal_exec
                kalman_diag.setdefault("bitemporal_knowledge_causality_enforced", is_causal_exec)
                kalman_diag["is_full_spatial_ensemble_replay"] = True
                kalman_diag["is_production_grid_replay"] = True
                kalman_diag["screening_only"] = False
                kalman_diag["can_qualify_production_spatial_promotion"] = bool(
                    is_causal_exec and kalman_diag.get("bitemporal_knowledge_causality_enforced", False)
                )
                kalman_diag.setdefault("n_spatial_nodes", candidate_model_executor.modeled_spatial_cells)
            elif isinstance(candidate_model_executor, ASMAESpatialCandidateModelExecutor):
                execution_mode = (
                    str(replay_out.get("execution_mode") or "").strip()
                    or ASMAESpatialCandidateModelExecutor.EXECUTION_MODE
                )
                learning_tier = 3
                replay_mode_exec = str(
                    kalman_diag.get("learning_replay_mode")
                    or replay_out.get("learning_replay_mode")
                    or candidate_model_executor.learning_replay_mode
                ).strip().upper()
                is_causal_exec = bool(
                    kalman_diag.get(
                        "is_causal_forecasting_replay",
                        replay_mode_exec == LEARNING_MODE_CAUSAL_FORECASTING_REPLAY,
                    )
                )
                kalman_diag["learning_tier"] = 3
                kalman_diag["learning_replay_mode"] = replay_mode_exec
                kalman_diag["is_causal_forecasting_replay"] = is_causal_exec
                kalman_diag.setdefault("bitemporal_knowledge_causality_enforced", is_causal_exec)
                kalman_diag["is_full_spatial_ensemble_replay"] = True
                kalman_diag["is_production_grid_replay"] = False
                kalman_diag["screening_only"] = True
                kalman_diag["can_qualify_production_spatial_promotion"] = False
                kalman_diag.setdefault("n_spatial_nodes", len(candidate_model_executor.node_ids))
            elif isinstance(candidate_model_executor, ASMAECandidateModelExecutor):
                execution_mode = (
                    str(replay_out.get("execution_mode") or "").strip()
                    or ASMAECandidateModelExecutor.EXECUTION_MODE
                )
                learning_tier = 2
                replay_mode_exec = str(
                    kalman_diag.get("learning_replay_mode")
                    or replay_out.get("learning_replay_mode")
                    or candidate_model_executor.learning_replay_mode
                ).strip().upper()
                is_causal_exec = bool(
                    kalman_diag.get(
                        "is_causal_forecasting_replay",
                        replay_mode_exec == LEARNING_MODE_CAUSAL_FORECASTING_REPLAY,
                    )
                )
                kalman_diag["learning_tier"] = 2
                kalman_diag["learning_replay_mode"] = replay_mode_exec
                kalman_diag["is_causal_forecasting_replay"] = is_causal_exec
                kalman_diag.setdefault("bitemporal_knowledge_causality_enforced", is_causal_exec)
                kalman_diag["is_full_spatial_ensemble_replay"] = False
                kalman_diag["is_production_grid_replay"] = False
                kalman_diag["screening_only"] = True
                kalman_diag["can_qualify_production_spatial_promotion"] = False
                kalman_diag.setdefault("n_spatial_nodes", 1)
            else:
                raw_mode = str(replay_out.get("execution_mode") or "").strip()
                reported_tier = replay_out.get("learning_tier")
                if reported_tier is None:
                    reported_tier = kalman_diag.get("learning_tier")
                replay_mode_exec = str(
                    kalman_diag.get("learning_replay_mode")
                    or replay_out.get("learning_replay_mode")
                    or getattr(candidate_model_executor, "learning_replay_mode", LEARNING_MODE_CAUSAL_FORECASTING_REPLAY)
                ).strip().upper()
                is_causal_exec = bool(
                    kalman_diag.get(
                        "is_causal_forecasting_replay",
                        replay_out.get(
                            "is_causal_forecasting_replay",
                            replay_mode_exec == LEARNING_MODE_CAUSAL_FORECASTING_REPLAY,
                        ),
                    )
                )
                kalman_diag["learning_replay_mode"] = replay_mode_exec
                kalman_diag["is_causal_forecasting_replay"] = is_causal_exec
                kalman_diag.setdefault(
                    "bitemporal_knowledge_causality_enforced",
                    bool(replay_out.get("bitemporal_knowledge_causality_enforced", is_causal_exec)),
                )
                is_tier4_ext = bool(
                    reported_tier == 4
                    or replay_out.get("is_production_grid_replay") is True
                    or kalman_diag.get("is_production_grid_replay") is True
                    or raw_mode == ASMAEProductionGridCandidateModelExecutor.EXECUTION_MODE
                )
                is_tier3_ext = bool(
                    not is_tier4_ext
                    and (
                        reported_tier == 3
                        or kalman_diag.get("is_full_spatial_ensemble_replay") is True
                        or raw_mode == ASMAESpatialCandidateModelExecutor.EXECUTION_MODE
                    )
                )
                if is_tier4_ext:
                    learning_tier = 4
                    execution_mode = raw_mode or ASMAEProductionGridCandidateModelExecutor.EXECUTION_MODE
                    kalman_diag["learning_tier"] = 4
                    kalman_diag["is_full_spatial_ensemble_replay"] = True
                    kalman_diag["is_production_grid_replay"] = True
                    kalman_diag["screening_only"] = False
                    kalman_diag["can_qualify_production_spatial_promotion"] = bool(
                        is_causal_exec
                        and kalman_diag.get("bitemporal_knowledge_causality_enforced", False)
                        and replay_out.get(
                            "can_qualify_production_spatial_promotion",
                            kalman_diag.get("can_qualify_production_spatial_promotion", True),
                        )
                    )
                elif is_tier3_ext:
                    learning_tier = 3
                    execution_mode = raw_mode or ASMAESpatialCandidateModelExecutor.EXECUTION_MODE
                    kalman_diag["learning_tier"] = 3
                    kalman_diag["is_full_spatial_ensemble_replay"] = True
                    kalman_diag["is_production_grid_replay"] = False
                    kalman_diag["screening_only"] = True
                    kalman_diag["can_qualify_production_spatial_promotion"] = False
                else:
                    learning_tier = int(reported_tier) if reported_tier in (1, 2) else 2
                    execution_mode = raw_mode or "EXTERNAL_FULL_RECONSTRUCTOR_REPLAY"
                    kalman_diag["learning_tier"] = learning_tier
                    kalman_diag["is_full_spatial_ensemble_replay"] = False
                    kalman_diag["is_production_grid_replay"] = False
                    kalman_diag["screening_only"] = True
                    kalman_diag["can_qualify_production_spatial_promotion"] = False

            kalman_diag.setdefault("mean_kalman_gain_baseline", None)
            kalman_diag.setdefault("mean_kalman_gain_candidate", None)
            kalman_diag.setdefault("posterior_mean_shift_l2", None)
            kalman_diag.setdefault("train_warmup_steps", n_train)
            kalman_diag.setdefault("heldout_steps_replayed", n_heldout)
        else:
            learning_tier = 1
            execution_mode = "REDUCED_ORDER_SCALAR_KALMAN_BMA_REPLAY"
            replay_out = self._run_sequential_enkf_knkf_bma_replay(
                train_records=train_records,
                heldout_records=heldout_records,
                baseline_parameters=prev_params,
                candidate_parameters=cand_params,
                knkf_models=knkf_models,
                use_bma_for_mean=use_bma_eval,
            )
            base_eval = replay_out["baseline"]
            cand_eval = replay_out["candidate"]
            kalman_diag = dict(replay_out["kalman_replay_diagnostics"])
            kalman_diag["learning_tier"] = 1
            kalman_diag["learning_replay_mode"] = LEARNING_MODE_CAUSAL_FORECASTING_REPLAY
            kalman_diag["is_causal_forecasting_replay"] = True
            kalman_diag["bitemporal_knowledge_causality_enforced"] = True
            kalman_diag["is_full_spatial_ensemble_replay"] = False
            kalman_diag["is_production_grid_replay"] = False
            kalman_diag["screening_only"] = True
            kalman_diag["can_qualify_production_spatial_promotion"] = False
            kalman_diag.setdefault("n_spatial_nodes", 1)

        heldout_metrics = {
            "baseline_crps": round(float(base_eval["crps"]), 6),
            "candidate_crps": round(float(cand_eval["crps"]), 6),
            "crps_improvement": round(float(base_eval["crps"]) - float(cand_eval["crps"]), 6),
            "baseline_rmse": round(float(base_eval["rmse"]), 6),
            "candidate_rmse": round(float(cand_eval["rmse"]), 6),
            "baseline_coverage_1sigma": round(float(base_eval["coverage_1sigma"]), 4),
            "candidate_coverage_1sigma": round(float(cand_eval["coverage_1sigma"]), 4),
            "baseline_coverage_2sigma": round(float(base_eval["coverage_2sigma"]), 4),
            "candidate_coverage_2sigma": round(float(cand_eval["coverage_2sigma"]), 4),
        }

        kalman_diag.setdefault("causal_learning_diagnostic_flag", eff_diag_flag)
        kalman_diag.setdefault("production_filter_equivalence_preserved", not diag_qr_enabled)

        train_diagnostics = {
            "mean_z2": round(mean_z2, 6),
            "q_scale_multiplier": round(cand_params["q_scale"] / cur_q, 6),
            "r_scale_multiplier": round(cand_params["r_scale"] / cur_r, 6),
            "knkf_blend_weight_delta": round(cand_params["knkf_blend_weight"] - cur_knkf, 6),
            "knkf_residual_r2_train": knkf_train_r2,
            "bma_weights_adjusted": bma_updated,
            "causal_learning_diagnostic_flag": eff_diag_flag,
            "diagnostic_qr_adaptation_enabled": diag_qr_enabled,
            "production_filter_equivalence_preserved": not diag_qr_enabled,
        }

        # 7. Mandatory Held-Out Improvement, Calibration & Tier-3 Spatial Qualification Gate
        gate_failures: List[str] = []
        if heldout_metrics["candidate_crps"] >= heldout_metrics["baseline_crps"]:
            gate_failures.append(
                f"heldout_crps_not_improved:{heldout_metrics['candidate_crps']}>={heldout_metrics['baseline_crps']}"
            )
        if heldout_metrics["candidate_rmse"] > heldout_metrics["baseline_rmse"] + 1e-6:
            gate_failures.append(
                f"heldout_rmse_degraded:{heldout_metrics['candidate_rmse']}>{heldout_metrics['baseline_rmse']}"
            )
        if not (0.50 <= heldout_metrics["candidate_coverage_1sigma"] <= 0.90):
            gate_failures.append(
                f"heldout_coverage_1sigma_outside_0.50_0.90:{heldout_metrics['candidate_coverage_1sigma']}"
            )
        if heldout_metrics["candidate_coverage_2sigma"] < 0.80:
            gate_failures.append(
                f"heldout_coverage_2sigma_below_0.80:{heldout_metrics['candidate_coverage_2sigma']}"
            )

        eff_replay_mode = str(
            kalman_diag.get("learning_replay_mode") or LEARNING_MODE_CAUSAL_FORECASTING_REPLAY
        ).strip().upper()
        retrospective_blocked = bool(
            eff_replay_mode == LEARNING_MODE_RETROSPECTIVE_RECONSTRUCTION
            or not bool(kalman_diag.get("is_causal_forecasting_replay", True))
            or not bool(kalman_diag.get("bitemporal_knowledge_causality_enforced", True))
        )
        ch_updates = kalman_diag.get("channel_updates_executed")
        prop_steps = kalman_diag.get("propagation_steps_executed")
        simul_groups = int(kalman_diag.get("simultaneous_event_groups_count") or 0)
        zero_dt_ok = not (
            simul_groups > 0
            and ch_updates is not None
            and prop_steps is not None
            and int(prop_steps) >= int(ch_updates)
        )

        tier3_blocked = bool(
            require_tier3_spatial_qualification
            and (learning_tier < 3 or not bool(kalman_diag.get("is_full_spatial_ensemble_replay")))
        )
        tier4_blocked = bool(
            require_production_grid_qualification
            and (
                learning_tier < 4
                or not bool(kalman_diag.get("is_production_grid_replay"))
                or not bool(kalman_diag.get("can_qualify_production_spatial_promotion"))
                or retrospective_blocked
                or not zero_dt_ok
            )
        )

        if gate_failures:
            status = "REJECTED_NO_OUT_OF_SAMPLE_GAIN"
            parameters_updated = False
            production_promotion_blocked = True
            effective_params = copy.deepcopy(prev_params)
            if retrospective_blocked:
                block_reasons = ("retrospective_reconstruction_mode_cannot_promote", *gate_failures)
            else:
                block_reasons = tuple(gate_failures)
        elif retrospective_blocked:
            status = "CANDIDATE_SHADOW_ONLY"
            parameters_updated = True
            production_promotion_blocked = True
            effective_params = copy.deepcopy(cand_params)
            reasons_retro: List[str] = ["retrospective_reconstruction_mode_cannot_promote"]
            if tier4_blocked:
                reasons_retro.append("tier4_production_grid_qualification_required")
            if tier3_blocked:
                reasons_retro.append("tier3_spatial_qualification_required")
            if not bool(plot_qualified):
                reasons_retro.append("plot_not_qualified_production_promotion_blocked")
            block_reasons = tuple(reasons_retro)
        elif tier4_blocked or tier3_blocked:
            status = "CANDIDATE_SHADOW_ONLY"
            parameters_updated = True
            production_promotion_blocked = True
            effective_params = copy.deepcopy(cand_params)
            reasons_tier: List[str] = []
            if tier4_blocked:
                reasons_tier.append("tier4_production_grid_qualification_required")
            if tier3_blocked:
                reasons_tier.append("tier3_spatial_qualification_required")
            if not bool(plot_qualified):
                reasons_tier.append("plot_not_qualified_production_promotion_blocked")
            block_reasons = tuple(reasons_tier)
        elif not bool(plot_qualified):
            status = "CANDIDATE_SHADOW_ONLY"
            parameters_updated = True
            production_promotion_blocked = True
            effective_params = copy.deepcopy(cand_params)
            block_reasons = ("plot_not_qualified_production_promotion_blocked",)
        else:
            status = "APPROVED_DIAGNOSTIC_CANDIDATE"
            parameters_updated = True
            production_promotion_blocked = False
            effective_params = copy.deepcopy(cand_params)
            block_reasons = ()

        receipt = self._build_receipt(
            created_at=now_iso,
            status=status,
            execution_mode=execution_mode,
            learning_tier=learning_tier,
            parameters_updated=parameters_updated,
            production_promotion_blocked=production_promotion_blocked,
            plot_qualified=bool(plot_qualified),
            eligible_sample_count=n_total,
            ignored_unverified_count=ignored_count,
            train_sample_count=n_train,
            heldout_sample_count=n_heldout,
            min_verified_samples=min_samples,
            max_relative_step=max_step,
            heldout_validation_fraction=val_frac,
            previous_parameters=prev_params,
            candidate_parameters=cand_params,
            effective_parameters=effective_params,
            rollback_parameters=rollback_params,
            previous_parameter_hash=prev_hash,
            dataset_manifest_hash=manifest_hash,
            validation_observation_ids=validation_obs_ids,
            dataset_admission_audit=admission_audit,
            kalman_replay_diagnostics=kalman_diag,
            train_diagnostics=train_diagnostics,
            heldout_metrics=heldout_metrics,
            block_reasons=block_reasons,
        )
        return receipt.to_dict()

    @staticmethod
    def _build_receipt(
        *,
        created_at: str,
        status: str,
        execution_mode: str,
        learning_tier: int = 0,
        parameters_updated: bool,
        production_promotion_blocked: bool,
        plot_qualified: bool,
        eligible_sample_count: int,
        ignored_unverified_count: int,
        train_sample_count: int,
        heldout_sample_count: int,
        min_verified_samples: int,
        max_relative_step: float,
        heldout_validation_fraction: float,
        previous_parameters: Dict[str, Any],
        candidate_parameters: Dict[str, Any],
        effective_parameters: Dict[str, Any],
        rollback_parameters: Dict[str, Any],
        previous_parameter_hash: str,
        dataset_manifest_hash: str,
        validation_observation_ids: List[str],
        dataset_admission_audit: Dict[str, Any],
        kalman_replay_diagnostics: Dict[str, Any],
        train_diagnostics: Dict[str, Any],
        heldout_metrics: Dict[str, Any],
        block_reasons: Tuple[str, ...],
    ) -> LearningProposalReceipt:
        cand_hash = _sha256_payload(candidate_parameters)
        prop_seed = {
            "created_at": created_at,
            "status": status,
            "execution_mode": execution_mode,
            "learning_tier": int(learning_tier),
            "previous_parameter_hash": previous_parameter_hash,
            "candidate_parameter_hash": cand_hash,
            "dataset_manifest_hash": dataset_manifest_hash,
            "eligible_sample_count": eligible_sample_count,
        }
        proposal_id = f"learn_{_sha256_payload(prop_seed)[:16]}"
        promo_blocked_reason = (
            block_reasons[0]
            if (production_promotion_blocked and block_reasons)
            else None
        )
        approved_flag = bool(
            status == "APPROVED_DIAGNOSTIC_CANDIDATE" and not bool(production_promotion_blocked)
        )
        body = {
            "contract_version": CONTRACT_VERSION,
            "proposal_id": proposal_id,
            "created_at": created_at,
            "status": status,
            "execution_mode": execution_mode,
            "learning_tier": int(learning_tier),
            "promotion_blocked_reason": promo_blocked_reason,
            "approved": approved_flag,
            "parameters_updated": bool(parameters_updated),
            "production_promotion_blocked": bool(production_promotion_blocked),
            "plot_qualified": bool(plot_qualified),
            "eligible_sample_count": int(eligible_sample_count),
            "ignored_unverified_count": int(ignored_unverified_count),
            "train_sample_count": int(train_sample_count),
            "heldout_sample_count": int(heldout_sample_count),
            "min_verified_samples": int(min_verified_samples),
            "max_relative_step": float(max_relative_step),
            "heldout_validation_fraction": float(heldout_validation_fraction),
            "previous_parameters": previous_parameters,
            "candidate_parameters": candidate_parameters,
            "effective_parameters": effective_parameters,
            "rollback_parameters": rollback_parameters,
            "previous_parameter_hash": previous_parameter_hash,
            "candidate_parameter_hash": cand_hash,
            "dataset_manifest_hash": dataset_manifest_hash,
            "validation_observation_ids": list(validation_observation_ids),
            "dataset_admission_audit": dataset_admission_audit,
            "kalman_replay_diagnostics": kalman_replay_diagnostics,
            "train_diagnostics": train_diagnostics,
            "heldout_metrics": heldout_metrics,
            "block_reasons": list(block_reasons),
        }
        rec_sha = _sha256_payload(body)
        return LearningProposalReceipt(
            contract_version=CONTRACT_VERSION,
            proposal_id=proposal_id,
            created_at=created_at,
            status=status,
            execution_mode=execution_mode,
            learning_tier=int(learning_tier),
            promotion_blocked_reason=promo_blocked_reason,
            approved=approved_flag,
            parameters_updated=bool(parameters_updated),
            production_promotion_blocked=bool(production_promotion_blocked),
            plot_qualified=bool(plot_qualified),
            eligible_sample_count=int(eligible_sample_count),
            ignored_unverified_count=int(ignored_unverified_count),
            train_sample_count=int(train_sample_count),
            heldout_sample_count=int(heldout_sample_count),
            min_verified_samples=int(min_verified_samples),
            max_relative_step=float(max_relative_step),
            heldout_validation_fraction=float(heldout_validation_fraction),
            previous_parameters=previous_parameters,
            candidate_parameters=candidate_parameters,
            effective_parameters=effective_parameters,
            rollback_parameters=rollback_parameters,
            previous_parameter_hash=previous_parameter_hash,
            candidate_parameter_hash=cand_hash,
            dataset_manifest_hash=dataset_manifest_hash,
            validation_observation_ids=list(validation_observation_ids),
            dataset_admission_audit=dataset_admission_audit,
            kalman_replay_diagnostics=kalman_replay_diagnostics,
            train_diagnostics=train_diagnostics,
            heldout_metrics=heldout_metrics,
            block_reasons=block_reasons,
            receipt_sha256=rec_sha,
        )


ControlledModelLearningEngine = ControlledScientificLearner


__all__ = [
    "ASMAECandidateModelExecutor",
    "ASMAEProductionGridCandidateModelExecutor",
    "ASMAESpatialCandidateModelExecutor",
    "CAUSAL_LEARNING_DIAGNOSTIC_FLAG_V45",
    "CONTRACT_VERSION",
    "ControlledModelLearningEngine",
    "ControlledScientificLearner",
    "LEARNING_MODE_CAUSAL_FORECASTING_REPLAY",
    "LEARNING_MODE_RETROSPECTIVE_RECONSTRUCTION",
    "LearningDatasetAdmissionContract",
    "LearningProposalReceipt",
    "VALID_LEARNING_REPLAY_MODES",
    "verify_rollback",
]

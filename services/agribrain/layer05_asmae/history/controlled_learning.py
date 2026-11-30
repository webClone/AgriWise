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
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from services.agribrain.layer05_asmae.assimilation.filter import (
    _forecast_step_array,
    clamp_ensemble,
    initialize_ensemble,
)
from services.agribrain.layer05_asmae.bma.physics_experts import _water_balance as _bma_water_balance_expert
from services.agribrain.layer05_asmae.config import (
    IDX_BARE_SOIL,
    IDX_CANOPY_WATER,
    IDX_LAI,
    IDX_PHENOLOGY,
    IDX_ROOT_ZONE_WATER,
    IDX_STRESS_MEMORY,
    IDX_VIGOR,
    N_STATES,
    STATE_BOUNDS,
    STATE_NAMES,
)
from services.agribrain.layer05_asmae.observation.index_state_mapping import INDEX_STATE_REGISTRY
from services.agribrain.layer05_asmae.observation.observation_noise import compute_observation_noise
from services.agribrain.layer05_asmae.observation.s1_sar_model import predict_sar_observation
from services.agribrain.layer05_asmae.observation.s2_forward_model import predict_observation

CONTRACT_VERSION = "asmae_controlled_learning_v4"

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


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)


def _sha256_payload(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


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
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Apply strict fail-closed admission & canonical realized-observation deduplication."""
        admitted_raw: List[Dict[str, Any]] = []
        rejected_by_reason: Dict[str, int] = {}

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
            obs_comm_dt = _parse_utc(rec.get("obs_committed_at"))
            scored_dt = _parse_utc(rec.get("scored_at"))
            if eff_cutoff_ts is not None:
                if observed_dt is None or obs_comm_dt is None or scored_dt is None:
                    _reject("prospective_missing_bitemporal_timestamps")
                    continue
                if (
                    observed_dt.timestamp() > eff_cutoff_ts
                    or obs_comm_dt.timestamp() > eff_cutoff_ts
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
            if eff_cutoff_ts is not None:
                if ts_dt is None or ts_dt.timestamp() > eff_cutoff_ts:
                    _reject("historical_after_cutoff_or_missing_timestamp")
                    continue
                for comm_key in ("obs_committed_at", "committed_at"):
                    if rec.get(comm_key) is not None and str(rec.get(comm_key)).strip():
                        c_dt = _parse_utc(rec.get(comm_key))
                        if c_dt is None or c_dt.timestamp() > eff_cutoff_ts:
                            _reject("historical_committed_after_cutoff")
                            break
                else:
                    pass
                # If inner break triggered, continue outer loop
                if any(
                    rec.get(k) is not None
                    and str(rec.get(k)).strip()
                    and ((_parse_utc(rec.get(k)) is None) or (_parse_utc(rec.get(k)).timestamp() > eff_cutoff_ts))
                    for k in ("obs_committed_at", "committed_at")
                ):
                    continue

            lead_days = _finite_float(
                rec.get("actual_lead_days")
                if rec.get("actual_lead_days") is not None
                else rec.get("horizon_days")
            )
            obs_sigma = _finite_float(rec.get("obs_sigma"))
            exp_errs = self._extract_expert_errors(rec, y_obs=y_obs)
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
            "raw_prospective_count": len(prospective_list),
            "raw_historical_count": len(hist_list),
            "admitted_before_dedup_count": admitted_before_dedup,
            "deduplicated_observation_count": dedup_dropped,
            "eligible_sample_count": len(deduped),
            "rejected_count": rejected_total,
            "rejected_by_reason": dict(sorted(rejected_by_reason.items())),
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
    previous_parameters: Dict[str, Any]
    candidate_parameters: Dict[str, Any]
    effective_parameters: Dict[str, Any]
    rollback_parameters: Dict[str, Any]
    previous_parameter_hash: str
    candidate_parameter_hash: str
    dataset_manifest_hash: str
    validation_observation_ids: List[str]
    dataset_admission_audit: Dict[str, Any]
    kalman_replay_diagnostics: Dict[str, Any]
    train_diagnostics: Dict[str, Any]
    heldout_metrics: Dict[str, Any]
    block_reasons: Tuple[str, ...]
    receipt_sha256: str
    learning_tier: int = 0

    def body_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["block_reasons"] = list(self.block_reasons)
        d["validation_observation_ids"] = list(self.validation_observation_ids)
        d.pop("receipt_sha256", None)
        return d

    def to_dict(self) -> Dict[str, Any]:
        d = self.body_dict()
        d["receipt_sha256"] = self.receipt_sha256
        return d

    def verify_integrity(self) -> bool:
        expected_prev = _sha256_payload(self.previous_parameters)
        expected_cand = _sha256_payload(self.candidate_parameters)
        expected_rb = _sha256_payload(self.rollback_parameters)
        expected_rec = _sha256_payload(self.body_dict())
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
    ) -> None:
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
        self._last_causal_init_mode: str = "uninformative_physical_prior_no_prior_step"
        self._last_init_source_ts: Optional[str] = None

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
        max_days: int = 15,
        *,
        knowledge_cutoff_dt: Optional[datetime] = None,
    ) -> List[Tuple[str, Dict[str, Any]]]:
        """Select weather forcing rows strictly causally available at ``knowledge_cutoff_dt`` (V42-P1-04).

        Every candidate weather row MUST have ``day <= eff_k.date()`` AND an explicit,
        parseable ``available_at`` (or ``known_from``) timestamp ``<= eff_k``. Missing,
        unparseable, or post-cutoff availability metadata fails closed and is excluded.
        """
        self._last_weather_excluded_count = 0
        if not self.daily_weather or end_dt is None:
            return []
        eff_k_raw = knowledge_cutoff_dt if knowledge_cutoff_dt is not None else end_dt
        eff_k = _parse_utc(eff_k_raw)
        if eff_k is None:
            return []
        eff_k_day = eff_k.date()

        end_day = end_dt.date()
        if start_dt is not None and end_dt > start_dt:
            start_day = start_dt.date()
        else:
            start_day = end_day - timedelta(days=5)
        span = max(1, (end_day - start_day).days)
        if span > max_days:
            start_day = end_day - timedelta(days=max_days)

        rows: List[Tuple[str, Dict[str, Any]]] = []
        excluded = 0
        cursor = start_day
        while cursor <= end_day:
            day_iso = cursor.isoformat()
            raw = self.daily_weather.get(day_iso)
            if isinstance(raw, Mapping):
                if cursor > eff_k_day:
                    excluded += 1
                    cursor += timedelta(days=1)
                    continue
                avail_raw = (
                    raw.get("available_at")
                    if raw.get("available_at") is not None
                    else raw.get("known_from")
                )
                avail_dt = _parse_utc(avail_raw)
                if avail_dt is None or avail_dt > eff_k:
                    excluded += 1
                    cursor += timedelta(days=1)
                    continue
                rows.append((day_iso, self._normalize_weather_row(raw)))
            cursor += timedelta(days=1)

        self._last_weather_excluded_count = excluded
        return rows

    def _select_strictly_prior_trajectory_init(
        self,
        first_ts: Optional[float],
    ) -> Tuple[Optional[Dict[str, Dict[str, float]]], str, Optional[str], Optional[float]]:
        """Select a strictly causal prior checkpoint (``st_ts < first_ts`` and ``committed_ts <= first_ts``).

        Never falls back to ``self.trajectory[0]`` if no strictly prior step exists (V42-P1-04).
        """
        if not self.trajectory or first_ts is None or first_ts <= 0.0:
            self._last_causal_init_mode = "uninformative_physical_prior_no_prior_step"
            self._last_init_source_ts = None
            return None, self._last_causal_init_mode, None, None

        prior_steps: List[Tuple[float, str, Dict[str, Any]]] = []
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
            if "committed_at" in step and step.get("committed_at") is not None:
                comm_dt = _parse_utc(step.get("committed_at"))
                if comm_dt is None or comm_dt.timestamp() > first_ts:
                    continue
            prior_steps.append((st_ts, st_dt.isoformat() if st_dt is not None else "", step))

        if not prior_steps:
            self._last_causal_init_mode = "uninformative_physical_prior_no_prior_step"
            self._last_init_source_ts = None
            return None, self._last_causal_init_mode, None, None

        prior_steps.sort(key=lambda item: item[0])
        chosen_ts, chosen_iso, chosen = prior_steps[-1]
        means_map = chosen.get("posterior_state_means") or chosen.get("prior_state_means") or {}
        stds_map = chosen.get("posterior_state_stds") or chosen.get("prior_state_stds") or {}
        if not isinstance(means_map, Mapping) or not means_map:
            self._last_causal_init_mode = "uninformative_physical_prior_no_prior_step"
            self._last_init_source_ts = None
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
            self._last_causal_init_mode = "uninformative_physical_prior_no_prior_step"
            self._last_init_source_ts = None
            return None, self._last_causal_init_mode, None, None

        self._last_causal_init_mode = "strictly_prior_causal_checkpoint"
        self._last_init_source_ts = chosen_iso or datetime.fromtimestamp(chosen_ts, tz=timezone.utc).isoformat()
        return init_post, self._last_causal_init_mode, self._last_init_source_ts, chosen_ts

    def _initial_posterior_from_trajectory(
        self,
        first_ts: Optional[float],
    ) -> Optional[Dict[str, Dict[str, float]]]:
        init_post, _, _, _ = self._select_strictly_prior_trajectory_init(first_ts)
        return init_post

    @staticmethod
    def _forward_predict_channel(channel: str, state_vec: Sequence[float]) -> float:
        ch = str(channel or "ndvi").strip().lower()
        state_list = [float(v) for v in state_vec]
        mapping = INDEX_STATE_REGISTRY.get(ch)
        pred: Optional[float] = None
        if ch.startswith("sar_") or (mapping is not None and mapping.sensor == "S1"):
            pred = predict_sar_observation(ch, state_list)
        else:
            pred = predict_observation(ch, state_list)
        if pred is None or not math.isfinite(float(pred)):
            # Physical fallback: canopy vigor / water proxy if channel is custom
            if "water" in ch or "ndmi" in ch or "moisture" in ch:
                return float(state_list[IDX_CANOPY_WATER])
            return float(state_list[IDX_VIGOR])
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
        """Propagate the 13-state ensemble using ASMAE's coupled physics & scale process noise Q by q_scale."""
        if dt_days <= 0.0:
            return ensemble
        var_prev = np.var(ensemble, axis=1, ddof=1, keepdims=True)
        eff_wx = (
            list(wx_rows)
            if wx_rows is not None
            else self._weather_window_for_interval(
                prev_dt,
                cur_dt,
                max_days=15,
                knowledge_cutoff_dt=knowledge_cutoff_dt or cur_dt,
            )
        )
        eff_mgmt = list(management_events or ())
        work = np.array(ensemble, dtype=np.float64, copy=True)
        if eff_wx:
            step_dt = max(0.25, dt_days / float(len(eff_wx)))
            for idx_w, (day_iso, wx_day) in enumerate(eff_wx):
                day_mgmt = eff_mgmt if idx_w == len(eff_wx) - 1 else []
                work = _forecast_step_array(
                    work,
                    priors={},
                    crop_context=self.crop_context,
                    rng=rng,
                    scenes=[],
                    weather_day=wx_day,
                    soil_context=self.soil_context,
                    management_events=day_mgmt,
                    process_day=day_iso,
                    delta_days=step_dt,
                )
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
                process_day=cur_dt.date().isoformat() if cur_dt is not None else None,
                delta_days=dt_days,
            )

        prop_mean = np.mean(work, axis=1, keepdims=True)
        prop_anom = work - prop_mean
        var_prop = np.var(work, axis=1, ddof=1, keepdims=True)

        # Scale the step's process-noise variance contribution by q_scale (Q_eff = q_scale * Q_base)
        damp = 0.85 ** max(0.25, min(30.0, dt_days))
        q_base_var = np.maximum(1e-10, var_prop - damp * var_prev)
        var_target = damp * var_prev + max(0.1, float(q_scale)) * q_base_var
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
        y_enkf_mean: float,
        rec: Mapping[str, Any],
        bma_weights: Mapping[str, float],
        wx_rows: Sequence[Tuple[str, Dict[str, Any]]],
        recent_ndvi: Sequence[float],
        bma_node_ids: Optional[Sequence[str]] = None,
        bma_node_weights: Optional[np.ndarray] = None,
    ) -> Tuple[float, List[str]]:
        """Combine coupled 13-state EnKF prior with BMA physics experts & reported specialist weights."""
        y_obs = float(rec["y_obs"])
        used_experts: List[str] = []
        eff_node_ids = list(bma_node_ids) if bma_node_ids else ["plot_0"]

        # 1. Physics-backed BMA experts evaluated directly on the 13-state vector
        phys_preds: Dict[str, float] = {
            "asmae_causal_calibrated": y_enkf_mean,
            "optical_physiology": y_enkf_mean,
            "sar_structure": y_enkf_mean,
        }

        # Water-balance physics expert via bma/physics_experts._water_balance
        eff_soil = dict(self.soil_context)
        eff_soil.setdefault("root_zone_water", float(x_prior_mean[IDX_ROOT_ZONE_WATER]))
        eff_soil.setdefault("field_capacity", 0.35)
        eff_soil.setdefault("wilting_point", 0.12)
        if wx_rows:
            wb_ctx = {
                "weather_daily_series": [row for _, row in wx_rows],
                "soil_context": eff_soil,
                "crop_context": self.crop_context,
            }
            wb_out = _bma_water_balance_expert(eff_node_ids, wb_ctx)
            if wb_out and isinstance(wb_out.get("predictions"), Mapping):
                node_wb_preds: List[float] = []
                node_wb_w: List[float] = []
                for idx_n, nid in enumerate(eff_node_ids):
                    wb_vec = wb_out["predictions"].get(nid)
                    wb_state = x_prior_mean.copy()
                    if isinstance(wb_vec, list) and len(wb_vec) == N_STATES:
                        for idx_s, val_s in enumerate(wb_vec):
                            if val_s is not None and math.isfinite(float(val_s)):
                                wb_state[idx_s] = float(val_s)
                    node_wb_preds.append(self._forward_predict_channel(channel, wb_state))
                    w_n = (
                        float(bma_node_weights[idx_n])
                        if bma_node_weights is not None and idx_n < len(bma_node_weights)
                        else 1.0 / float(len(eff_node_ids))
                    )
                    node_wb_w.append(w_n)
                w_norm = sum(node_wb_w)
                phys_preds["water_balance"] = (
                    sum(w * p for w, p in zip(node_wb_w, node_wb_preds)) / w_norm
                    if w_norm > 0.0
                    else self._forward_predict_channel(channel, x_prior_mean)
                )
            else:
                phys_preds["water_balance"] = self._forward_predict_channel(channel, x_prior_mean)
        else:
            phys_preds["water_balance"] = self._forward_predict_channel(channel, x_prior_mean)

        # Phenology-memory physics expert derived from 13-state phenology & stress memory
        pheno_state = x_prior_mean.copy()
        pheno_prog = float(np.clip(x_prior_mean[IDX_PHENOLOGY], 0.0, 1.0))
        stress_mem = float(np.clip(x_prior_mean[IDX_STRESS_MEMORY], 0.0, 1.0))
        seasonal_vigor = max(0.05, min(0.95, 0.20 + 0.65 * math.sin(math.pi * pheno_prog) * (1.0 - 0.35 * stress_mem)))
        if recent_ndvi:
            mem_vigor = max(0.0, min(1.0, (sum(recent_ndvi[-3:]) / len(recent_ndvi[-3:]) + 0.1) / 0.9))
            pheno_state[IDX_VIGOR] = 0.55 * mem_vigor + 0.45 * seasonal_vigor
        else:
            pheno_state[IDX_VIGOR] = 0.50 * float(x_prior_mean[IDX_VIGOR]) + 0.50 * seasonal_vigor
        pheno_state[IDX_LAI] = min(8.0, max(0.0, -2.2 * math.log(max(0.03, 1.0 - 0.92 * pheno_state[IDX_VIGOR]))))
        pheno_state[IDX_BARE_SOIL] = max(0.0, min(1.0, 1.0 - pheno_state[IDX_VIGOR]))
        phys_preds["phenology_memory"] = self._forward_predict_channel(channel, pheno_state)

        # 2. Check whether record carries explicit per-expert errors/predictions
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

        if bma_weights:
            if isinstance(rec_exp_errs, Mapping) and all(k in rec_exp_errs for k in bma_weights):
                w_sum = sum(max(0.0, float(v)) for v in bma_weights.values())
                if w_sum > 0.0:
                    y_bma_rec = sum(
                        (max(0.0, float(bma_weights[k])) / w_sum) * (y_obs + float(rec_exp_errs[k]))
                        for k in bma_weights
                    )
                    used_experts = sorted(str(k) for k in bma_weights.keys())
                    # Blend coupled 13-state EnKF forward dynamics with BMA specialist consensus
                    return 0.30 * y_enkf_mean + 0.70 * y_bma_rec, used_experts

            matched_phys = {
                str(k): (max(0.0, float(w)), phys_preds[str(k)])
                for k, w in bma_weights.items()
                if str(k) in phys_preds
            }
            w_tot = sum(item[0] for item in matched_phys.values())
            if w_tot > 0.0:
                y_bma_phys = sum((w / w_tot) * val for w, val in matched_phys.values())
                used_experts = sorted(matched_phys.keys())
                return float(y_bma_phys), used_experts

        return y_enkf_mean, ["asmae_coupled_13state_enkf"]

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

    @staticmethod
    def _extract_record_fields(rec: Mapping[str, Any]) -> Dict[str, Any]:
        ts_val = _finite_float(rec.get("sort_ts"))
        raw_ts = rec.get("timestamp") or rec.get("observed_at") or rec.get("acquisition_time") or rec.get("scored_at")
        dt_val = _parse_utc(raw_ts)
        if ts_val is None or ts_val <= 0.0:
            ts_val = dt_val.timestamp() if dt_val is not None else 0.0
        if dt_val is None and ts_val > 0.0:
            dt_val = datetime.fromtimestamp(ts_val, tz=timezone.utc)
        return {
            "channel": str(rec.get("channel") or "ndvi").strip().lower(),
            "y_obs": float(rec["y_obs"]),
            "pred_sigma": _finite_float(rec.get("pred_sigma")),
            "obs_sigma": _finite_float(rec.get("obs_sigma")),
            "ts": float(ts_val),
            "dt": dt_val,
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

    def _run_coupled_pass(
        self,
        *,
        train_records: Sequence[Mapping[str, Any]],
        heldout_records: Sequence[Mapping[str, Any]],
        params: Mapping[str, Any],
        pass_tag: str,
    ) -> Dict[str, Any]:
        q_scale = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, float(params.get("q_scale", 1.0))))
        r_scale = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, float(params.get("r_scale", 1.0))))
        bma_weights = dict(params.get("bma_weights") or {})
        knkf_weight = max(_KNKF_MIN_WEIGHT, min(_KNKF_MAX_WEIGHT, float(params.get("knkf_blend_weight", 0.0))))

        # Common random numbers across baseline and candidate passes eliminate Monte Carlo noise
        init_rng = self._make_deterministic_rng(self.seed, "init", self.n_ensemble)
        step_rng = self._make_deterministic_rng(self.seed, "propagate", self.n_ensemble)

        first_rec = train_records[0] if train_records else (heldout_records[0] if heldout_records else None)
        first_ts = self._extract_record_fields(first_rec)["ts"] if first_rec is not None else None
        init_post, causal_init_mode, init_source_ts_iso, init_source_ts_epoch = (
            self._select_strictly_prior_trajectory_init(first_ts)
        )

        ensemble, _ = initialize_ensemble(
            node_ids=["plot_0"],
            n_ensemble=self.n_ensemble,
            priors={},
            crop_context=self.crop_context,
            rng=init_rng,
            scenes=[],
            initial_posterior=init_post,
            return_array=True,
        )
        ensemble = clamp_ensemble(np.asarray(ensemble, dtype=np.float64))

        train_innov_by_ch: Dict[str, List[float]] = {}
        frozen_knkf_models: Dict[str, Dict[str, float]] = {}
        prev_innov_by_ch: Dict[str, float] = {}
        recent_ndvi: List[float] = []
        experts_used: set[str] = set()

        prev_event_ts: Optional[float] = None
        prev_event_dt: Optional[datetime] = None
        propagation_steps_executed = 0
        channel_updates_executed = 0
        simultaneous_event_groups_count = 0
        total_event_groups_count = 0
        weather_days_excluded_causal = 0

        heldout_crps: List[float] = []
        heldout_sq_err: List[float] = []
        heldout_cov1 = 0
        heldout_cov2 = 0
        heldout_gains: List[float] = []
        heldout_gain_13_l2: List[float] = []
        heldout_post_means_13: List[np.ndarray] = []

        def _process_event_group(ev_group: Mapping[str, Any], *, is_heldout: bool) -> None:
            nonlocal ensemble, prev_event_ts, prev_event_dt, heldout_cov1, heldout_cov2
            nonlocal propagation_steps_executed, channel_updates_executed
            nonlocal simultaneous_event_groups_count, total_event_groups_count
            nonlocal weather_days_excluded_causal

            recs = list(ev_group.get("records") or ())
            if not recs:
                return
            total_event_groups_count += 1
            if len(recs) > 1:
                simultaneous_event_groups_count += 1

            event_ts = float(ev_group.get("sort_ts") or 0.0)
            event_dt: Optional[datetime] = ev_group.get("dt")
            if event_dt is None and event_ts > 0.0:
                event_dt = datetime.fromtimestamp(event_ts, tz=timezone.utc)

            # 1. Propagate physical model ONCE per acquisition instant (NEVER fabricate dt_days=5.0)
            if prev_event_ts is not None:
                if event_ts > prev_event_ts and prev_event_ts > 0.0:
                    dt_days = max(0.0, min(45.0, (event_ts - prev_event_ts) / 86400.0))
                else:
                    dt_days = 0.0
                wx_start_dt = prev_event_dt
            else:
                if init_source_ts_epoch is not None and event_ts > init_source_ts_epoch:
                    dt_days = max(0.0, min(45.0, (event_ts - init_source_ts_epoch) / 86400.0))
                    wx_start_dt = datetime.fromtimestamp(init_source_ts_epoch, tz=timezone.utc)
                else:
                    dt_days = 0.0
                    wx_start_dt = None

            wx_rows = self._weather_window_for_interval(
                wx_start_dt,
                event_dt,
                max_days=15,
                knowledge_cutoff_dt=event_dt,
            )
            weather_days_excluded_causal += int(self._last_weather_excluded_count)

            if dt_days > 0.0:
                mgmt_slice = self._causal_management_events_for_interval(
                    wx_start_dt, event_dt, knowledge_cutoff_dt=event_dt
                )
                ensemble = self._propagate_coupled_ensemble(
                    ensemble,
                    prev_dt=wx_start_dt,
                    cur_dt=event_dt,
                    dt_days=dt_days,
                    q_scale=q_scale,
                    rng=step_rng,
                    wx_rows=wx_rows,
                    knowledge_cutoff_dt=event_dt,
                    management_events=mgmt_slice,
                )
                propagation_steps_executed += 1

            # 2. Phase A: Score ALL simultaneous channels against the SAME pre-assimilation physical prior!
            # Zero within-instant leakage between co-acquired channels (V42-P1-05).
            prior_x_mat = ensemble[0].copy()  # shape (M, 13)
            prior_x_bar = np.mean(prior_x_mat, axis=0)
            staged_updates: List[Tuple[Dict[str, Any], float, float]] = []

            for rec in recs:
                info = self._extract_record_fields(rec)
                ch = info["channel"]
                y_obs = info["y_obs"]

                y_ens_prior = np.array(
                    [self._forward_predict_channel(ch, prior_x_mat[m]) for m in range(self.n_ensemble)],
                    dtype=np.float64,
                )
                y_enkf_prior_mean = float(np.mean(y_ens_prior))
                a_y_prior = y_ens_prior - y_enkf_prior_mean
                p_prior_obs = max(1e-8, float(np.dot(a_y_prior, a_y_prior) / max(1, self.n_ensemble - 1)))

                y_prior_bma, step_experts = self._compute_bma_prior_prediction(
                    channel=ch,
                    x_prior_mean=prior_x_bar,
                    y_enkf_mean=y_enkf_prior_mean,
                    rec=rec,
                    bma_weights=bma_weights,
                    wx_rows=wx_rows,
                    recent_ndvi=recent_ndvi,
                )
                experts_used.update(step_experts)

                if is_heldout and knkf_weight > 0.0:
                    km = frozen_knkf_models.get(ch) or {}
                    bias_c = float(km.get("bias", 0.0))
                    phi_c = float(km.get("phi", 0.0))
                    mean_e_c = float(km.get("mean_e", 0.0))
                    prev_e = float(prev_innov_by_ch.get(ch, mean_e_c))
                    knkf_rhat = bias_c + phi_c * (prev_e - mean_e_c)
                    y_prior_pred = y_prior_bma + knkf_weight * knkf_rhat
                else:
                    y_prior_pred = y_prior_bma

                r_eff = self._compute_obs_variance(info, r_scale=r_scale)
                s_prior = max(1e-10, p_prior_obs + r_eff)
                sigma_prior = math.sqrt(s_prior)

                if is_heldout:
                    innov_score = y_obs - y_prior_pred
                    heldout_crps.append(_gaussian_crps(y_obs, y_prior_pred, sigma_prior))
                    heldout_sq_err.append(innov_score * innov_score)
                    abs_z = abs(innov_score) / sigma_prior
                    if abs_z <= 1.0:
                        heldout_cov1 += 1
                    if abs_z <= 2.0:
                        heldout_cov2 += 1
                else:
                    train_innov_by_ch.setdefault(ch, []).append(y_obs - y_prior_bma)

                staged_updates.append((info, y_prior_bma, r_eff))

            # 3. Phase B: Sequential correlated 13-state EnSRF measurement updates at dt_days = 0.0
            for info, y_prior_bma, r_eff in staged_updates:
                ch = info["channel"]
                y_obs = info["y_obs"]

                x_mat = ensemble[0]
                x_bar = np.mean(x_mat, axis=0)
                a_x = x_mat - x_bar[None, :]
                y_ens = np.array(
                    [self._forward_predict_channel(ch, x_mat[m]) for m in range(self.n_ensemble)],
                    dtype=np.float64,
                )
                y_enkf_mean = float(np.mean(y_ens))
                a_y = y_ens - y_enkf_mean
                p_obs_cur = max(1e-8, float(np.dot(a_y, a_y) / max(1, self.n_ensemble - 1)))
                s_t = max(1e-10, p_obs_cur + r_eff)

                p_xy = (a_x.T @ a_y) / float(max(1, self.n_ensemble - 1))  # shape (13,)
                k_vec = p_xy / s_t
                k_obs_gain = p_obs_cur / s_t
                alpha_ensrf = 1.0 / (1.0 + math.sqrt(max(0.0, r_eff) / s_t))
                innov_enkf = y_obs - y_enkf_mean

                x_post_mean = x_bar + k_vec * innov_enkf
                a_x_post = a_x - alpha_ensrf * np.outer(a_y, k_vec)
                x_post = np.empty_like(ensemble)
                x_post[0] = x_post_mean[None, :] + a_x_post
                ensemble = clamp_ensemble(x_post)
                channel_updates_executed += 1

                if is_heldout:
                    heldout_gains.append(float(k_obs_gain))
                    heldout_gain_13_l2.append(float(np.linalg.norm(k_vec)))
                    heldout_post_means_13.append(np.mean(ensemble[0], axis=0).copy())

                prev_innov_by_ch[ch] = y_obs - y_prior_bma
                if ch == "ndvi":
                    recent_ndvi.append(y_obs)
                    if len(recent_ndvi) > 10:
                        recent_ndvi.pop(0)

            prev_event_ts = event_ts
            prev_event_dt = event_dt

        train_event_groups = _group_records_into_acquisition_events(train_records)
        heldout_event_groups = _group_records_into_acquisition_events(heldout_records)

        # Chronological warmup over train event groups
        for ev_g in train_event_groups:
            _process_event_group(ev_g, is_heldout=False)

        # Freeze KNKF residual models strictly on train_records innovations before held-out replay
        frozen_knkf_models = self._fit_frozen_knkf_from_train_innovations(train_innov_by_ch)

        # Strictly out-of-sample pre-assimilation evaluation on held-out event groups
        for ev_g in heldout_event_groups:
            _process_event_group(ev_g, is_heldout=True)

        n_ho = max(1, len(heldout_crps))
        return {
            "pass_tag": pass_tag,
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
            "weather_days_excluded_causal_availability": weather_days_excluded_causal,
            "propagation_steps_executed": propagation_steps_executed,
            "channel_updates_executed": channel_updates_executed,
            "simultaneous_event_groups_count": simultaneous_event_groups_count,
            "event_groups_count": total_event_groups_count,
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
            "baseline_eval": dict(base_out["metrics"]),
            "candidate_eval": dict(cand_out["metrics"]),
            "baseline": dict(base_out["metrics"]),
            "candidate": dict(cand_out["metrics"]),
            "kalman_replay_diagnostics": {
                "learning_tier": self.LEARNING_TIER,
                "is_full_spatial_ensemble_replay": False,
                "n_spatial_nodes": 1,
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
            },
        }


class ASMAESpatialCandidateModelExecutor(ASMAECandidateModelExecutor):
    """Tier-3 full multi-node spatial ASMAE 13-state EnKF + KNKF + BMA replay executor (V4.3-D).

    Executes the coupled 13-state physical ensemble across a genuine multi-node spatial
    parcel sub-grid (``n_spatial_nodes >= 4``, default ``2x2 = 4`` or derived from
    ``canonical_grid`` / ``polygon_geojson``), incorporating:
      - deterministic spatial heterogeneity across microzone cells,
      - causal weather forcing & management events via ``_forecast_step_array``,
      - per-node forward observation operator + spatially weighted mean & spatial variance,
      - multi-node BMA physics specialist weighting and frozen train-fitted KNKF gain,
      - strictly prior causal initialization (V42-P1-04) and zero-elapsed-time
        simultaneous multi-channel assimilation (V42-P1-05).
    """

    EXECUTION_MODE = "TIER3_FULL_SPATIAL_ASMAE_ENKF_KNKF_BMA_REPLAY"
    LEARNING_TIER = 3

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
    ) -> None:
        super().__init__(
            trajectory=trajectory,
            daily_weather=daily_weather,
            crop_context=crop_context,
            soil_context=soil_context,
            management_events=management_events,
            n_ensemble=n_ensemble,
            seed=seed,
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
        q_scale = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, float(params.get("q_scale", 1.0))))
        r_scale = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, float(params.get("r_scale", 1.0))))
        bma_weights = dict(params.get("bma_weights") or {})
        knkf_weight = max(_KNKF_MIN_WEIGHT, min(_KNKF_MAX_WEIGHT, float(params.get("knkf_blend_weight", 0.0))))

        n_nodes = len(self.node_ids)
        init_rng = self._make_deterministic_rng(self.seed, "spatial_init", n_nodes, self.n_ensemble)
        hetero_rng = self._make_deterministic_rng(self.seed, "spatial_hetero", n_nodes, self.n_ensemble)
        step_rng = self._make_deterministic_rng(self.seed, "spatial_propagate", n_nodes, self.n_ensemble)

        first_rec = train_records[0] if train_records else (heldout_records[0] if heldout_records else None)
        first_ts = self._extract_record_fields(first_rec)["ts"] if first_rec is not None else None
        init_post, causal_init_mode, init_source_ts_iso, init_source_ts_epoch = (
            self._select_strictly_prior_trajectory_init(first_ts)
        )

        ensemble, _ = initialize_ensemble(
            node_ids=self.node_ids,
            n_ensemble=self.n_ensemble,
            priors={},
            crop_context=self.crop_context,
            rng=init_rng,
            scenes=[],
            initial_posterior=init_post,
            return_array=True,
        )
        ensemble = self._apply_spatial_heterogeneity(
            clamp_ensemble(np.asarray(ensemble, dtype=np.float64)),
            hetero_rng,
        )

        train_innov_by_ch: Dict[str, List[float]] = {}
        frozen_knkf_models: Dict[str, Dict[str, float]] = {}
        prev_innov_by_ch: Dict[str, float] = {}
        recent_ndvi: List[float] = []
        experts_used: set[str] = set()

        prev_event_ts: Optional[float] = None
        prev_event_dt: Optional[datetime] = None
        propagation_steps_executed = 0
        channel_updates_executed = 0
        simultaneous_event_groups_count = 0
        total_event_groups_count = 0
        weather_days_excluded_causal = 0
        management_events_applied = 0

        heldout_crps: List[float] = []
        heldout_sq_err: List[float] = []
        heldout_cov1 = 0
        heldout_cov2 = 0
        heldout_gains: List[float] = []
        heldout_gain_13_l2: List[float] = []
        heldout_post_means_13: List[np.ndarray] = []
        spatial_node_obs_stds: List[float] = []

        def _evaluate_spatial_forward(
            ens_arr: np.ndarray, ch: str
        ) -> Tuple[np.ndarray, float, float, float]:
            """Evaluate per-node forward operator h_ch(X[n, m]) -> parcel ensemble, mean, prior_var, spatial_std."""
            y_node_ens = np.empty((n_nodes, self.n_ensemble), dtype=np.float64)
            for n_idx in range(n_nodes):
                for m_idx in range(self.n_ensemble):
                    y_node_ens[n_idx, m_idx] = self._forward_predict_channel(ch, ens_arr[n_idx, m_idx])
            y_ens = np.tensordot(self.node_weights, y_node_ens, axes=([0], [0]))  # shape (M,)
            y_mean = float(np.mean(y_ens))
            a_y = y_ens - y_mean
            p_ens_var = max(1e-8, float(np.dot(a_y, a_y) / max(1, self.n_ensemble - 1)))
            node_means = np.mean(y_node_ens, axis=1)
            spatial_var = float(np.sum(self.node_weights * (node_means - y_mean) ** 2))
            p_total_obs = max(1e-8, p_ens_var + 0.25 * spatial_var)
            return y_ens, y_mean, p_total_obs, math.sqrt(max(0.0, spatial_var))

        def _process_event_group(ev_group: Mapping[str, Any], *, is_heldout: bool) -> None:
            nonlocal ensemble, prev_event_ts, prev_event_dt, heldout_cov1, heldout_cov2
            nonlocal propagation_steps_executed, channel_updates_executed
            nonlocal simultaneous_event_groups_count, total_event_groups_count
            nonlocal weather_days_excluded_causal, management_events_applied

            recs = list(ev_group.get("records") or ())
            if not recs:
                return
            total_event_groups_count += 1
            if len(recs) > 1:
                simultaneous_event_groups_count += 1

            event_ts = float(ev_group.get("sort_ts") or 0.0)
            event_dt: Optional[datetime] = ev_group.get("dt")
            if event_dt is None and event_ts > 0.0:
                event_dt = datetime.fromtimestamp(event_ts, tz=timezone.utc)

            if prev_event_ts is not None:
                if event_ts > prev_event_ts and prev_event_ts > 0.0:
                    dt_days = max(0.0, min(45.0, (event_ts - prev_event_ts) / 86400.0))
                else:
                    dt_days = 0.0
                wx_start_dt = prev_event_dt
            else:
                if init_source_ts_epoch is not None and event_ts > init_source_ts_epoch:
                    dt_days = max(0.0, min(45.0, (event_ts - init_source_ts_epoch) / 86400.0))
                    wx_start_dt = datetime.fromtimestamp(init_source_ts_epoch, tz=timezone.utc)
                else:
                    dt_days = 0.0
                    wx_start_dt = None

            wx_rows = self._weather_window_for_interval(
                wx_start_dt,
                event_dt,
                max_days=15,
                knowledge_cutoff_dt=event_dt,
            )
            weather_days_excluded_causal += int(self._last_weather_excluded_count)

            if dt_days > 0.0:
                mgmt_slice = self._causal_management_events_for_interval(
                    wx_start_dt, event_dt, knowledge_cutoff_dt=event_dt
                )
                management_events_applied += len(mgmt_slice)
                ensemble = self._propagate_coupled_ensemble(
                    ensemble,
                    prev_dt=wx_start_dt,
                    cur_dt=event_dt,
                    dt_days=dt_days,
                    q_scale=q_scale,
                    rng=step_rng,
                    wx_rows=wx_rows,
                    knowledge_cutoff_dt=event_dt,
                    management_events=mgmt_slice,
                )
                propagation_steps_executed += 1

            # Phase A: Pre-assimilation scoring of ALL simultaneous channels against the SAME spatial prior!
            prior_ens = ensemble.copy()
            prior_node_means = np.mean(prior_ens, axis=1)  # shape (N_nodes, 13)
            prior_parcel_mean = np.tensordot(self.node_weights, prior_node_means, axes=([0], [0]))  # shape (13,)
            staged_updates: List[Tuple[Dict[str, Any], float, float]] = []

            for rec in recs:
                info = self._extract_record_fields(rec)
                ch = info["channel"]
                y_obs = info["y_obs"]

                _, y_enkf_prior_mean, p_prior_obs, sp_std = _evaluate_spatial_forward(prior_ens, ch)
                spatial_node_obs_stds.append(sp_std)

                y_prior_bma, step_experts = self._compute_bma_prior_prediction(
                    channel=ch,
                    x_prior_mean=prior_parcel_mean,
                    y_enkf_mean=y_enkf_prior_mean,
                    rec=rec,
                    bma_weights=bma_weights,
                    wx_rows=wx_rows,
                    recent_ndvi=recent_ndvi,
                    bma_node_ids=self.node_ids,
                    bma_node_weights=self.node_weights,
                )
                experts_used.update(step_experts)

                if is_heldout and knkf_weight > 0.0:
                    km = frozen_knkf_models.get(ch) or {}
                    bias_c = float(km.get("bias", 0.0))
                    phi_c = float(km.get("phi", 0.0))
                    mean_e_c = float(km.get("mean_e", 0.0))
                    prev_e = float(prev_innov_by_ch.get(ch, mean_e_c))
                    knkf_rhat = bias_c + phi_c * (prev_e - mean_e_c)
                    y_prior_pred = y_prior_bma + knkf_weight * knkf_rhat
                else:
                    y_prior_pred = y_prior_bma

                r_eff = self._compute_obs_variance(info, r_scale=r_scale)
                s_prior = max(1e-10, p_prior_obs + r_eff)
                sigma_prior = math.sqrt(s_prior)

                if is_heldout:
                    innov_score = y_obs - y_prior_pred
                    heldout_crps.append(_gaussian_crps(y_obs, y_prior_pred, sigma_prior))
                    heldout_sq_err.append(innov_score * innov_score)
                    abs_z = abs(innov_score) / sigma_prior
                    if abs_z <= 1.0:
                        heldout_cov1 += 1
                    if abs_z <= 2.0:
                        heldout_cov2 += 1
                else:
                    train_innov_by_ch.setdefault(ch, []).append(y_obs - y_prior_bma)

                staged_updates.append((info, y_prior_bma, r_eff))

            # Phase B: Sequential correlated multi-node EnSRF updates across all N_nodes x 13 states at dt_days=0.0
            for info, y_prior_bma, r_eff in staged_updates:
                ch = info["channel"]
                y_obs = info["y_obs"]

                y_ens, y_enkf_mean, p_obs_cur, _ = _evaluate_spatial_forward(ensemble, ch)
                a_y = y_ens - y_enkf_mean
                s_t = max(1e-10, p_obs_cur + r_eff)
                k_obs_gain = p_obs_cur / s_t
                alpha_ensrf = 1.0 / (1.0 + math.sqrt(max(0.0, r_eff) / s_t))
                innov_enkf = y_obs - y_enkf_mean

                x_post = np.empty_like(ensemble)
                node_k_l2s: List[float] = []
                for n_idx in range(n_nodes):
                    x_mat_n = ensemble[n_idx]  # (M, 13)
                    x_bar_n = np.mean(x_mat_n, axis=0)
                    a_x_n = x_mat_n - x_bar_n[None, :]
                    p_xy_n = (a_x_n.T @ a_y) / float(max(1, self.n_ensemble - 1))
                    k_vec_n = p_xy_n / s_t
                    x_post_mean_n = x_bar_n + k_vec_n * innov_enkf
                    a_x_post_n = a_x_n - alpha_ensrf * np.outer(a_y, k_vec_n)
                    x_post[n_idx] = x_post_mean_n[None, :] + a_x_post_n
                    node_k_l2s.append(float(np.linalg.norm(k_vec_n)))

                ensemble = clamp_ensemble(x_post)
                channel_updates_executed += 1

                if is_heldout:
                    heldout_gains.append(float(k_obs_gain))
                    heldout_gain_13_l2.append(float(sum(node_k_l2s) / max(1, len(node_k_l2s))))
                    post_node_means = np.mean(ensemble, axis=1)
                    parcel_post_13 = np.tensordot(self.node_weights, post_node_means, axes=([0], [0]))
                    heldout_post_means_13.append(parcel_post_13.copy())

                prev_innov_by_ch[ch] = y_obs - y_prior_bma
                if ch == "ndvi":
                    recent_ndvi.append(y_obs)
                    if len(recent_ndvi) > 10:
                        recent_ndvi.pop(0)

            prev_event_ts = event_ts
            prev_event_dt = event_dt

        train_event_groups = _group_records_into_acquisition_events(train_records)
        heldout_event_groups = _group_records_into_acquisition_events(heldout_records)

        for ev_g in train_event_groups:
            _process_event_group(ev_g, is_heldout=False)

        frozen_knkf_models = self._fit_frozen_knkf_from_train_innovations(train_innov_by_ch)

        for ev_g in heldout_event_groups:
            _process_event_group(ev_g, is_heldout=True)

        n_ho = max(1, len(heldout_crps))
        return {
            "pass_tag": pass_tag,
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
            "baseline_eval": dict(base_out["metrics"]),
            "candidate_eval": dict(cand_out["metrics"]),
            "baseline": dict(base_out["metrics"]),
            "candidate": dict(cand_out["metrics"]),
            "kalman_replay_diagnostics": {
                "learning_tier": self.LEARNING_TIER,
                "is_full_spatial_ensemble_replay": True,
                "n_spatial_nodes": len(self.node_ids),
                "spatial_node_ids": list(self.node_ids),
                "spatial_grid_shape": [self.n_zone_rows, self.n_zone_cols],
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
            },
        }


class ControlledScientificLearner:
    """Bounded, held-out gated scientific learner for ASMAE noise scales, KNKF & BMA weights (V4-E / V4.1-D)."""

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
    ) -> Dict[str, Any]:
        """Propose, sequentially held-out validate, and cryptographically seal a controlled parameter update."""
        min_samples = max(4, int(min_verified_samples))
        max_step = max(0.01, min(0.50, float(max_relative_step)))
        val_frac = max(0.10, min(0.50, float(heldout_validation_fraction)))
        cur_q = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, float(current_q_scale)))
        cur_r = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, float(current_r_scale)))
        cur_knkf = max(_KNKF_MIN_WEIGHT, min(_KNKF_MAX_WEIGHT, float(knkf_blend_weight)))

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

        # 1. Authoritative Learning Dataset Admission Contract (V4-P1-06)
        contract = LearningDatasetAdmissionContract(
            effective_cutoff_iso=eff_cutoff_dt.isoformat() if eff_cutoff_dt is not None else None
        )
        eligible, admission_audit = contract.admit_records(
            prospective_score_receipts=prospective_score_receipts,
            historical_walkforward_residuals=historical_walkforward_residuals,
            effective_cutoff_dt=eff_cutoff_dt,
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

        if mean_z2 > 1.25:
            q_mult = min(1.0 + max_step, math.sqrt(mean_z2))
            r_mult = min(1.0 + max_step, 1.0 + 0.5 * (q_mult - 1.0))
        elif mean_z2 < 0.75:
            q_mult = max(1.0 - max_step, math.sqrt(max(0.05, mean_z2)))
            r_mult = max(1.0 - max_step, 1.0 + 0.5 * (q_mult - 1.0))
        else:
            q_mult = 1.0
            r_mult = 1.0

        cand_q = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, cur_q * q_mult))
        cand_r = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, cur_r * r_mult))
        cand_params = _canonicalize_parameters(cand_w, cand_q, cand_r, cand_knkf)

        # 6. Genuine Out-of-Sample Candidate Execution (3-Tier Learning Architecture, V4.3-D)
        #    Tier 1: Reduced-order scalar Kalman/KNKF+BMA replay (candidate_model_executor=None)
        #    Tier 2: Single-node parcel coupled 13-state screening (ASMAECandidateModelExecutor)
        #    Tier 3: Multi-node spatial coupled 13-state replay (ASMAESpatialCandidateModelExecutor / external Tier-3)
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

            if isinstance(candidate_model_executor, ASMAESpatialCandidateModelExecutor):
                execution_mode = (
                    str(replay_out.get("execution_mode") or "").strip()
                    or ASMAESpatialCandidateModelExecutor.EXECUTION_MODE
                )
                learning_tier = 3
                kalman_diag["learning_tier"] = 3
                kalman_diag["is_full_spatial_ensemble_replay"] = True
                kalman_diag.setdefault("n_spatial_nodes", len(candidate_model_executor.node_ids))
            elif isinstance(candidate_model_executor, ASMAECandidateModelExecutor):
                execution_mode = (
                    str(replay_out.get("execution_mode") or "").strip()
                    or ASMAECandidateModelExecutor.EXECUTION_MODE
                )
                learning_tier = 2
                kalman_diag["learning_tier"] = 2
                kalman_diag["is_full_spatial_ensemble_replay"] = False
                kalman_diag.setdefault("n_spatial_nodes", 1)
            else:
                raw_mode = str(replay_out.get("execution_mode") or "").strip()
                reported_tier = replay_out.get("learning_tier")
                if reported_tier is None:
                    reported_tier = kalman_diag.get("learning_tier")
                is_tier3_ext = bool(
                    reported_tier == 3
                    or kalman_diag.get("is_full_spatial_ensemble_replay") is True
                    or raw_mode == ASMAESpatialCandidateModelExecutor.EXECUTION_MODE
                )
                if is_tier3_ext:
                    learning_tier = 3
                    execution_mode = raw_mode or ASMAESpatialCandidateModelExecutor.EXECUTION_MODE
                    kalman_diag["learning_tier"] = 3
                    kalman_diag["is_full_spatial_ensemble_replay"] = True
                else:
                    learning_tier = int(reported_tier) if reported_tier in (1, 2) else 2
                    execution_mode = raw_mode or "EXTERNAL_FULL_RECONSTRUCTOR_REPLAY"
                    kalman_diag["learning_tier"] = learning_tier
                    kalman_diag["is_full_spatial_ensemble_replay"] = False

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
            kalman_diag["is_full_spatial_ensemble_replay"] = False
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

        train_diagnostics = {
            "mean_z2": round(mean_z2, 6),
            "q_scale_multiplier": round(cand_params["q_scale"] / cur_q, 6),
            "r_scale_multiplier": round(cand_params["r_scale"] / cur_r, 6),
            "knkf_blend_weight_delta": round(cand_params["knkf_blend_weight"] - cur_knkf, 6),
            "knkf_residual_r2_train": knkf_train_r2,
            "bma_weights_adjusted": bma_updated,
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

        tier3_blocked = bool(
            require_tier3_spatial_qualification
            and (learning_tier < 3 or not bool(kalman_diag.get("is_full_spatial_ensemble_replay")))
        )

        if gate_failures:
            status = "REJECTED_NO_OUT_OF_SAMPLE_GAIN"
            parameters_updated = False
            production_promotion_blocked = True
            effective_params = copy.deepcopy(prev_params)
            block_reasons = tuple(gate_failures)
        elif tier3_blocked:
            status = "CANDIDATE_SHADOW_ONLY"
            parameters_updated = True
            production_promotion_blocked = True
            effective_params = copy.deepcopy(cand_params)
            reasons_tier: List[str] = ["tier3_spatial_qualification_required"]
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
        body = {
            "contract_version": CONTRACT_VERSION,
            "proposal_id": proposal_id,
            "created_at": created_at,
            "status": status,
            "execution_mode": execution_mode,
            "learning_tier": int(learning_tier),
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


__all__ = [
    "ASMAECandidateModelExecutor",
    "ASMAESpatialCandidateModelExecutor",
    "CONTRACT_VERSION",
    "ControlledScientificLearner",
    "LearningDatasetAdmissionContract",
    "LearningProposalReceipt",
    "verify_rollback",
]

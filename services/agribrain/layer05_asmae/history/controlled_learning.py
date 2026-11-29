"""Controlled Scientific Learning & Safe Parameter Governance (ASMAE V4-E).

Proposes bounded, non-circular, cryptographically auditable parameter updates for
EnKF process/observation noise scales (``q_scale``, ``r_scale``) and Dirichlet-regularized
BMA expert weights strictly from:
  - worldline-verified prospective forecast scores with frozen persistence baselines
    (``worldline_verified is True`` and ``y_pers is not None``), and
  - strictly out-of-sample walk-forward residuals (never in-sample assimilated states).

Safety invariants:
  - Minimum verified sample floor (default 15): below floor -> ``WITHHELD_INSUFFICIENT_EVIDENCE``.
  - Chronological train / held-out tail split (non-circular evaluation).
  - Bounded per-cycle updates (``max_relative_step <= 0.15`` default), hard clamped
    scales ``[0.5, 2.5]``, minimum expert weight floor ``>= 0.05``, simplex normalization.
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
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

CONTRACT_VERSION = "asmae_controlled_learning_v4"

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
_MIN_EXPERT_WEIGHT = 0.05


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)


def _sha256_payload(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _parse_sort_ts(raw: Any) -> float:
    if raw is None:
        return 0.0
    if isinstance(raw, datetime):
        dt = raw.astimezone(timezone.utc) if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    txt = str(raw).strip()
    if not txt:
        return 0.0
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
        dt = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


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
    return {
        "bma_weights": clean_w,
        "q_scale": round(float(q_scale), 6),
        "r_scale": round(float(r_scale), 6),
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

    # Find scalar shift tau such that sum(clamp(target[k] + tau, lower[k], upper[k])) == 1.0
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
    # Final tiny renormalization keeping strict bounds
    s_final = sum(proj.values())
    if s_final > 0.0 and abs(s_final - 1.0) > 1e-12:
        proj = {k: v / s_final for k, v in proj.items()}
    return proj


@dataclass(frozen=True)
class LearningProposalReceipt:
    """Immutable, SHA-256-sealed audit receipt for a controlled parameter learning proposal."""

    contract_version: str
    proposal_id: str
    created_at: str
    status: str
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
    train_diagnostics: Dict[str, Any]
    heldout_metrics: Dict[str, Any]
    block_reasons: Tuple[str, ...]
    receipt_sha256: str

    def body_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["block_reasons"] = list(self.block_reasons)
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

    restored_canon = _canonicalize_parameters(eff_bma, eff_q, eff_r)
    restored_hash = _sha256_payload(restored_canon)

    return {
        "rollback_verified": bool(expected_hash) and restored_hash == expected_hash,
        "expected_parameter_hash": expected_hash,
        "restored_parameter_hash": restored_hash,
        "restored_parameters": restored_canon,
    }


class ControlledScientificLearner:
    """Bounded, held-out gated scientific learner for ASMAE noise scales and BMA weights (V4-E)."""

    @staticmethod
    def verify_rollback(
        receipt: Any,
        *,
        restored_bma_weights: Optional[Mapping[str, float]] = None,
        restored_q_scale: Optional[float] = None,
        restored_r_scale: Optional[float] = None,
    ) -> Dict[str, Any]:
        return verify_rollback(
            receipt,
            restored_bma_weights=restored_bma_weights,
            restored_q_scale=restored_q_scale,
            restored_r_scale=restored_r_scale,
        )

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

    def _extract_eligible_records(
        self,
        *,
        prospective_score_receipts: Sequence[Any],
        historical_walkforward_residuals: Sequence[Any],
    ) -> Tuple[List[Dict[str, Any]], int]:
        eligible: List[Dict[str, Any]] = []
        ignored = 0

        # 1. Prospective receipts: STRICTLY worldline_verified is True AND y_pers is not None
        for idx, raw_r in enumerate(prospective_score_receipts or ()):
            rec = raw_r.to_dict() if hasattr(raw_r, "to_dict") else (dict(raw_r) if isinstance(raw_r, Mapping) else None)
            if rec is None:
                ignored += 1
                continue
            if rec.get("worldline_verified") is not True:
                ignored += 1
                continue
            y_pers = _finite_float(rec.get("y_pers"))
            if y_pers is None:
                ignored += 1
                continue
            if self._is_disallowed_source(rec):
                ignored += 1
                continue
            y_obs = _finite_float(rec.get("y_obs"))
            y_pred = _finite_float(rec.get("y_pred"))
            pred_sigma = _finite_float(rec.get("pred_sigma"))
            if y_obs is None or y_pred is None or pred_sigma is None or pred_sigma <= 0.0:
                ignored += 1
                continue
            exp_errs = self._extract_expert_errors(rec, y_obs=y_obs)
            ts_raw = rec.get("observed_at") or rec.get("scored_at") or rec.get("acquisition_time") or ""
            eligible.append({
                "origin": "prospective_verified",
                "timestamp": str(ts_raw),
                "sort_ts": _parse_sort_ts(ts_raw),
                "orig_idx": idx,
                "y_obs": y_obs,
                "y_pred": y_pred,
                "pred_sigma": pred_sigma,
                "y_pers": y_pers,
                "expert_errors": exp_errs,
            })

        # 2. Out-of-sample walk-forward residuals (NEVER in-sample assimilated states!)
        base_idx = len(prospective_score_receipts or ())
        for offset, raw_r in enumerate(historical_walkforward_residuals or ()):
            rec = raw_r.to_dict() if hasattr(raw_r, "to_dict") else (dict(raw_r) if isinstance(raw_r, Mapping) else None)
            if rec is None:
                ignored += 1
                continue
            if rec.get("is_in_sample") is True or rec.get("assimilated") is True:
                ignored += 1
                continue
            if "is_out_of_sample" in rec and rec.get("is_out_of_sample") is not True:
                ignored += 1
                continue
            if self._is_disallowed_source(rec):
                ignored += 1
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
                ignored += 1
                continue
            exp_errs = self._extract_expert_errors(rec, y_obs=y_obs)
            ts_raw = rec.get("acquisition_time") or rec.get("observed_at") or rec.get("timestamp") or ""
            eligible.append({
                "origin": "historical_walkforward_oos",
                "timestamp": str(ts_raw),
                "sort_ts": _parse_sort_ts(ts_raw),
                "orig_idx": base_idx + offset,
                "y_obs": y_obs,
                "y_pred": y_pred,
                "pred_sigma": pred_sigma,
                "y_pers": _finite_float(rec.get("y_pers")),
                "expert_errors": exp_errs,
            })

        eligible.sort(key=lambda r: (r["sort_ts"], r["orig_idx"]))
        return eligible, ignored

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
    def _evaluate_split(
        records: Sequence[Dict[str, Any]],
        *,
        bma_weights: Mapping[str, float],
        sigma_multiplier: float,
        use_bma_for_mean: bool,
    ) -> Dict[str, float]:
        crps_vals: List[float] = []
        sq_errs: List[float] = []
        cov1 = 0
        cov2 = 0
        for r in records:
            y_obs = float(r["y_obs"])
            if use_bma_for_mean and r.get("expert_errors"):
                errs_map: Mapping[str, float] = r["expert_errors"]
                if all(k in errs_map for k in bma_weights):
                    bma_err = sum(float(bma_weights[k]) * float(errs_map[k]) for k in bma_weights)
                    y_hat = y_obs + bma_err
                else:
                    y_hat = float(r["y_pred"])
            else:
                y_hat = float(r["y_pred"])
            sig = max(1e-6, float(r["pred_sigma"]) * float(sigma_multiplier))
            err = y_hat - y_obs
            abs_z = abs(err) / sig
            crps_vals.append(_gaussian_crps(y_obs, y_hat, sig))
            sq_errs.append(err * err)
            if abs_z <= 1.0:
                cov1 += 1
            if abs_z <= 2.0:
                cov2 += 1

        n = max(1, len(records))
        return {
            "crps": round(sum(crps_vals) / n, 6),
            "rmse": round(math.sqrt(sum(sq_errs) / n), 6),
            "coverage_1sigma": round(cov1 / n, 4),
            "coverage_2sigma": round(cov2 / n, 4),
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
    ) -> Dict[str, Any]:
        """Propose, held-out validate, and cryptographically seal a controlled parameter update."""
        min_samples = max(4, int(min_verified_samples))
        max_step = max(0.01, min(0.50, float(max_relative_step)))
        val_frac = max(0.10, min(0.50, float(heldout_validation_fraction)))
        cur_q = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, float(current_q_scale)))
        cur_r = max(_Q_R_MIN_SCALE, min(_Q_R_MAX_SCALE, float(current_r_scale)))

        prev_params = _canonicalize_parameters(current_bma_weights, cur_q, cur_r)
        prev_hash = _sha256_payload(prev_params)
        rollback_params = copy.deepcopy(prev_params)
        now_iso = datetime.now(timezone.utc).isoformat()

        eligible, ignored_count = self._extract_eligible_records(
            prospective_score_receipts=prospective_score_receipts,
            historical_walkforward_residuals=historical_walkforward_residuals,
        )

        # 1. Minimum verified sample floor
        if len(eligible) < min_samples:
            block_reasons = (f"insufficient_verified_samples:{len(eligible)}<{min_samples}",)
            receipt = self._build_receipt(
                created_at=now_iso,
                status="WITHHELD_INSUFFICIENT_EVIDENCE",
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
                train_diagnostics={"mean_z2": None},
                heldout_metrics={},
                block_reasons=block_reasons,
            )
            return receipt.to_dict()

        # 2. Strictly chronological train / held-out tail split
        n_total = len(eligible)
        n_heldout = max(2, min(n_total - 2, int(round(n_total * val_frac))))
        n_train = n_total - n_heldout
        train_records = eligible[:n_train]
        heldout_records = eligible[n_train:]

        # 3. Fit bounded EnKF Q/R scale adjustments ONLY on train_records
        z_sq_train = [
            ((r["y_obs"] - r["y_pred"]) / max(1e-6, r["pred_sigma"])) ** 2
            for r in train_records
        ]
        mean_z2 = sum(z_sq_train) / len(z_sq_train)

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

        # 4. Fit bounded Dirichlet-regularized BMA expert weights ONLY on train_records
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
                mse_e = sum(float(r["expert_errors"][exp]) ** 2 for r in train_with_experts) / len(train_with_experts)
                inv_mse[exp] = 1.0 / max(1e-6, mse_e)
            inv_total = sum(inv_mse.values())
            emp_w = {exp: inv_mse[exp] / inv_total for exp in experts}

            # Dirichlet shrinkage toward current weights (pseudocount alpha=4.0)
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

        cand_params = _canonicalize_parameters(cand_w, cand_q, cand_r)

        # 5. Strictly out-of-sample evaluation on chronological held-out tail
        use_bma_eval = bool(
            bma_updated
            and len(heldout_with_experts) == len(heldout_records)
            and len(experts) >= 2
        )
        sigma_ratio = 0.70 * (cand_params["q_scale"] / cur_q) + 0.30 * (cand_params["r_scale"] / cur_r)

        base_eval = self._evaluate_split(
            heldout_records,
            bma_weights=prev_params["bma_weights"],
            sigma_multiplier=1.0,
            use_bma_for_mean=use_bma_eval,
        )
        cand_eval = self._evaluate_split(
            heldout_records,
            bma_weights=cand_params["bma_weights"],
            sigma_multiplier=sigma_ratio,
            use_bma_for_mean=use_bma_eval,
        )

        heldout_metrics = {
            "baseline_crps": base_eval["crps"],
            "candidate_crps": cand_eval["crps"],
            "crps_improvement": round(base_eval["crps"] - cand_eval["crps"], 6),
            "baseline_rmse": base_eval["rmse"],
            "candidate_rmse": cand_eval["rmse"],
            "baseline_coverage_1sigma": base_eval["coverage_1sigma"],
            "candidate_coverage_1sigma": cand_eval["coverage_1sigma"],
            "baseline_coverage_2sigma": base_eval["coverage_2sigma"],
            "candidate_coverage_2sigma": cand_eval["coverage_2sigma"],
        }

        train_diagnostics = {
            "mean_z2": round(mean_z2, 6),
            "q_scale_multiplier": round(cand_params["q_scale"] / cur_q, 6),
            "r_scale_multiplier": round(cand_params["r_scale"] / cur_r, 6),
            "effective_sigma_multiplier": round(sigma_ratio, 6),
            "bma_weights_adjusted": bma_updated,
        }

        # 6. Mandatory Held-Out Improvement & Calibration Gate
        gate_failures: List[str] = []
        if cand_eval["crps"] >= base_eval["crps"]:
            gate_failures.append(
                f"heldout_crps_not_improved:{cand_eval['crps']}>={base_eval['crps']}"
            )
        if cand_eval["rmse"] > base_eval["rmse"] + 1e-6:
            gate_failures.append(
                f"heldout_rmse_degraded:{cand_eval['rmse']}>{base_eval['rmse']}"
            )
        if not (0.50 <= cand_eval["coverage_1sigma"] <= 0.90):
            gate_failures.append(
                f"heldout_coverage_1sigma_outside_0.50_0.90:{cand_eval['coverage_1sigma']}"
            )
        if cand_eval["coverage_2sigma"] < 0.80:
            gate_failures.append(
                f"heldout_coverage_2sigma_below_0.80:{cand_eval['coverage_2sigma']}"
            )

        if gate_failures:
            status = "REJECTED_NO_OUT_OF_SAMPLE_GAIN"
            parameters_updated = False
            production_promotion_blocked = True
            effective_params = copy.deepcopy(prev_params)
            block_reasons = tuple(gate_failures)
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
        train_diagnostics: Dict[str, Any],
        heldout_metrics: Dict[str, Any],
        block_reasons: Tuple[str, ...],
    ) -> LearningProposalReceipt:
        cand_hash = _sha256_payload(candidate_parameters)
        prop_seed = {
            "created_at": created_at,
            "status": status,
            "previous_parameter_hash": previous_parameter_hash,
            "candidate_parameter_hash": cand_hash,
            "eligible_sample_count": eligible_sample_count,
        }
        proposal_id = f"learn_{_sha256_payload(prop_seed)[:16]}"
        body = {
            "contract_version": CONTRACT_VERSION,
            "proposal_id": proposal_id,
            "created_at": created_at,
            "status": status,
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
            train_diagnostics=train_diagnostics,
            heldout_metrics=heldout_metrics,
            block_reasons=block_reasons,
            receipt_sha256=rec_sha,
        )


__all__ = [
    "CONTRACT_VERSION",
    "ControlledScientificLearner",
    "LearningProposalReceipt",
    "verify_rollback",
]

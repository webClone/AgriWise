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
    ) -> Dict[str, Any]:
        """Evaluate interventions, forcing shocks, and state anomalies causally up to min(T, K)."""
        t_dt = _parse_utc(valid_time_T)
        k_dt = _parse_utc(knowledge_cutoff_K)
        if t_dt is None or k_dt is None:
            raise ValueError("Both valid_time_T and knowledge_cutoff_K must be valid UTC timestamps")
        eff_cutoff = min(t_dt, k_dt)
        eff_cutoff_day = eff_cutoff.date()
        strict = bool(strict_bitemporal)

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
            evaluated_interventions.append(ev_res)

        # 4. Detect unexplained biophysical state anomalies (no confirmed management explanation)
        detected_anomalies = self._detect_unexplained_anomalies(
            filtered_traj=filtered_traj,
            confirmed_mgmt=confirmed_mgmt,
            filtered_weather=filtered_weather,
        )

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
            rows.append((
                acq_dt,
                {
                    "acq_dt": acq_dt,
                    "acquisition_time": acq_dt.isoformat(),
                    "scene_id": str(step.get("scene_id") or ""),
                    "source": source_norm,
                    "obs_channels": channels,
                    "state_means": state_means,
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
    ) -> List[Dict[str, Any]]:
        anomalies: List[Dict[str, Any]] = []
        if len(filtered_traj) < 2:
            return anomalies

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
                anomalies.append({
                    "event_id": f"anom_{anom_type}_{seq:03d}",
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


__all__ = [
    "CONTRACT_VERSION",
    "EPISTEMIC_TAXONOMY",
    "CausalInterventionEvaluator",
]

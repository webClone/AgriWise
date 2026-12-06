"""
ASMAE Runner.

Entry point for ASMAE execution. Handles:
  - Always-on diagnostic computation and independent authority gating
  - Input validation
  - Mode routing
  - Engine instantiation
  - Output serialization
  - Error handling

No ASMAE production claim runs without rollout authority.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from .config import ASMAE_FEATURE_FLAG, ASMAE_MODES, archive_status_ok
from .contracts import validate_contract
from .engine import ASMAEEngine
from .schema import ASMAEInput, ASMAEOutput, compute_artifact_instance_hash
from .cache import (
    get_asmae_cache_key,
    deserialize_cached_asmae,
    serialize_and_cache_asmae,
    save_ht_matrix_artifact,
)
from .evidence_capability import prepare_capability_execution_context
from core.observability import observability_registry
from services.agribrain.common.plot_namespace import (
    PlotNamespace,
    _coerce_namespace,
    is_placeholder_identifier,
)

logger = logging.getLogger(__name__)

DEFAULT_ENGINE_HARD_TIMEOUT_MS = 1200000.0
DEFAULT_PROCESS_HARD_TIMEOUT_SECONDS = 1800.0


def _parse_utc_timestamp(value: Any) -> Optional[datetime]:
    if value is None or isinstance(value, (bool, dict, list, tuple, set)):
        return None
    if isinstance(value, datetime):
        return (
            value.astimezone(timezone.utc)
            if value.tzinfo is not None
            else value.replace(tzinfo=timezone.utc)
        )
    if hasattr(value, "isoformat") and not isinstance(value, str):
        value = value.isoformat()
    raw = str(value).strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        if len(raw) == 10 and raw.count("-") == 2:
            return datetime.fromisoformat(raw).replace(
                hour=23, minute=59, second=59, microsecond=999999, tzinfo=timezone.utc
            )
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _resolve_timeout_policy_ms() -> tuple[float, float]:
    """Reconcile in-process engine hard deadline coherently with supervisor timeout."""
    engine_ms = float(
        os.environ.get(
            "ASMAE_MAX_EXECUTION_TIMEOUT_MS", str(DEFAULT_ENGINE_HARD_TIMEOUT_MS)
        )
    )
    process_s = float(
        os.environ.get(
            "ASMAE_PROCESS_HARD_TIMEOUT_SECONDS",
            str(DEFAULT_PROCESS_HARD_TIMEOUT_SECONDS),
        )
    )
    process_ms = max(1000.0, process_s * 1000.0)
    if process_s >= 30.0 and engine_ms >= process_ms:
        engine_ms = max(1000.0, process_ms - 5000.0)
    return engine_ms, process_ms


def _resolve_strict_worldline_identity(
    *,
    plot_id: Any,
    geometry_hash: Any,
    context: Optional[Dict[str, Any]] = None,
) -> tuple[Optional[Dict[str, str]], list[str]]:
    """Resolve canonical worldline scope without ever fabricating placeholder IDs."""
    ctx = context if isinstance(context, dict) else {}
    pns = ctx.get("plot_namespace")
    pns_tenant = pns.get("tenant_id") if isinstance(pns, dict) else getattr(pns, "tenant_id", "")
    pns_farm = pns.get("farm_id") if isinstance(pns, dict) else getattr(pns, "farm_id", "")
    pns_plot = pns.get("plot_id") if isinstance(pns, dict) else getattr(pns, "plot_id", "")

    raw_plot = str(plot_id or ctx.get("plot_id") or pns_plot or "").strip()
    raw_geom = str(geometry_hash or ctx.get("geometry_hash") or "").strip()
    raw_tenant = str(ctx.get("tenant_id") or pns_tenant or "").strip()
    raw_farm = str(ctx.get("farm_id") or pns_farm or "").strip()
    raw_ns = str(ctx.get("worldline_namespace") or "").strip()

    missing: list[str] = []
    if is_placeholder_identifier(raw_plot):
        missing.append("plot_id")
    if is_placeholder_identifier(raw_geom):
        missing.append("geometry_hash")
    if is_placeholder_identifier(raw_tenant):
        missing.append("tenant_id")

    has_valid_farm = not is_placeholder_identifier(raw_farm)
    if raw_ns and not is_placeholder_identifier(raw_ns):
        eff_ns = raw_ns
    elif has_valid_farm:
        eff_ns = raw_farm
    else:
        eff_ns = ""
        missing.append("worldline_namespace")

    if missing:
        return None, missing

    return {
        "plot_id": raw_plot,
        "geometry_hash": raw_geom,
        "tenant_id": raw_tenant,
        "farm_id": raw_farm if has_valid_farm else "",
        "namespace": eff_ns,
    }, []


def _resolve_scope_kwargs(
    inp: ASMAEInput, context: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Extract canonical tenant/farm/bitemporal/worker scope kwargs for cache and snapshot calls."""
    from .job_manifest import JOB_RUNNER_CONTRACT_VERSION

    ctx = context if isinstance(context, dict) else {}
    pns = ctx.get("plot_namespace")
    pns_tenant = pns.get("tenant_id") if isinstance(pns, dict) else getattr(pns, "tenant_id", "")
    pns_farm = pns.get("farm_id") if isinstance(pns, dict) else getattr(pns, "farm_id", "")

    tenant_id = str(
        ctx.get("tenant_id") or getattr(inp, "tenant_id", "") or pns_tenant or ""
    ).strip() or None
    farm_id = str(
        ctx.get("farm_id") or getattr(inp, "farm_id", "") or pns_farm or ""
    ).strip() or None

    replay_receipt = (
        ctx.get("bitemporal_replay_receipt")
        or getattr(inp, "bitemporal_replay_receipt", None)
        or {}
    )
    replay_qp = (
        replay_receipt.get("query_parameters")
        if isinstance(replay_receipt, dict)
        else {}
    )
    replay_qp = replay_qp if isinstance(replay_qp, dict) else {}

    valid_time = (
        ctx.get("observation_valid_time")
        or ctx.get("valid_time")
        or replay_qp.get("observation_valid_time")
        or None
    )
    knowledge_cutoff_time = (
        ctx.get("knowledge_cutoff_time")
        or ctx.get("knowledge_cutoff_K")
        or ctx.get("knowledge_cutoff")
        or replay_qp.get("knowledge_cutoff_time")
        or None
    )
    return {
        "tenant_id": tenant_id,
        "farm_id": farm_id,
        "valid_time": valid_time,
        "knowledge_cutoff_time": knowledge_cutoff_time,
        "worker_contract_version": JOB_RUNNER_CONTRACT_VERSION,
    }


_REQUEST_RESTRICTABLE_PERMISSIONS = (
    "compute_allowed", "diagnostic_allowed", "advisory_allowed",
    "plot_state_publication_allowed", "production_authority_allowed",
    "visual_authority_allowed", "training_export_allowed",
)


def intersect_execution_permissions(registry: Dict[str, Any],
                                    requested: Any, mode: str) -> Dict[str, Any]:
    """Registry is authoritative; caller restrictions and mode can only narrow."""
    effective = dict(registry)
    if isinstance(requested, dict):
        for flag in _REQUEST_RESTRICTABLE_PERMISSIONS:
            if flag in requested:
                effective[flag] = effective.get(flag) is True and requested[flag] is True
    if mode in ("shadow", "quick_visual"):
        effective["production_authority_allowed"] = False
        effective["training_export_allowed"] = False
    if effective.get("compute_allowed") is not True:
        for flag in _REQUEST_RESTRICTABLE_PERMISSIONS:
            effective[flag] = False
    if effective.get("diagnostic_allowed") is not True:
        effective["advisory_allowed"] = False
        effective["plot_state_publication_allowed"] = False
    if effective.get("production_authority_allowed") is not True:
        effective["training_export_allowed"] = False
    return effective


class ASMAERunner:
    """ASMAE execution runner.

    Wraps the ASMAEEngine with permission resolution, input validation,
    and error handling. This is the only public entry point.

    Usage:
        runner = ASMAERunner()
        result = runner.execute(plot_id, run_id, context_dict)
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}
        self._engine = ASMAEEngine(config=self.config)
        if not self.config.get("disable_job_recovery", False):
            try:
                from .background_jobs import recover_all_pending_jobs
                recover_all_pending_jobs()
            except Exception as exc:
                logger.warning("ASMAE job recovery scan failed: %s", exc)

    def is_enabled(self, plot_id: Optional[str] = None) -> bool:
        """Whether scientific computation is allowed (not authority)."""
        return self.execution_permissions(plot_id).get("compute_allowed", False)

    def execution_permissions(self, plot_id: Optional[str] = None) -> Dict[str, Any]:
        """Resolve computation and claim permissions independently, aligned with rollout_policy."""
        from rollout.rollout_policy import (
            flag_is_false,
            should_render_l10_asmae,
            should_run_asmae,
            should_run_asmae_authority,
            should_run_asmae_visual_shadow,
        )

        valid_plot = bool(plot_id and isinstance(plot_id, str) and plot_id.strip())
        emergency_kill = bool(
            self.config.get("ASMAE_EMERGENCY_KILL_SWITCH", False)
        ) or os.environ.get(
            "ASMAE_EMERGENCY_KILL_SWITCH", "false"
        ).strip().lower() in {"true", "1", "yes", "on"}
        cfg_asmae_enabled = self.config.get("ASMAE_ENABLED")
        env_asmae_disabled = (
            flag_is_false("ASMAE_ENABLED")
            or os.environ.get("ASMAE_ENABLED", "").strip().lower() in {"false", "0", "no", "off"}
            or cfg_asmae_enabled is False
            or (
                isinstance(cfg_asmae_enabled, str)
                and cfg_asmae_enabled.strip().lower() in {"false", "0", "no", "off"}
            )
        )
        visual_env_disabled = (
            flag_is_false("L10_ASMAE_SURFACES_ENABLED")
            or os.environ.get("L10_ASMAE_SURFACES_ENABLED", "").strip().lower()
            in {"false", "0", "no", "off"}
        )
        # Respect global ASMAE_ENABLED=false and emergency kill switch.
        compute_allowed = valid_plot and not emergency_kill and not env_asmae_disabled
        production_allowed = compute_allowed and should_run_asmae_authority(str(plot_id))
        diagnostic_allowed = compute_allowed
        visual_allowed = bool(compute_allowed and not visual_env_disabled)
        from rollout.asmae_rollout_registry import (
            ROLLOUT_CONTRACT_VERSION,
            get_rollout_phase,
            get_rollout_state,
        )
        return {
            "compute_allowed": compute_allowed,
            "diagnostic_allowed": diagnostic_allowed,
            "advisory_allowed": diagnostic_allowed,
            "plot_state_publication_allowed": diagnostic_allowed,
            "production_authority_allowed": production_allowed,
            "visual_authority_allowed": visual_allowed,
            "training_export_allowed": production_allowed,
            "permission_contract_version": ROLLOUT_CONTRACT_VERSION,
            "authority_phase": get_rollout_phase(str(plot_id)) if valid_plot else "disabled",
            "rollout_state": get_rollout_state(str(plot_id)) if valid_plot else "not_registered",
            "emergency_kill_active": emergency_kill,
            "asmae_enabled_disabled": env_asmae_disabled,
            "rollout_policy_allowed": bool(compute_allowed and should_run_asmae(str(plot_id))),
        }

    def _disabled_response(self, plot_id: str, run_id: str) -> Dict[str, Any]:
        """Build and audit the canonical rollout-gate response."""
        from rollout.asmae_rollout_registry import get_rollout_phase, get_rollout_state
        from rollout.rollout_policy import flag_is_false

        emergency_kill = bool(
            self.config.get("ASMAE_EMERGENCY_KILL_SWITCH", False)
        ) or os.environ.get(
            "ASMAE_EMERGENCY_KILL_SWITCH", "false"
        ).strip().lower() in {"true", "1", "yes", "on"}
        cfg_asmae_enabled = self.config.get("ASMAE_ENABLED")
        env_asmae_disabled = (
            flag_is_false("ASMAE_ENABLED")
            or os.environ.get("ASMAE_ENABLED", "").strip().lower() in {"false", "0", "no", "off"}
            or cfg_asmae_enabled is False
            or (
                isinstance(cfg_asmae_enabled, str)
                and cfg_asmae_enabled.strip().lower() in {"false", "0", "no", "off"}
            )
        )

        if not plot_id or not isinstance(plot_id, str) or not plot_id.strip():
            execution_status = "rollout_skipped"
            skip_reason = "empty_or_missing_plot_id"
            user_reason = "ASMAE execution requires a valid plot identifier"
        elif emergency_kill:
            execution_status = "backend_disabled"
            skip_reason = "global_emergency_kill_switch"
            user_reason = "ASMAE computation is paused by the global emergency kill switch"
        elif env_asmae_disabled:
            execution_status = "backend_disabled"
            skip_reason = "asmae_disabled_by_policy"
            user_reason = "ASMAE computation is disabled by rollout policy (ASMAE_ENABLED=false)"
        else:
            execution_status = "backend_disabled"
            skip_reason = "compute_permission_denied"
            user_reason = "ASMAE computation is disabled by execution permissions"

        phase = get_rollout_phase(plot_id) if plot_id and isinstance(plot_id, str) and plot_id.strip() else "disabled"
        rollout_state = get_rollout_state(plot_id) if plot_id and isinstance(plot_id, str) and plot_id.strip() else "not_registered"
        try:
            from rollout.validation_ledger import record_asmae_run
            record_asmae_run({
                "plot_id": plot_id or "missing",
                "run_id": run_id,
                "rollout_phase": phase,
                "execution_status": execution_status,
                "visual_status": "not_applicable",
                "skip_reason": skip_reason,
                "eligible_for_asmae_learn": False,
                "cache_status": "bypass",
                "latency_ms": 0.0,
            })
        except Exception as ex:
            logger.error("Failed to write to validation ledger on skip: %s", ex)

        return {
            "status": "disabled",
            "reason": user_reason,
            "plot_id": plot_id,
            "run_id": run_id,
            "asmae_skipped": True,
            "skip_reason": skip_reason,
            "authority_block_reason": skip_reason,
            "rollout_phase": phase,
            "rollout_state": rollout_state,
        }

    def execute(
        self,
        plot_id: str,
        run_id: str,
        context: Dict[str, Any],
        mode: str = "shadow",
    ) -> Dict[str, Any]:
        """Execute ASMAE pipeline with caching, budgets, and observability."""
        # Rollout permission is resolved before reading, adapting, generating,
        # or persisting any real/proxy scene products.
        # Registry authority is a ceiling: caller context can only remove
        # permissions, never grant them. In particular shadow and quick_visual
        # cannot acquire production, training or state-mutation privileges.
        registry_permissions = self.execution_permissions(plot_id)
        requested = context.get("_asmae_execution_permissions")
        if not isinstance(requested, dict):
            requested = context.get("execution_permissions")
        permissions = intersect_execution_permissions(
            registry_permissions, requested, mode
        )
        context["_asmae_execution_permissions"] = permissions
        if not permissions["compute_allowed"]:
            logger.info("ASMAE disabled for plot %s by rollout policy", plot_id)
            return self._disabled_response(plot_id, run_id)

        try:
            from services.agribrain.world_model.canonical_worldline import (
                CanonicalWorldlineService,
                CorruptedWorldlineError,
                SecurityViolation,
            )

            root_dir = context.get("worldline_root")
            if root_dir is not None:
                clean_root = str(root_dir).strip()
                if ".." in clean_root:
                    raise SecurityViolation(f"Path traversal detected in worldline_root: {clean_root}")
            CanonicalWorldlineService(root=root_dir).hydrate_context(plot_id, context)
        except (CorruptedWorldlineError, SecurityViolation) as exc:
            logger.exception("ASMAE worldline journal corrupted or security violation: %s", exc)
            context["worldline_hydration_error"] = str(exc)
            if context.get("knowledge_cutoff_time") or context.get("knowledge_cutoff_K") or permissions.get("production_authority_allowed"):
                raise
        except Exception as exc:
            # Worldline read failure cannot erase current evidence, but is
            # retained as an explicit diagnostic.
            logger.exception("ASMAE worldline hydration failed")
            context["worldline_hydration_error"] = str(exc)

        # Determine shadow / pseudo-scene eligibility BEFORE freezing the
        # capability execution context so capability_plan_hash always hashes
        # the actual executed inputs.
        # Hard invariants:
        #   - NEVER mutate mode='standard' or 'scientific_refresh' to
        #     'quick_visual' (especially when is_background_run=True).
        #   - NEVER inject pseudo scenes into authoritative standard /
        #     scientific_refresh runs, background runs, or foreground
        #     quick_visual snapshot-serving/enqueue requests.
        from rollout.rollout_policy import (
            should_run_asmae_authority,
            should_run_asmae_visual_shadow,
        )

        is_background_run = bool(context.get("is_background_run"))
        is_unregistered_shadow = (
            plot_id is not None
            and not should_run_asmae_authority(plot_id)
            and should_run_asmae_visual_shadow(plot_id)
        )
        pseudo_scene_eligible = (
            not is_background_run
            and mode not in ("standard", "scientific_refresh", "quick_visual")
            and is_unregistered_shadow
        )
        if pseudo_scene_eligible:
            l0_packages = context.setdefault("layer0_source_packages", {})
            from layer05_asmae.geometry.scene_stack_builder import _extract_packages
            from layer05_asmae.geometry.layer0_package_adapter import (
                adapt_layer0_package_to_scene_candidate,
            )

            s2_pkgs = _extract_packages(l0_packages, "sentinel2")
            s1_pkgs = _extract_packages(l0_packages, "sentinel1")
            composites = context.get("raster_composites", {})
            s2_candidates_raw = [
                adapt_layer0_package_to_scene_candidate(p, "sentinel2", composites)
                for p in s2_pkgs
            ]
            s1_candidates_raw = [
                adapt_layer0_package_to_scene_candidate(p, "sentinel1", composites)
                for p in s1_pkgs
            ]
            has_any_real = any(
                c.reality == "real_raster" for c in s2_candidates_raw
            ) or any(c.reality == "real_raster" for c in s1_candidates_raw)
            if (not has_any_real) and composites:
                from datetime import date
                try:
                    start_date_parsed = date.fromisoformat(
                        context.get("start_date", date.today().isoformat())
                    )
                    end_date_parsed = date.fromisoformat(
                        context.get("end_date", date.today().isoformat())
                    )
                except Exception:
                    start_date_parsed = date.today()
                    end_date_parsed = date.today()

                keys_to_delete = [
                    "asmae_sentinel2_raw", "sentinel2", "s2", "sentinel2_packages", "s2_packages",
                    "asmae_sentinel1_raw", "sentinel1", "s1", "sentinel1_packages", "s1_packages",
                ]
                for k in keys_to_delete:
                    l0_packages.pop(k, None)

                pseudo_data = self._generate_pseudo_scenes(
                    plot_id, run_id, composites, start_date_parsed, end_date_parsed
                )
                l0_packages.update(pseudo_data)
                context["is_pseudo"] = True

        # Freeze atomic evidence before any input construction, cache lookup,
        # validation, snapshot selection, or worker enqueue.  The normalized
        # context is the only evidence surface the scientific pipeline may
        # execute, and its plan hash is part of durable job identity.
        prepared_context, _ = prepare_capability_execution_context(context)
        context.clear()
        context.update(prepared_context)

        # A latency-bounded visual request never executes the spatial chain.
        # It serves the last completed snapshot (or the cheap resilient
        # plot-state posterior) and queues one deduplicated standard refresh.
        if mode == "quick_visual" and not is_background_run:
            try:
                inp = self._build_input(plot_id, run_id, context, mode)
                result = self._serve_quick_visual(
                    inp, context, permissions
                )
                if result.get("quick_visual_source") != "completed_snapshot":
                    result["crop_posterior_lineage"] = context.get(
                        "crop_posterior_lineage"
                    )
                    result["crop_posterior"] = context.get(
                        "crop_posterior", {}
                    )
                    result["crop_lineage_id"] = context.get(
                        "crop_lineage_id"
                    )
                    result["crop_influence_manifest"] = (
                        inp.crop_influence_manifest
                    )
                    result["crop_influence_manifest_hash"] = (
                        inp.crop_influence_manifest_hash
                    )
                    result["crop_evidence_ledger_hash"] = (
                        inp.crop_evidence_ledger_hash
                    )
                    if isinstance(result.get("asmae_feature_pack"), dict):
                        result["asmae_feature_pack"].update({
                            "crop_posterior_lineage": inp.crop_posterior_lineage,
                            "crop_evidence_ledger_hash": inp.crop_evidence_ledger_hash,
                            "crop_influence_manifest_hash": inp.crop_influence_manifest_hash,
                        })
                else:
                    result.setdefault("crop_posterior_lineage", None)
                result["orchestrator_parent_run_id"] = context.get(
                    "orchestrator_parent_run_id"
                )
                if "bitemporal_replay_receipt" in context:
                    result["bitemporal_replay_receipt"] = context["bitemporal_replay_receipt"]
                return result
            except Exception as exc:
                logger.exception("ASMAE quick visual state hydration failed")
                message = str(exc)
                if (
                    "Crop influence manifest independent evidence does not match ledger"
                    in message
                ):
                    failure_code = "CROP_EVIDENCE_LEDGER_MANIFEST_MISMATCH"
                elif isinstance(exc, ValueError):
                    failure_code = "ASMAE_INPUT_VALIDATION_FAILED"
                else:
                    failure_code = "ASMAE_QUICK_VISUAL_EXECUTION_FAILED"
                return {
                    "status": "error",
                    "plot_id": plot_id,
                    "run_id": run_id,
                    "reason": "quick_visual_state_hydration_failed:{}".format(exc),
                    "failure_code": failure_code,
                    "error_type": type(exc).__name__,
                }

        # Interactive observability targets are distinct from the scientific
        # worker's hard safety deadline (default 1200 s in ASMAEEngine,
        # supervised at 1800 s in background_jobs).
        budget_map = {
            "quick_visual": 150.0,
            "standard": 15000.0,
            "scientific_refresh": 30000.0,
        }
        budget_ms = budget_map.get(mode, 30000.0)
        hard_deadline_ms, process_hard_timeout_ms = _resolve_timeout_policy_ms()

        # ── Feature flag gate ────────────────────────────────────────
        # ── Mode validation ──────────────────────────────────────────
        if mode not in ASMAE_MODES:
            return {
                "status": "error",
                "reason": f"Invalid mode '{mode}'. Must be one of: {ASMAE_MODES}",
                "plot_id": plot_id,
                "run_id": run_id,
            }

        # ── Input construction ───────────────────────────────────────
        try:
            inp = self._build_input(plot_id, run_id, context, mode)
        except Exception as e:
            logger.error("ASMAE input construction failed: %s", e)
            return {
                "status": "error",
                "reason": f"Input construction failed: {e}",
                "plot_id": plot_id,
                "run_id": run_id,
            }

        # ── Caching: Try loading cached output dictionary ────────────
        scope_kwargs = _resolve_scope_kwargs(inp, context)
        cache_status = "miss"
        if mode == "scientific_refresh":
            cache_status = "bypass"
            logger.info("Bypassing ASMAE cache read for scientific_refresh mode")
        else:
            cached_raw = deserialize_cached_asmae(inp, **scope_kwargs)
            if cached_raw is not None:
                # Deepcopy so cached dicts are never mutated in place.
                cached_result = copy.deepcopy(cached_raw)
                logger.info("ASMAE cache HIT for plot %s", plot_id)
                observability_registry.record(
                    step="asmae",
                    mode=mode,
                    cache_status="hit",
                    latency_ms=0.0,
                    budget_ms=budget_ms,
                    storage_kb=len(json.dumps(cached_result, default=str, allow_nan=False)) / 1024.0,
                    extra_details={
                        "budget_kind": "interactive_sla_target",
                        "hard_safety_deadline_ms": hard_deadline_ms,
                        "process_hard_timeout_ms": process_hard_timeout_ms,
                    },
                )
                
                # Preserve original scientific execution identity
                original_run_id = cached_result.get("run_id") or run_id
                original_generated_at = cached_result.get("generated_at")
                
                cached_result["cache_status"] = "hit"
                cached_result["run_id"] = original_run_id
                cached_result["instance_run_id"] = run_id
                cached_result["cache_source_run_id"] = original_run_id
                cached_result["cached_output_content_hash"] = cached_result.get("content_hash")
                cached_result["cache_key"] = get_asmae_cache_key(inp, **scope_kwargs)
                cached_result["original_generated_at"] = original_generated_at
                cached_result["current_served_at"] = datetime.now(timezone.utc).isoformat()
                if scope_kwargs.get("tenant_id"):
                    cached_result.setdefault("tenant_id", scope_kwargs["tenant_id"])
                if scope_kwargs.get("farm_id"):
                    cached_result.setdefault("farm_id", scope_kwargs["farm_id"])
                cached_result = self._apply_execution_authority(cached_result, permissions)
                
                # Recompute artifact_instance_hash using unified schema helper
                cached_result["artifact_instance_hash"] = compute_artifact_instance_hash(
                    output_content_hash=cached_result.get("content_hash"),
                    plot_id=str(cached_result.get("plot_id") or plot_id),
                    run_id=run_id,
                    generated_at=original_generated_at,
                    diagnostics=(
                        cached_result.get("diagnostics")
                        if isinstance(cached_result.get("diagnostics"), dict)
                        else None
                    ),
                    served_projection_hash=cached_result.get("served_projection_hash"),
                )
                cached_result["crop_posterior_lineage"] = (
                    inp.crop_posterior_lineage
                )
                cached_result["crop_posterior"] = inp.crop_posterior
                cached_result["crop_lineage_id"] = context.get(
                    "crop_lineage_id"
                )
                cached_result["crop_influence_manifest"] = (
                    inp.crop_influence_manifest
                )
                cached_result["crop_influence_manifest_hash"] = (
                    inp.crop_influence_manifest_hash
                )
                cached_result["crop_evidence_ledger_hash"] = (
                    inp.crop_evidence_ledger_hash
                )
                if isinstance(cached_result.get("asmae_feature_pack"), dict):
                    cached_result["asmae_feature_pack"].update({
                        "crop_posterior_lineage": inp.crop_posterior_lineage,
                        "crop_evidence_ledger_hash": inp.crop_evidence_ledger_hash,
                        "crop_influence_manifest_hash": inp.crop_influence_manifest_hash,
                    })
                cached_result["orchestrator_parent_run_id"] = context.get(
                    "orchestrator_parent_run_id"
                )

                # A standard cache hit is still a completed scientific job.
                # Republish it under the current snapshot contract so an old
                # cache entry can never strand worker reintegration.
                if mode in {"standard", "scientific_refresh"}:
                    commit_fence = context.get('_worker_commit_fence')
                    if callable(commit_fence):
                        commit_fence()
                    from .cache import stable_value_hash
                    from .snapshot_store import publish_latest_snapshot

                    snapshot_context = {
                        key: value for key, value in context.items()
                        if key not in {
                            "run_id", "request_id", "served_at",
                            "is_background_run",
                            "_asmae_execution_permissions",
                            '_worker_commit_fence',
                        }
                    }
                    cached_result["snapshot_ref"] = publish_latest_snapshot(
                        cached_result,
                        context_hash=stable_value_hash(snapshot_context),
                        geometry_hash=inp.geometry_hash,
                        tenant_id=scope_kwargs.get("tenant_id"),
                        farm_id=scope_kwargs.get("farm_id"),
                        valid_time=scope_kwargs.get("valid_time"),
                        knowledge_cutoff_time=scope_kwargs.get("knowledge_cutoff_time"),
                        worker_contract_version=scope_kwargs.get("worker_contract_version"),
                        mode=mode,
                    )
                    cached_result["snapshot_status"] = "published"
                    wl_id, wl_missing = _resolve_strict_worldline_identity(
                        plot_id=inp.plot_id,
                        geometry_hash=inp.geometry_hash,
                        context=context,
                    )
                    if wl_id is None:
                        cached_result["worldline_publish_error"] = (
                            f"worldline_identity_incomplete:{','.join(wl_missing)}"
                        )
                        cached_result["failure_lineage_incomplete"] = True
                    else:
                        try:
                            from services.agribrain.world_model.canonical_worldline import (
                                CanonicalWorldlineService,
                            )
                            event = CanonicalWorldlineService(
                                root=context.get("worldline_root")
                            ).commit_asmae_result(
                                cached_result,
                                geometry_hash=wl_id["geometry_hash"],
                                snapshot_ref=cached_result["snapshot_ref"],
                                tenant_id=wl_id["tenant_id"],
                                farm_id=wl_id["farm_id"] or None,
                                namespace=wl_id["namespace"],
                            )
                            cached_result["worldline_event_id"] = event.get(
                                "event_id"
                            )
                        except Exception as snapshot_event_exc:
                            logger.exception(
                                "Failed to commit cached ASMAE worldline event"
                            )
                            cached_result["worldline_publish_error"] = str(
                                snapshot_event_exc
                            )
                
                # Record in validation ledger
                try:
                    from rollout.validation_ledger import record_asmae_run
                    from rollout.asmae_rollout_registry import get_rollout_phase
                    from rollout.rollout_policy import should_render_l10_asmae
                    l0_pkg = context.get("layer0_state_package")
                    l0_hash = ""
                    if l0_pkg:
                        if isinstance(l0_pkg, dict):
                            l0_hash = l0_pkg.get("output_hash", "")
                        else:
                            l0_hash = getattr(l0_pkg, "output_hash", "")
                    if not l0_hash:
                        l0_hash = hashlib.sha256(str(l0_pkg).encode("utf-8")).hexdigest()
                        
                    visual_status = "visual_enabled" if should_render_l10_asmae(plot_id) else "visual_disabled"
                    
                    ledger_rec = {
                        "plot_id": plot_id,
                        "run_id": run_id,
                        "rollout_phase": get_rollout_phase(plot_id),
                        "execution_status": "cache_hit",
                        "visual_status": visual_status,
                        "geometry_hash": inp.geometry_hash or "",
                        "layer0_output_hash": l0_hash,
                        "asmae_content_hash": cached_result.get("content_hash"),
                        "asmae_artifact_instance_hash": cached_result.get("artifact_instance_hash"),
                        "cache_status": "hit",
                        "latency_ms": 0.0,
                        "artifact_total_bytes": len(json.dumps(cached_result, default=str, allow_nan=False)),
                        "state_summary": {
                            "vigor_mean": cached_result.get("state_summary", {}).get("vigor_mean", 0.0),
                            "canopy_water_mean": cached_result.get("state_summary", {}).get("canopy_water_mean", 0.0),
                            "salinity_stress_mean": cached_result.get("state_summary", {}).get("salinity_stress_mean", 0.0),
                        },
                        "trust_summary": {
                            "confidence_mean": cached_result.get("trust_summary", {}).get("confidence_mean") if cached_result.get("diagnostics", {}).get("current_spatial_assimilation") is not False else None,
                            "uncertainty_mean": cached_result.get("trust_summary", {}).get("uncertainty_mean") if cached_result.get("diagnostics", {}).get("current_spatial_assimilation") is not False else None,
                            "bma_status": cached_result.get("trust_summary", {}).get("bma_status") if cached_result.get("diagnostics", {}).get("current_spatial_assimilation") is not False else "unavailable",
                            "bma_disagreement": cached_result.get("trust_summary", {}).get("bma_disagreement", 0.0),
                        },
                        "warnings": cached_result.get("warnings", []),
                    }
                    record_asmae_run(ledger_rec)
                except Exception as ex:
                    logger.error("Failed to write to validation ledger on cache hit: %s", ex)
                if "bitemporal_replay_receipt" in context:
                    cached_result["bitemporal_replay_receipt"] = context["bitemporal_replay_receipt"]
                return cached_result

        # ── Contract validation ──────────────────────────────────────────────
        fatal_violations, spatial_violations, capability_plan = (
            self._validate_contracts(context)
        )

        if fatal_violations:
            logger.warning(
                "ASMAE fatal contract violations for %s: %s",
                plot_id, fatal_violations,
            )
            if mode != "shadow":
                return {
                    "status": "error",
                    "reason": "Contract violations",
                    "violations": fatal_violations,
                    "plot_id": plot_id,
                    "run_id": run_id,
                }

        if spatial_violations:
            logger.warning(
                "ASMAE spatial-capability violations for %s (%d): %s",
                plot_id, len(spatial_violations), spatial_violations[:5],
            )
            # Spatial violations degrade, but do not abort, the job.
            context["_spatial_capability_degraded"] = True
            context["_spatial_capability_violations"] = spatial_violations
            context["_spatial_scene_count_accepted"] = (
                len(capability_plan.spatial_scenes) if capability_plan else 0
            )
        elif capability_plan is not None:
            context["_spatial_capability_degraded"] = False
            context["_spatial_scene_count_accepted"] = (
                len(capability_plan.spatial_scenes)
            )

        # ── Engine execution ─────────────────────────────────────────
        start_time = time.perf_counter()
        try:
            logger.info(
                "ASMAE run starting: plot=%s run=%s mode=%s",
                plot_id, run_id, mode,
            )
            output = self._engine.run(inp)
            
            # Intercept returned chain integrity failures / budget overruns in quick_visual mode
            if mode == "quick_visual" and not context.get("is_background_run") and output.diagnostics and output.diagnostics.get("chain_integrity_error"):
                err_msg = output.diagnostics.get("chain_integrity_message", "BUDGET OVERRUN")
                raise RuntimeError(err_msg)
            
            # Persist selected-bundle operators to disk as NPZ (never stale self._engine._operators),
            # without mutating already-hashed output.observation_operator_refs post-hoc.
            bundle = getattr(self._engine, "_selected_bundle", None)
            if bundle is not None and getattr(bundle, "operators", None):
                persisted_refs = []
                for op in bundle.operators:
                    if hasattr(op, "H_matrix") and op.H_matrix is not None:
                        ref = save_ht_matrix_artifact(
                            op.operator_id,
                            op.H_matrix,
                            tenant_id=scope_kwargs.get("tenant_id"),
                            farm_id=scope_kwargs.get("farm_id"),
                            plot_id=inp.plot_id,
                            geometry_hash=inp.geometry_hash,
                        )
                        if ref:
                            persisted_refs.append(ref)
                if persisted_refs and not output.observation_operator_refs:
                    output.observation_operator_refs = persisted_refs

            logger.info(
                "ASMAE run complete: plot=%s run=%s resolution=%dm",
                plot_id, run_id,
                output.resolution_decision.selected_effective_resolution_m
                if output.resolution_decision else 10,
            )
            
            serialized = self._apply_execution_authority(
                self._serialize_output(output), permissions,
            )
            if scope_kwargs.get("tenant_id"):
                serialized.setdefault("tenant_id", scope_kwargs["tenant_id"])
            if scope_kwargs.get("farm_id"):
                serialized.setdefault("farm_id", scope_kwargs["farm_id"])
            serialized["artifact_instance_hash"] = compute_artifact_instance_hash(
                output_content_hash=serialized.get("content_hash"),
                plot_id=str(serialized.get("plot_id") or plot_id),
                run_id=run_id,
                generated_at=serialized.get("generated_at"),
                diagnostics=(
                    serialized.get("diagnostics")
                    if isinstance(serialized.get("diagnostics"), dict)
                    else None
                ),
                served_projection_hash=serialized.get("served_projection_hash"),
            )
            serialized["crop_posterior_lineage"] = (
                inp.crop_posterior_lineage
            )
            serialized["crop_posterior"] = inp.crop_posterior
            serialized["crop_lineage_id"] = context.get("crop_lineage_id")
            serialized["crop_influence_manifest"] = (
                inp.crop_influence_manifest
            )
            serialized["crop_influence_manifest_hash"] = (
                inp.crop_influence_manifest_hash
            )
            serialized["crop_evidence_ledger_hash"] = (
                inp.crop_evidence_ledger_hash
            )
            if isinstance(serialized.get("asmae_feature_pack"), dict):
                serialized["asmae_feature_pack"].update({
                    "crop_posterior_lineage": inp.crop_posterior_lineage,
                    "crop_evidence_ledger_hash": inp.crop_evidence_ledger_hash,
                    "crop_influence_manifest_hash": inp.crop_influence_manifest_hash,
                })
            serialized["orchestrator_parent_run_id"] = context.get(
                "orchestrator_parent_run_id"
            )
            if "bitemporal_replay_receipt" in context:
                serialized["bitemporal_replay_receipt"] = context["bitemporal_replay_receipt"]
            
            # Identity tracking on cache miss / bypass
            serialized["cache_status"] = cache_status
            serialized["cache_source_run_id"] = None
            serialized["cached_output_content_hash"] = serialized.get("content_hash")
            serialized["cache_key"] = get_asmae_cache_key(inp, **scope_kwargs)
            serialized["original_generated_at"] = serialized.get("generated_at")
            serialized["current_served_at"] = serialized.get("generated_at")

            elapsed_ms = (time.perf_counter() - start_time) * 1000.0

            # Write computed results to cache (fail closed on non-finite floats)
            serialized_size = len(json.dumps(serialized, default=str, allow_nan=False))
            commit_fence = context.get('_worker_commit_fence')
            if callable(commit_fence):
                commit_fence()
            serialize_and_cache_asmae(inp, serialized.copy(), **scope_kwargs)
            if mode in {"standard", "scientific_refresh"}:
                try:
                    from .cache import stable_value_hash
                    from .snapshot_store import publish_latest_snapshot

                    snapshot_context = {
                        key: value for key, value in context.items()
                        if key not in {
                            "run_id", "request_id", "served_at",
                            "is_background_run", "_asmae_execution_permissions",
                            '_worker_commit_fence',
                        }
                    }
                    serialized["snapshot_ref"] = publish_latest_snapshot(
                        serialized,
                        context_hash=stable_value_hash(snapshot_context),
                        geometry_hash=inp.geometry_hash,
                        tenant_id=scope_kwargs.get("tenant_id"),
                        farm_id=scope_kwargs.get("farm_id"),
                        valid_time=scope_kwargs.get("valid_time"),
                        knowledge_cutoff_time=scope_kwargs.get("knowledge_cutoff_time"),
                        worker_contract_version=scope_kwargs.get("worker_contract_version"),
                        mode=mode,
                    )
                    serialized["snapshot_status"] = "published"
                    wl_id, wl_missing = _resolve_strict_worldline_identity(
                        plot_id=inp.plot_id,
                        geometry_hash=inp.geometry_hash,
                        context=context,
                    )
                    if wl_id is None:
                        serialized["worldline_publish_error"] = (
                            f"worldline_identity_incomplete:{','.join(wl_missing)}"
                        )
                        serialized["failure_lineage_incomplete"] = True
                    else:
                        from services.agribrain.world_model.canonical_worldline import CanonicalWorldlineService

                        worldline = CanonicalWorldlineService(
                            root=context.get("worldline_root")
                        )
                        event = worldline.commit_asmae_result(
                            serialized,
                            geometry_hash=wl_id["geometry_hash"],
                            snapshot_ref=serialized["snapshot_ref"],
                            tenant_id=wl_id["tenant_id"],
                            farm_id=wl_id["farm_id"] or None,
                            namespace=wl_id["namespace"],
                        )
                        serialized["worldline_event_id"] = event.get("event_id")
                except Exception as exc:
                    logger.exception("Failed to publish canonical ASMAE snapshot")
                    serialized["snapshot_publish_error"] = str(exc)

                # Archive lifecycle is owned by AutonomousLifecycleScheduler.
                # Perform a non-mutating registration / due-check hook only;
                # never call deprecated synchronous PlotWorldlineService.refresh_archive_from_context.
                if (
                    context.get("is_background_run")
                    and serialized.get("snapshot_ref")
                ):
                    try:
                        wl_id, wl_missing = _resolve_strict_worldline_identity(
                            plot_id=inp.plot_id,
                            geometry_hash=inp.geometry_hash,
                            context=context,
                        )
                        if wl_id is None:
                            serialized["archive_refresh"] = {
                                "status": "deferred_incomplete_scope",
                                "synchronous_mutation": False,
                                "scheduled": False,
                                "failure_lineage_incomplete": True,
                                "missing_identity_fields": wl_missing,
                            }
                        else:
                            scheduler = (
                                context.get("autonomous_lifecycle_scheduler")
                                or self.config.get("autonomous_lifecycle_scheduler")
                            )
                            scheduler_dir = (
                                context.get("autonomous_scheduler_state_dir")
                                or self.config.get("autonomous_scheduler_state_dir")
                            )
                            if scheduler is None and scheduler_dir:
                                from .history.autonomous_scheduler import (
                                    AutonomousLifecycleScheduler,
                                )
                                scheduler = AutonomousLifecycleScheduler(
                                    Path(str(scheduler_dir))
                                )
                            if scheduler is not None and wl_id.get("farm_id"):
                                reg = scheduler.register_plot(
                                    tenant_id=wl_id["tenant_id"],
                                    farm_id=wl_id["farm_id"],
                                    plot_id=wl_id["plot_id"],
                                    geometry_hash=wl_id["geometry_hash"],
                                    namespace=wl_id["namespace"],
                                )
                                next_due_dt = _parse_utc_timestamp(reg.get("next_due_at"))
                                is_due = bool(
                                    next_due_dt is None
                                    or next_due_dt <= datetime.now(timezone.utc)
                                )
                                serialized["archive_refresh"] = {
                                    "status": "scheduled_via_autonomous_lifecycle",
                                    "synchronous_mutation": False,
                                    "scheduled": True,
                                    "scope_hash": reg.get("scope_hash"),
                                    "next_due_at": reg.get("next_due_at"),
                                    "due_for_refresh": is_due,
                                }
                            else:
                                from services.agribrain.world_model.canonical_worldline import (
                                    CanonicalWorldlineService,
                                )
                                worldline = CanonicalWorldlineService(
                                    root=context.get("worldline_root")
                                )
                                archive_head = worldline.latest_payload(
                                    wl_id["plot_id"],
                                    "ARCHIVE_POSTERIOR_VALIDATED",
                                    wl_id["tenant_id"],
                                    wl_id["namespace"],
                                )
                                serialized["archive_refresh"] = {
                                    "status": "deferred_to_autonomous_scheduler",
                                    "synchronous_mutation": False,
                                    "scheduled": False,
                                    "archive_head_present": bool(archive_head),
                                    "due_for_refresh": not bool(archive_head),
                                    "scheduler_class": "AutonomousLifecycleScheduler",
                                }
                    except Exception as archive_exc:
                        logger.exception("ASMAE archive due-check hook failed")
                        serialized["archive_refresh_error"] = str(archive_exc)

            observability_registry.record(
                step="asmae",
                mode=mode,
                cache_status=cache_status,
                latency_ms=elapsed_ms,
                budget_ms=budget_ms,
                storage_kb=serialized_size / 1024.0,
                extra_details={
                    "budget_kind": "interactive_sla_target",
                    "hard_safety_deadline_ms": hard_deadline_ms,
                    "process_hard_timeout_ms": process_hard_timeout_ms,
                },
            )

            # Record in validation ledger
            try:
                from rollout.validation_ledger import record_asmae_run
                from rollout.asmae_rollout_registry import get_rollout_phase
                from rollout.rollout_policy import should_render_l10_asmae
                from .cache import CACHE_DIR, _artifact_path
                l0_pkg = context.get("layer0_state_package")
                l0_hash = ""
                if l0_pkg:
                    if isinstance(l0_pkg, dict):
                        l0_hash = l0_pkg.get("output_hash", "")
                    else:
                        l0_hash = getattr(l0_pkg, "output_hash", "")
                if not l0_hash:
                    l0_hash = hashlib.sha256(str(l0_pkg).encode("utf-8")).hexdigest()
                    
                cache_key = serialized.get("cache_key") or get_asmae_cache_key(
                    inp, **scope_kwargs
                )
                policy = inp.source_policy or "satellite"
                artifact_key = f"{cache_key}_{policy}"
                json_cache_path = os.path.join(CACHE_DIR, f"{artifact_key}.json")

                art_json_size = 0
                art_npz_size = 0
                rasters_rel_ref = str(
                    serialized.get("rasters_artifact_ref") or ""
                ).strip()
                if os.path.isfile(json_cache_path):
                    art_json_size = os.path.getsize(json_cache_path)
                    if not rasters_rel_ref:
                        try:
                            with open(json_cache_path, "r", encoding="utf-8") as _cf:
                                _cached_doc = json.load(_cf)
                            if isinstance(_cached_doc, dict):
                                rasters_rel_ref = str(
                                    _cached_doc.get("rasters_artifact_ref")
                                    or (
                                        (
                                            _cached_doc.get("_asmae_cache_commit")
                                            or {}
                                        ).get("raster_artifact")
                                        or {}
                                    ).get("ref")
                                    or ""
                                ).strip()
                        except Exception:
                            rasters_rel_ref = ""
                if rasters_rel_ref:
                    try:
                        npz_cache_path = _artifact_path(rasters_rel_ref)
                        if os.path.isfile(npz_cache_path):
                            art_npz_size = os.path.getsize(npz_cache_path)
                    except Exception:
                        art_npz_size = 0
                    
                visual_status = "visual_enabled" if should_render_l10_asmae(plot_id) else "visual_disabled"
                
                _has_spatial = serialized.get("diagnostics", {}).get("current_spatial_assimilation") is not False and serialized.get("diagnostics", {}).get("scene_count", 0) > 0
                ledger_rec = {
                        "plot_id": plot_id,
                        "run_id": run_id,
                        "rollout_phase": get_rollout_phase(plot_id),
                        "execution_status": "executed",
                        "visual_status": visual_status,
                        "geometry_hash": inp.geometry_hash or "",
                        "layer0_output_hash": l0_hash,
                        "asmae_content_hash": serialized.get("content_hash"),
                        "asmae_artifact_instance_hash": serialized.get("artifact_instance_hash"),
                        "cache_status": cache_status,
                        "latency_ms": elapsed_ms,
                        "artifact_json_bytes": art_json_size,
                        "artifact_npz_bytes": art_npz_size,
                        "artifact_total_bytes": art_json_size + art_npz_size,
                        "state_summary": {
                            "vigor_mean": serialized.get("state_summary", {}).get("vigor_mean", 0.0),
                            "canopy_water_mean": serialized.get("state_summary", {}).get("canopy_water_mean", 0.0),
                            "salinity_stress_mean": serialized.get("state_summary", {}).get("salinity_stress_mean", 0.0),
                        },
                        "trust_summary": {
                            "confidence_mean": serialized.get("trust_summary", {}).get("confidence_mean") if _has_spatial else None,
                            "uncertainty_mean": serialized.get("trust_summary", {}).get("uncertainty_mean") if _has_spatial else None,
                            "bma_status": serialized.get("trust_summary", {}).get("bma_status") if _has_spatial else "unavailable",
                            "bma_disagreement": serialized.get("trust_summary", {}).get("bma_disagreement", 0.0),
                        },
                        "warnings": serialized.get("warnings", []),
                }
                record_asmae_run(ledger_rec)
            except Exception as ex:
                logger.error("Failed to write to validation ledger on fresh run: %s", ex)

            return serialized

        except Exception as e:
            if getattr(e, 'worker_lease_lost', False):
                raise
            import traceback as _traceback
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            
            # Intercept budget overrun / failure in quick_visual mode to engage progressive fallback
            if mode == "quick_visual" and not context.get("is_background_run"):
                logger.warning("ASMAE quick_visual failed or timed out: %s. Engaging progressive fallback.", e)
                try:
                    fallback_res = self._progressive_visual_fallback_output(inp, context)
                    
                    # Cache the fallback result
                    serialize_and_cache_asmae(inp, fallback_res.copy(), **scope_kwargs)
                    
                    # Spawn background standard ASMAE computation
                    self._run_background_standard_asmae(
                        self._job_namespace(plot_id, context), run_id, context
                    )
                    
                    # Record in validation ledger as progressive fallback
                    try:
                        from rollout.validation_ledger import record_asmae_run
                        from rollout.asmae_rollout_registry import get_rollout_phase
                        from rollout.rollout_policy import should_render_l10_asmae
                        
                        visual_status = "visual_enabled" if should_render_l10_asmae(plot_id) else "visual_disabled"
                        
                        ledger_rec = {
                            "plot_id": plot_id,
                            "run_id": run_id,
                            "rollout_phase": get_rollout_phase(plot_id),
                            "execution_status": "executed_progressive_fallback",
                            "visual_status": visual_status,
                            "geometry_hash": inp.geometry_hash or "",
                            "cache_status": "progressive_fallback",
                            "latency_ms": elapsed_ms,
                            "error_message": str(e),
                        }
                        record_asmae_run(ledger_rec)
                    except Exception as ex:
                        logger.error("Failed to write to validation ledger on fallback: %s", ex)
                        
                    return fallback_res
                except Exception as fe:
                    logger.error("Failed to generate progressive fallback: %s", fe, exc_info=True)

            observability_registry.record(
                step="asmae",
                mode=mode,
                cache_status="error",
                latency_ms=elapsed_ms,
                budget_ms=budget_ms,
                extra_details={
                    "error": str(e),
                    "budget_kind": "interactive_sla_target",
                    "hard_safety_deadline_ms": hard_deadline_ms,
                    "process_hard_timeout_ms": process_hard_timeout_ms,
                },
            )
            logger.error("ASMAE engine failed: %s", e, exc_info=True)
            
            # Log failed run to validation ledger without fabricating placeholders
            resolved_geom_hash = str(
                getattr(inp, "geometry_hash", "") or context.get("geometry_hash") or ""
            ).strip()
            geom_incomplete = is_placeholder_identifier(resolved_geom_hash)
            plot_incomplete = is_placeholder_identifier(plot_id)
            lineage_incomplete = geom_incomplete or plot_incomplete
            try:
                from rollout.validation_ledger import record_asmae_run
                from rollout.asmae_rollout_registry import get_rollout_phase
                ledger_rec = {
                    "plot_id": plot_id,
                    "run_id": run_id,
                    "geometry_hash": "" if geom_incomplete else resolved_geom_hash,
                    "failure_lineage_incomplete": lineage_incomplete,
                    "rollout_phase": get_rollout_phase(plot_id) if (plot_id and isinstance(plot_id, str) and plot_id.strip()) else "disabled",
                    "execution_status": "failed",
                    "visual_status": "not_applicable",
                    "error_message": str(e),
                    "eligible_for_asmae_learn": False,
                    "cache_status": cache_status,
                    "latency_ms": elapsed_ms,
                }
                record_asmae_run(ledger_rec)
            except Exception as ex:
                logger.error("Failed to write to validation ledger on failure: %s", ex)

            failure_diag: Dict[str, Any] = {
                "stage": "engine_execution",
                "exception_type": type(e).__name__,
                "message": str(e),
                "traceback": _traceback.format_exc(limit=20),
            }
            if lineage_incomplete:
                failure_diag["failure_lineage_incomplete"] = True
            return {
                "status": "error",
                "reason": f"Engine execution failed: {e}",
                "failure_diagnostics": failure_diag,
                "failure_lineage_incomplete": lineage_incomplete,
                "plot_id": plot_id,
                "run_id": run_id,
            }

    def _build_input(
        self,
        plot_id: str,
        run_id: str,
        context: Dict[str, Any],
        mode: str,
    ) -> ASMAEInput:
        """Construct ASMAEInput from orchestrator context."""
        from datetime import date
        from layer05_asmae.history.weather_archive_adapter import normalize_weather_archive

        weather_raw = context.get("weather_archive")
        if weather_raw is None:
            weather_raw = context.get("weather_context")
        if weather_raw is None:
            weather_raw = context.get("weather_consensus")
        if weather_raw is None:
            weather_raw = context.get("weather_records")
        weather = normalize_weather_archive(weather_raw)

        return ASMAEInput(
            plot_id=plot_id,
            run_id=run_id,
            polygon_geojson=context.get("polygon_geojson", {}),
            geometry_hash=context.get("geometry_hash", ""),
            start_date=date.fromisoformat(
                context.get("start_date", date.today().isoformat())
            ),
            end_date=date.fromisoformat(
                context.get("end_date", date.today().isoformat())
            ),
            layer0_source_packages=context.get("layer0_source_packages", {}),
            layer0_state_package=context.get("layer0_state_package"),
            layer1_context_package=context.get("layer1_context_package"),
            coarse_layer_outputs=context.get("coarse_layer_outputs", {}),
            raster_composites=context.get("raster_composites", {}),
            historical_scene_refs=context.get("historical_scene_refs", []),
            archive_metrics=context.get("archive_metrics", {}),
            archive_baselines=context.get("archive_baselines", {}),
            archive_bma=context.get("archive_bma", {}),
            retrovalidation_residuals=context.get("retrovalidation_residuals", {}),
            phenology_envelopes=context.get("phenology_envelopes", {}),
            archive_metrics_status=context.get("archive_metrics_status") or "unavailable",
            archive_metrics_hash=context.get("archive_metrics_hash"),
            archive_posterior=context.get("archive_posterior", {}),
            plot_timeseries=context.get("plot_timeseries", []),
            crop_context=context.get("crop_context", {}),
            crop_posterior=context.get("crop_posterior", {}),
            crop_posterior_lineage=context.get(
                "crop_posterior_lineage"
            ),
            phenology_posterior=context.get("phenology_posterior", {}),
            phenology_posterior_hash=context.get(
                "phenology_posterior_hash"
            ),
            phenology_worldline_event_id=context.get(
                "phenology_worldline_event_id"
            ),
            crop_evidence_ledger=context.get(
                "crop_evidence_ledger", {}
            ),
            crop_evidence_ledger_hash=context.get(
                "crop_evidence_ledger_hash"
            ),
            crop_influence_manifest=context.get(
                "crop_influence_manifest", {}
            ),
            crop_influence_manifest_hash=context.get(
                "crop_influence_manifest_hash"
            ),
            soil_context=context.get("soil_context", {}),
            management_events=context.get("management_events", []),
            user_observations=context.get("user_observations", []),
            mode=mode,
            is_pseudo=context.get("is_pseudo", False),
            source_policy=context.get("source_policy"),
            asmae_scene_fetch_telemetry=context.get("asmae_scene_fetch_telemetry"),
            evidence_capability_contract_version=str(
                context.get("evidence_capability_contract_version", "unknown")
            ),
            capability_plan_hash=str(context.get("capability_plan_hash", "")),
            execution_permissions=context.get("_asmae_execution_permissions", {}),
            permission_contract_version=str(
                context.get("_asmae_execution_permissions", {}).get(
                    "permission_contract_version", "unknown"
                )
            ),
            authority_phase=str(
                context.get("_asmae_execution_permissions", {}).get(
                    "authority_phase", "disabled"
                )
            ),
            rollout_state=str(
                context.get("_asmae_execution_permissions", {}).get(
                    "rollout_state", "not_registered"
                )
            ),
            # Normalized Weather Archive fields (BC.10.17 P0.7)
            weather_archive_status=weather["weather_archive_status"],
            weather_source_reality=weather["weather_source_reality"],
            weather_daily_series=weather["weather_daily_series"],
            weather_forecast=context.get("weather_forecast") or context.get("weather_forecast_series") or {},
            weather_forecast_series=context.get("weather_forecast_series") or context.get("weather_forecast") or {},
            weather_archive_hash=weather["weather_archive_hash"],
            missing_variables=weather["missing_variables"],
            variable_completeness=weather["variable_completeness"],
            resource_memory_limit_mb=context.get("resource_memory_limit_mb"),
            tenant_id=str(context.get("tenant_id") or ""),
            farm_id=str(context.get("farm_id") or ""),
            bitemporal_replay_receipt=dict(context.get("bitemporal_replay_receipt") or {}),
        )

    def _validate_contracts(
        self, context: Dict[str, Any]
    ) -> tuple:
        """Validate dict and canonical object inputs against live contracts.

        Returns:
            (fatal_violations, spatial_violations, capability_plan)

        ``fatal_violations`` abort the entire job.
        ``spatial_violations`` degrade spatial capability only — the temporal
        posterior, archive and prior conditioning continue.
        ``capability_plan`` is an immutable CapabilityPlan for manifest identity.
        """
        from .evidence_capability import build_capability_plan, CapabilityPlan

        fatal_violations: list = []
        spatial_violations: list = []
        capability_plan: Optional[CapabilityPlan] = None

        def public_mapping(value: Any) -> Dict[str, Any]:
            if isinstance(value, dict):
                mapped = dict(value)
                if (
                    mapped.get("__asmae_manifest_type__") == "object_v1"
                    and isinstance(mapped.get("fields"), dict)
                ):
                    return dict(mapped["fields"])
                return mapped
            if hasattr(value, "__dict__"):
                return {
                    key: item for key, item in vars(value).items()
                    if not key.startswith("_")
                }
            return {}

        # ── Layer 0: field-based capability classification ────────────────
        # No family-name substring matching. The classifier inspects explicit
        # fields (transform, width, height, scene_id, crs, obs_type, …).
        # Only SPATIAL_PROVIDER_SCENE nodes are validated against the spatial
        # scene contract. Temporal observations are never sent through it.
        l0 = context.get("layer0_source_packages", {})
        raster_composites = context.get("raster_composites", {}) or {}
        if not isinstance(l0, dict):
            fatal_violations.append("layer0_source_packages must be a mapping")
        else:
            capability_plan = build_capability_plan(
                l0, raster_composites, context.get("plot_timeseries") or []
            )

            # Validate only classified spatial scenes against the spatial contract
            for node in capability_plan.spatial_scenes:
                # The immutable node binds the exact raw value. Positional
                # rescans can silently bind a different scene after filtering.
                raw_pkg = node.raw_value
                if raw_pkg is None:
                    spatial_violations.append(
                        f"layer0_source_packages.{node.source_family}"
                        f"[{node.evidence_node_id}]: bound scene is missing"
                    )
                    continue

                d = public_mapping(raw_pkg)
                # If the package already carries all required keys use it directly
                scene_contract = d if all(
                    k in d for k in (
                        "scene_id", "sensor", "acquisition_time", "crs",
                        "transform", "width", "height", "band_refs",
                        "mask_refs", "qa_score",
                    )
                ) else None

                if scene_contract is None:
                    from .geometry.layer0_package_adapter import (
                        adapt_layer0_package_to_scene_candidate,
                    )
                    family_lower = node.source_family.lower()
                    source = (
                        "sentinel1"
                        if ("sentinel1" in family_lower or "s1" in family_lower)
                        else "sentinel2"
                    )
                    candidate = adapt_layer0_package_to_scene_candidate(
                        raw_pkg, source, raster_composites
                    )
                    if not candidate or not candidate.scene_id or not candidate.crs:
                        # Adapter cannot produce a spatial scene from this package
                        spatial_violations.append(
                            f"layer0_source_packages.{node.source_family}"
                            f"[{node.evidence_node_id}]: adapter returned no scene"
                        )
                        continue
                    scene_contract = {
                        "scene_id": candidate.scene_id,
                        "sensor": "S1" if source == "sentinel1" else "S2",
                        "acquisition_time": (
                            candidate.acquisition_datetime.isoformat()
                            if hasattr(candidate.acquisition_datetime, "isoformat")
                            else candidate.acquisition_datetime
                        ),
                        "crs": candidate.crs,
                        "transform": candidate.transform,
                        "width": candidate.width,
                        "height": candidate.height,
                        "band_refs": candidate.band_refs or candidate.band_arrays,
                        "mask_refs": candidate.mask_refs or {},
                        "qa_score": (candidate.qa_metrics or {}).get(
                            "valid_fraction"
                        ),
                    }

                for violation in validate_contract("layer0_to_asmae", scene_contract):
                    spatial_violations.append(
                        f"layer0_source_packages.{node.source_family}"
                        f"[{node.evidence_node_id}]: {violation}"
                    )

        # ── Layer 1 — fatal if present but unreadable ─────────────────────
        l1 = context.get("layer1_context_package")
        if l1 is not None:
            l1_mapping = public_mapping(l1)
            if not l1_mapping:
                fatal_violations.append(
                    "layer1_context_package is not contract-readable"
                )
            else:
                fatal_violations.extend(
                    f"layer1_context_package: {item}"
                    for item in validate_contract("layer1_to_asmae", l1_mapping)
                )

        coarse = context.get("coarse_layer_outputs")
        if coarse is not None:
            coarse_mapping = public_mapping(coarse)
            if not coarse_mapping:
                fatal_violations.append(
                    "coarse_layer_outputs is not contract-readable"
                )
            else:
                fatal_violations.extend(
                    f"coarse_layer_outputs: {item}"
                    for item in validate_contract(
                        "coarse_priors_to_asmae", coarse_mapping
                    )
                )

        return fatal_violations, spatial_violations, capability_plan


    def _serialize_output(self, output: ASMAEOutput) -> Dict[str, Any]:
        """Serialize ASMAEOutput to dict for storage/API.

        V79A: Uses diagnostics to determine status and production_usable.
        """
        diag = output.diagnostics or {}

        # V79A: status override from diagnostics
        if diag.get("status_override"):
            status = diag["status_override"]
        elif diag.get("skeleton"):
            status = "partial"
        elif diag.get("scene_stack_mode") == "no_scenes":
            status = "partial"
        elif diag.get("scene_stack_mode") == "degraded_mean_only":
            status = "partial"
        elif diag.get("production_usable") is False:
            status = "partial"
        else:
            status = "success"

        production_usable = diag.get("production_usable", False)
        layer1_export_allowed = diag.get("layer1_export_allowed", False)
        state_update_allowed = diag.get("state_update_allowed", False)
        weak_label_export_allowed = diag.get("weak_label_export_allowed", False)
        visual_allowed = diag.get("visual_allowed", False)
        diagnostic_only = diag.get("diagnostic_only", True)

        cert = output.certification
        rd = output.resolution_decision
        return {
            "status": status,
            "production_usable": production_usable,
            "layer1_export_allowed": layer1_export_allowed,
            "state_update_allowed": state_update_allowed,
            "weak_label_export_allowed": weak_label_export_allowed,
            "prescription_driver_allowed": bool(diag.get("prescription_driver_allowed", False)),
            "visual_allowed": visual_allowed,
            "diagnostic_only": diagnostic_only,
            "state_availability": diag.get("state_availability", "UNAVAILABLE"),
            "authority_level": diag.get("authority_level", "DIAGNOSTIC_ONLY"),
            "posterior_available": bool(diag.get("posterior_available", False)),
            "schema_version": output.schema_version,
            "plot_id": output.plot_id,
            "run_id": output.run_id,
            "generated_at": output.generated_at.isoformat()
                if output.generated_at else None,
            "resolution_decision": {
                "candidate_resolutions_tested_m": list(rd.candidate_resolutions_tested_m),
                "selected_effective_resolution_m": rd.selected_effective_resolution_m,
                "selected_visual_resolution_m": rd.selected_visual_resolution_m,
                "selected_state_update_resolution_m": rd.selected_state_update_resolution_m,
                "selected_training_resolution_m": rd.selected_training_resolution_m,
                "research_resolution_m": rd.research_resolution_m,
                "safe_for_1m_claim": rd.safe_for_1m_claim,
                "demoted_candidates": list(rd.demoted_candidates),
                "candidate_scores": dict(rd.candidate_scores),
                "reason_codes": dict(rd.reason_codes),
                "resource_plans": dict(rd.resource_plans),
            } if rd else None,
            "raster_maps": output.raster_maps,
            "uncertainty_maps": output.uncertainty_maps,
            "confidence_maps": output.confidence_maps,
            "retrovalidation_maps": output.retrovalidation_maps,
            "bma_maps": output.bma_maps,
            "layer1_raster_composites": getattr(output, "layer1_raster_composites", {}) or {},
            "layer10_surfaces": getattr(output, "layer10_surfaces", {}) or {},
            "microzone_graph_ref": output.microzone_graph_ref,
            "state_timeline_ref": output.state_timeline_ref,
            "observation_operator_refs": output.observation_operator_refs,
            "weak_labels": output.weak_labels,
            "certification": {
                "plot_id": cert.plot_id,
                "certification_level": cert.certification_level,
                "max_certified_resolution_m": cert.max_certified_resolution_m,
                "certification_date": cert.certification_date,
                "retro_score": cert.retro_score,
                "validation_count": cert.validation_count,
                "drift_detected": cert.drift_detected,
                "last_validation_date": cert.last_validation_date,
            } if cert else None,
            "content_hash": output.content_hash(),
            "artifact_instance_hash": output.artifact_instance_hash(),
            "diagnostics": output.diagnostics,
            "provenance": output.provenance,
            "grid_spec": getattr(output, "grid_spec", {}),
            "asmae_evidence_state": getattr(output, "asmae_evidence_state", {}),
            "asmae_feature_pack": getattr(output, "asmae_feature_pack", {}),
            "one_meter_advisory_coverage_pct": diag.get("one_meter_advisory_coverage_pct", 0.0),
            "one_meter_certified_coverage_pct": diag.get("one_meter_certified_coverage_pct", 0.0),
            "model_assisted_2_5m_coverage_pct": diag.get("model_assisted_2_5m_coverage_pct", 0.0),
            "generalized_5m_coverage_pct": diag.get("generalized_5m_coverage_pct", 0.0),
            "one_meter_advisory_mask": diag.get("one_meter_advisory_mask"),
            "model_assisted_2_5m_mask": diag.get("model_assisted_2_5m_mask"),
            "generalized_5m_mask": diag.get("generalized_5m_mask"),
            "effective_resolution_map": diag.get("effective_resolution_map"),
            "approval_reasons_by_cell": diag.get("approval_reasons_by_cell"),
            "asmae_proof": getattr(output, "asmae_proof", {}),
            "plot_state_artifact": getattr(output, "plot_state_artifact", {}),
            "as_of": getattr(output, "as_of", None) or (getattr(output, "plot_state_artifact", {}) or {}).get("as_of"),
            "spatial_evidence_cutoff": getattr(output, "spatial_evidence_cutoff", None) or (getattr(output, "plot_state_artifact", {}) or {}).get("spatial_evidence_cutoff"),
        }

    def _apply_execution_authority(
        self,
        result: Dict[str, Any],
        permissions: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Resolve canonical authority identically for fresh and cached artifacts across all 7 nested targets."""
        from .plot_state import intersect_artifact_authority, normalize_authority_level

        # Never mutate cached or caller-owned dicts (or nested dicts) in place.
        result = copy.deepcopy(result)

        diagnostic_allowed = bool(permissions.get("diagnostic_allowed", False))
        advisory_allowed = diagnostic_allowed and bool(
            permissions.get("advisory_allowed", False)
        )
        production_allowed = bool(permissions.get("production_authority_allowed", False))
        visual_allowed = bool(permissions.get("visual_authority_allowed", False))
        plot_state_pub_allowed = bool(
            permissions.get("plot_state_publication_allowed", False)
        )
        # Training labels require BOTH registry training grant and current
        # production authority; a narrowed cached read cannot leak old labels.
        training_allowed = bool(
            permissions.get("training_export_allowed", False) and production_allowed
        )

        # Preserve immutable scientific content_hash separately from served_projection_hash.
        immutable_content_hash = result.get("content_hash")
        if immutable_content_hash is None:
            immutable_content_hash = result.get("output_content_hash")
        if immutable_content_hash is not None:
            result["content_hash"] = immutable_content_hash
            result["output_content_hash"] = immutable_content_hash

        existing_diag = (
            result.get("diagnostics")
            if isinstance(result.get("diagnostics"), dict)
            else {}
        )
        existing_artifact = (
            result.get("plot_state_artifact")
            if isinstance(result.get("plot_state_artifact"), dict)
            else {}
        )
        test_override_active = bool(
            existing_diag.get("test_override_active", False)
            or (
                isinstance(result.get("asmae_evidence_state"), dict)
                and result["asmae_evidence_state"].get("test_override", False)
            )
        )
        scientific_usable = bool(
            existing_diag.get(
                "scientific_production_usable",
                existing_artifact.get(
                    "production_usable",
                    result.get("production_usable", False),
                ),
            )
        ) and not test_override_active

        eff_prod = bool(result.get("production_usable", False)) and production_allowed and not test_override_active
        eff_layer1 = (
            bool(result.get("layer1_export_allowed", False))
            and production_allowed
            and eff_prod
        )
        eff_state_update = (
            bool(result.get("state_update_allowed", False))
            and production_allowed
            and eff_prod
        )
        eff_weak_label = bool(
            result.get("weak_label_export_allowed", False)
            and training_allowed
            and eff_prod
        )
        eff_prescription = (
            bool(
                result.get(
                    "prescription_driver_allowed",
                    existing_diag.get("prescription_driver_allowed", eff_prod),
                )
            )
            and production_allowed
            and eff_prod
        )
        eff_vis = bool(result.get("visual_allowed", False)) and visual_allowed

        # Target 3: plot_state_artifact (preserving scientific_content_hash)
        artifact = result.get("plot_state_artifact")
        if isinstance(artifact, dict) and artifact:
            artifact = intersect_artifact_authority(
                artifact,
                production_allowed=production_allowed and eff_prod,
                scientific_production_usable=scientific_usable,
            )
            if not diagnostic_allowed and not eff_prod:
                artifact["authority_level"] = "NONE"
                artifact["served_authority_level"] = "NONE"
                artifact["production_usable"] = False
                artifact["served_production_usable"] = False
            result["plot_state_artifact"] = artifact
            if artifact.get("production_usable") is False:
                eff_prod = False
                eff_layer1 = False
                eff_state_update = False
                eff_weak_label = False
                eff_prescription = False
            resolved_state_availability = artifact.get(
                "state_availability", result.get("state_availability", "UNAVAILABLE")
            )
            resolved_authority_level = normalize_authority_level(
                artifact.get("authority_level"), default="NONE"
            )
            resolved_posterior_available = bool(artifact.get("posterior"))
        else:
            resolved_state_availability = result.get(
                "state_availability", "UNAVAILABLE"
            )
            raw_auth = result.get("authority_level")
            if raw_auth is None and isinstance(result.get("asmae_evidence_state"), dict):
                raw_auth = result["asmae_evidence_state"].get("authority_level")
            norm_auth = normalize_authority_level(
                raw_auth,
                default=(
                    "PRODUCTION"
                    if eff_prod
                    else ("DIAGNOSTIC" if diagnostic_allowed else "NONE")
                ),
            )
            if not eff_prod and norm_auth in (
                "PRODUCTION",
                "RETROVALIDATED",
                "CERTIFIED",
                "MODEL_ASSISTED",
                "SCOUTING",
            ):
                norm_auth = "DIAGNOSTIC" if diagnostic_allowed else "NONE"
            if not diagnostic_allowed and not eff_prod:
                norm_auth = "NONE"
            resolved_authority_level = norm_auth
            resolved_posterior_available = bool(
                result.get("posterior_available", False)
            )

        # Target 1: Top-level authority flags and normalized authority_level
        result["production_usable"] = eff_prod
        result["layer1_export_allowed"] = eff_layer1
        result["state_update_allowed"] = eff_state_update
        result["weak_label_export_allowed"] = eff_weak_label
        result["prescription_driver_allowed"] = eff_prescription
        result["visual_allowed"] = eff_vis
        result["diagnostic_only"] = not eff_prod
        result["advisory_allowed"] = advisory_allowed
        result["plot_state_publication_allowed"] = plot_state_pub_allowed
        result["state_availability"] = resolved_state_availability
        result["authority_level"] = resolved_authority_level
        result["posterior_available"] = resolved_posterior_available

        # Target 2: Weak labels purge
        if not eff_weak_label:
            result["weak_labels"] = []

        # Target 4: ALL nested flags in asmae_evidence_state
        evidence = result.get("asmae_evidence_state")
        if isinstance(evidence, dict):
            evidence["production_usable"] = eff_prod
            evidence["diagnostic_only"] = not eff_prod
            evidence["authority"] = (
                "production"
                if eff_prod
                else ("diagnostic" if diagnostic_allowed else "none")
            )
            evidence["authority_level"] = resolved_authority_level
            evidence["state_availability"] = resolved_state_availability
            evidence["posterior_available"] = resolved_posterior_available
            evidence["state_update_allowed"] = (
                bool(evidence.get("state_update_allowed", eff_state_update))
                and eff_state_update
            )
            evidence["layer1_export_allowed"] = (
                bool(evidence.get("layer1_export_allowed", eff_layer1))
                and eff_layer1
            )
            evidence["prescription_driver_allowed"] = (
                bool(evidence.get("prescription_driver_allowed", eff_prescription))
                and eff_prescription
            )
            evidence["scientific_surface_allowed"] = (
                bool(evidence.get("scientific_surface_allowed", eff_prod))
                and eff_prod
            )
            evidence["current_1m_approval_allowed"] = (
                bool(evidence.get("current_1m_approval_allowed", False))
                and eff_prod
            )
            evidence["visualization_allowed"] = (
                bool(evidence.get("visualization_allowed", eff_vis))
                and eff_vis
            )
            evidence["composite_advisory_allowed"] = (
                bool(evidence.get("composite_advisory_allowed", advisory_allowed))
                and advisory_allowed
            )
            if not eff_vis:
                evidence["real_asmae_evidence"] = False
                evidence["spatial_posterior_available"] = False
                evidence["visual_fusion_allowed"] = False

        # Target 5: diagnostics
        diagnostics = result.get("diagnostics")
        if isinstance(diagnostics, dict):
            diagnostics["production_usable"] = eff_prod
            diagnostics["layer1_export_allowed"] = eff_layer1
            diagnostics["state_update_allowed"] = eff_state_update
            diagnostics["weak_label_export_allowed"] = eff_weak_label
            diagnostics["visual_allowed"] = eff_vis
            diagnostics["diagnostic_only"] = not eff_prod
            diagnostics["prescription_driver_allowed"] = eff_prescription
            diagnostics["authority_level"] = resolved_authority_level
            diagnostics["state_availability"] = resolved_state_availability
            diagnostics["posterior_available"] = resolved_posterior_available
            diagnostics["authority_resolution"] = {
                "permission_contract_version": permissions.get(
                    "permission_contract_version"
                ),
                "authority_phase": permissions.get("authority_phase"),
                "rollout_state": permissions.get("rollout_state"),
                "resolved_on_serve": True,
            }

        # Target 6: asmae_feature_pack.feature_status[k]['usable_for_field_approval']
        feature_pack = result.get("asmae_feature_pack")
        if isinstance(feature_pack, dict):
            feature_status = feature_pack.get("feature_status")
            if isinstance(feature_status, dict):
                for _feat_key, feat_entry in feature_status.items():
                    if isinstance(feat_entry, dict):
                        feat_entry["usable_for_field_approval"] = bool(
                            feat_entry.get("usable_for_field_approval", False)
                            and eff_prod
                        )
                        if not advisory_allowed and "usable_for_advisory" in feat_entry:
                            feat_entry["usable_for_advisory"] = False

        # Compute served_projection_hash separately from immutable output_content_hash
        projection_payload = {
            "output_content_hash": str(
                result.get("content_hash")
                or result.get("output_content_hash")
                or ""
            ),
            "authority_level": resolved_authority_level,
            "state_availability": resolved_state_availability,
            "production_usable": eff_prod,
            "diagnostic_only": not eff_prod,
            "layer1_export_allowed": eff_layer1,
            "state_update_allowed": eff_state_update,
            "weak_label_export_allowed": eff_weak_label,
            "prescription_driver_allowed": eff_prescription,
            "visual_allowed": eff_vis,
            "advisory_allowed": advisory_allowed,
            "plot_state_publication_allowed": plot_state_pub_allowed,
            "plot_state_served_projection_hash": (
                result["plot_state_artifact"].get("served_projection_hash")
                if isinstance(result.get("plot_state_artifact"), dict)
                else None
            ),
            "permission_contract_version": permissions.get(
                "permission_contract_version"
            ),
            "authority_phase": permissions.get("authority_phase"),
            "rollout_state": permissions.get("rollout_state"),
        }
        served_projection_hash = hashlib.sha256(
            json.dumps(projection_payload, sort_keys=True, default=str, allow_nan=False).encode("utf-8")
        ).hexdigest()
        result["served_projection_hash"] = served_projection_hash

        # Target 7: asmae_proof.authority_proof
        proof = result.get("asmae_proof")
        if isinstance(proof, dict):
            proof["authority_level"] = resolved_authority_level
            proof["state_availability"] = resolved_state_availability
            auth_proof = proof.get("authority_proof")
            if not isinstance(auth_proof, dict):
                auth_proof = {}
                proof["authority_proof"] = auth_proof
            auth_proof["final_authority"] = resolved_authority_level
            auth_proof["scientific_production_usable"] = scientific_usable
            auth_proof["production_authority_allowed"] = production_allowed
            auth_proof["field_approval_allowed"] = eff_prod
            auth_proof["prescription_driver_allowed"] = eff_prescription
            auth_proof["visual_authority_allowed"] = visual_allowed
            auth_proof["visual_allowed"] = eff_vis
            auth_proof["served_projection_hash"] = served_projection_hash
            if isinstance(result.get("plot_state_artifact"), dict) and result["plot_state_artifact"]:
                art = result["plot_state_artifact"]
                auth_proof["plot_state_content_hash"] = (
                    art.get("scientific_content_hash") or art.get("content_hash")
                )
                if art.get("served_projection_hash"):
                    auth_proof["plot_state_served_projection_hash"] = art[
                        "served_projection_hash"
                    ]

        result["execution_permissions"] = dict(permissions)
        result["authority_resolved_at"] = datetime.now(timezone.utc).isoformat()
        return result

    def _generate_pseudo_scenes(self, plot_id: str, run_id: str, raster_composites: dict, start_date, end_date) -> dict:
        """BC.10.13 — Generates proxy scene packages from valid raster composites.

        HARD RULES:
        1. If NDVI composite is missing or empty → returns no S2 packages.
        2. If SAR composite is missing or empty  → returns no S1 packages.
        3. No constant band arrays (0.1, 0.15, 0.2, 0.25, 0.3, 0.35).
        4. Only bands derivable from available composites are written.
        5. NIR/RED reconstruction requires NDVI composite + fixed NIR anchor.
           NDVI alone cannot uniquely reconstruct reflectance anchors; using
           a fixed NIR ≈ 0.40 is explicitly acknowledged as an approximation.
        """
        import numpy as np
        import os
        from types import SimpleNamespace
        from datetime import datetime, timedelta, timezone
        from layer0.archive.raster_store import RasterStore

        ndvi_data = raster_composites.get("NDVI") or raster_composites.get("NDVI_CLEAN") or {}
        pixel_array = ndvi_data.get("pixel_array") or ndvi_data.get("values")

        # RULE 1 — no NDVI → no S2 packages at all.
        have_ndvi = (
            pixel_array
            and isinstance(pixel_array, list)
            and len(pixel_array) > 0
            and isinstance(pixel_array[0], list)
            and len(pixel_array[0]) > 0
        )

        pseudo_dir = os.path.join(
            "services", "agribrain", "artifacts", "pseudo_scenes",
            f"{plot_id}_{run_id}"
        )
        raster_store = RasterStore()
        end_dt = datetime.combine(end_date, datetime.min.time(), timezone.utc)

        # ── S2 pseudo packages ──────────────────────────────────────────────
        s2_packages = []
        if have_ndvi:
            H = len(pixel_array)
            W = len(pixel_array[0])
            grid_spec = ndvi_data.get("grid_spec") or {}

            ndvi_arr = np.clip(np.array(pixel_array, dtype=np.float32), -0.99, 0.99)

            # Do not fabricate fake optical bands (B04/B08) from NDVI (BC.10.17 P0.10)
            bands_s2: dict[str, np.ndarray] = {
                "ndvi": ndvi_arr,
            }

            ndmi_data = raster_composites.get("NDMI") or {}
            ndmi_pixel = ndmi_data.get("pixel_array") or ndmi_data.get("values")
            if (ndmi_pixel and isinstance(ndmi_pixel, list)
                    and len(ndmi_pixel) == H and isinstance(ndmi_pixel[0], list)
                    and len(ndmi_pixel[0]) == W):
                ndmi_arr = np.clip(np.array(ndmi_pixel, dtype=np.float32), -0.99, 0.99)
                bands_s2["ndmi"] = ndmi_arr

            qual_data = raster_composites.get("QUALITY") or {}
            qual_pixel = qual_data.get("pixel_array") or qual_data.get("values")
            if (qual_pixel and isinstance(qual_pixel, list)
                    and len(qual_pixel) == H and isinstance(qual_pixel[0], list)
                    and len(qual_pixel[0]) == W):
                bands_s2["SCL"] = np.array(qual_pixel, dtype=np.float32)

            os.makedirs(pseudo_dir, exist_ok=True)

            # One aggregate composite is one independent observation. Its
            # timestamp is an as-of time, never an invented acquisition date.
            for i in range(1):
                scene_id = "composite_observation_s2"
                acq_dt = end_dt

                local_refs: dict[str, str] = {}
                for b_name, arr_data in bands_s2.items():
                    path = os.path.join(pseudo_dir, f"{scene_id}_{b_name}.npz")
                    raster_store.save_band(path, arr_data)
                    local_refs[b_name] = path

                metadata = SimpleNamespace(
                    scene_id=scene_id,
                    acquisition_datetime=acq_dt,
                    crs=grid_spec.get("crs", "EPSG:4326"),
                    band_list=list(bands_s2.keys()),
                    width=W,
                    height=H,
                    transform=grid_spec.get("transform", (0.0, 10.0, 0.0, 0.0, 0.0, -10.0)),
                    temporal_basis="aggregate",
                    independent_observation_count=1,
                )
                qa = SimpleNamespace(
                    quality_class=SimpleNamespace(value="good"),
                    valid_fraction=1.0,
                    usable=True,
                )
                pkg = SimpleNamespace(
                    metadata=metadata,
                    source_reality="raster_composite_proxy",
                    packets=[{
                        "cloud_cover": 0.0,
                        "data_status": "composite_derived",
                        "source_reality": "raster_composite_proxy",
                        "usable": True,
                        "usable_for_1m_approval": False,
                        "diagnostic_only": True,
                        "temporal_basis": "aggregate",
                        "independent_observation_count": 1,
                        "ndvi_mean": float(np.mean(ndvi_arr)),
                        "ndmi_mean": float(np.mean(np.array(ndmi_pixel, dtype=np.float32)) if ndmi_pixel else 0.0),
                    }],
                    qa=qa,
                    local_cache_refs=local_refs,
                    cloud_cover=0.0,
                    production_usable=False,
                    diagnostic_only=True,
                    real_provider_product=False,
                )
                s2_packages.append(pkg)

        # ── S1 pseudo packages ──────────────────────────────────────────────
        s1_packages = []
        sar_data = raster_composites.get("SAR") or {}
        sar_pixel = sar_data.get("pixel_array") or sar_data.get("values")

        # RULE 2 — no SAR composite → no S1 packages.
        have_sar = (
            sar_pixel
            and isinstance(sar_pixel, list)
            and len(sar_pixel) > 0
            and isinstance(sar_pixel[0], list)
            and len(sar_pixel[0]) > 0
        )
        if have_sar:
            Hs = len(sar_pixel)
            Ws = len(sar_pixel[0])
            sar_gs = sar_data.get("grid_spec") or {}
            vv_arr = np.array(sar_pixel, dtype=np.float32)

            os.makedirs(pseudo_dir, exist_ok=True)

            for i in range(1):
                scene_id = "composite_observation_s1"
                acq_dt = end_dt

                local_refs = {}
                for b_name, arr_data in {"VV": vv_arr}.items():
                    path = os.path.join(pseudo_dir, f"{scene_id}_{b_name}.npz")
                    raster_store.save_band(path, arr_data)
                    local_refs[b_name] = path

                metadata = SimpleNamespace(
                    scene_id=scene_id,
                    acquisition_datetime=acq_dt,
                    crs=sar_gs.get("crs", "EPSG:4326"),
                    band_list=["VV"],
                    width=Ws,
                    height=Hs,
                    transform=sar_gs.get("transform", (0.0, 10.0, 0.0, 0.0, 0.0, -10.0)),
                    temporal_basis="aggregate",
                    independent_observation_count=1,
                )
                qa = SimpleNamespace(
                    quality_class=SimpleNamespace(value="good"),
                    valid_fraction=1.0,
                    usable=True,
                )
                pkg = SimpleNamespace(
                    metadata=metadata,
                    source_reality="raster_composite_proxy",
                    packets=[{
                        "data_status": "composite_derived",
                        "source_reality": "raster_composite_proxy",
                        "usable": True,
                        "usable_for_1m_approval": False,
                        "diagnostic_only": True,
                        "temporal_basis": "aggregate",
                        "independent_observation_count": 1,
                        "vv_db_mean": float(np.mean(vv_arr)),
                    }],
                    qa=qa,
                    local_cache_refs=local_refs,
                    production_usable=False,
                    diagnostic_only=True,
                    real_provider_product=False,
                )
                s1_packages.append(pkg)

        return {
            "experimental_s2_proxy": s2_packages,
            "experimental_s1_proxy": s1_packages,
        }

    def _progressive_visual_fallback_output(
        self, inp: ASMAEInput, context: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Return structured unavailability; never fabricate a fallback grid."""
        logger.info("ASMAE quick visual unavailable for plot %s", inp.plot_id)
        now_str = datetime.now(timezone.utc).isoformat()
        latest_snapshot = (
            context.get("latest_certified_snapshot_ref")
            or (getattr(inp, "archive_posterior", {}) or {}).get("artifact_ref")
        )
        failure_reason = context.get(
            "asmae_failure_reason", "asmae_quick_visual_timeout"
        )
        identity = {
            "plot_id": inp.plot_id,
            "run_id": inp.run_id,
            "reason": failure_reason,
            "latest_certified_snapshot_ref": latest_snapshot,
        }
        content_hash = hashlib.sha256(
            json.dumps(identity, sort_keys=True, default=str, allow_nan=False).encode("utf-8")
        ).hexdigest()
        return {
            "status": "unavailable",
            "production_usable": False,
            "layer1_export_allowed": False,
            "state_update_allowed": False,
            "weak_label_export_allowed": False,
            "visual_allowed": False,
            "diagnostic_only": True,
            "state_availability": "UNAVAILABLE",
            "authority_level": "NONE",
            "posterior_available": False,
            "schema_version": "asmae_v3_resilient_evidence_chain",
            "plot_id": inp.plot_id,
            "run_id": inp.run_id,
            "generated_at": now_str,
            "resolution_decision": None,
            "raster_maps": {},
            "uncertainty_maps": {},
            "confidence_maps": {},
            "retrovalidation_maps": {},
            "bma_maps": {},
            "layer1_raster_composites": {},
            "layer10_surfaces": {},
            "microzone_graph_ref": "",
            "state_timeline_ref": "",
            "observation_operator_refs": [],
            "weak_labels": [],
            "certification": None,
            "content_hash": content_hash,
            "artifact_instance_hash": hashlib.sha256(
                f"{inp.plot_id}_{inp.run_id}".encode("utf-8")
            ).hexdigest(),
            "diagnostics": {
                "progressive_fallback": False,
                "synthetic_raster_emitted": False,
                "fallback_reason": failure_reason,
                "production_usable": False,
                "visual_allowed": False,
                "diagnostic_only": True,
                "posterior_available": False,
                "state_availability": "UNAVAILABLE",
                "stage_status": {
                    "current_scene_assimilation": "failed",
                    "plot_level_state": "unavailable",
                    "spatial_raster": "unavailable",
                },
                "latest_certified_snapshot_ref": latest_snapshot,
                "refresh_job_status": context.get(
                    "asmae_refresh_job_status", "not_queued"
                ),
            },
            "provenance": {
                "completed_at": now_str,
                "failure_stages": context.get(
                    "asmae_failure_stages", [failure_reason]
                ),
            },
            "grid_spec": {},
            "one_meter_advisory_coverage_pct": 0.0,
            "one_meter_certified_coverage_pct": 0.0,
            "model_assisted_2_5m_coverage_pct": 0.0,
            "generalized_5m_coverage_pct": 0.0,
            "one_meter_advisory_mask": None,
            "model_assisted_2_5m_mask": None,
            "generalized_5m_mask": None,
            "effective_resolution_map": None,
            "approval_reasons_by_cell": None,
            "cache_status": "miss",
            "cache_source_run_id": None,
            "cache_key": get_asmae_cache_key(
                inp, **_resolve_scope_kwargs(inp, context)
            ),
            "original_generated_at": now_str,
            "current_served_at": now_str,
            "asmae_evidence_state": {
                "state": "unavailable",
                "state_availability": "UNAVAILABLE",
                "scene_stack_mode": "unavailable",
                "posterior_available": False,
                "production_usable": False,
                "current_spatial_assimilation": False,
                "real_asmae_evidence": False,
                "allowed_outputs": [],
                "reason": failure_reason,
                "authority": "none",
            },
            "asmae_feature_pack": {"state_proof": []},
            "asmae_proof": {
                "state_availability": "UNAVAILABLE",
                "authority_level": "NONE",
                "synthetic_raster_emitted": False,
                "feature_proof": {
                    "requested": [],
                    "available": [],
                    "assimilated": [],
                    "missing": [],
                    "drop_reasons": {"spatial_raster": failure_reason},
                },
            },
        }

    @staticmethod
    def _job_namespace(plot_id: str, context: Dict[str, Any]) -> PlotNamespace:
        return _coerce_namespace(
            context.get("plot_namespace") or plot_id,
            tenant_id=str(context.get("tenant_id") or ""),
            farm_id=str(context.get("farm_id") or ""),
        )

    def _run_background_standard_asmae(
        self,
        namespace: PlotNamespace,
        run_id: str,
        context: Dict[str, Any],
    ):
        """Persist and enqueue a restart-recoverable external standard job."""
        from .background_jobs import enqueue_standard_job

        namespace = _coerce_namespace(namespace)
        plot_id = namespace.plot_id
        prepared_context, plan = prepare_capability_execution_context(context)

        if plan.spatial_scene_count == 0:
            return {
                "job_id": None,
                "plot_id": plot_id,
                "run_id": run_id,
                "status": "not_eligible",
                "stage": "spatial_eligibility_preflight",
                "terminal": True,
                "reason": "NOT_ELIGIBLE_NO_EXECUTABLE_SPATIAL_SCENE",
                "failure_code": "NOT_ELIGIBLE_NO_EXECUTABLE_SPATIAL_SCENE",
                "retry_classification": "acquisition_required",
                "retry_eligible": False,
                "acquisition_required": True,
                "temporal_diagnostic_available": bool(
                    plan.temporal_observation_count
                    or plan.composite_rasters
                ),
                "capability_plan_hash": plan.plan_hash(),
                "execution_plan_hash": plan.execution_plan_hash(),
                "quarantine_ledger_hash": plan.quarantine_ledger_hash(),
                "accepted_spatial_scene_count": 0,
            }

        return enqueue_standard_job(
            namespace=namespace,
            run_id=run_id,
            context=prepared_context,
            config=self.config,
        )

    def _serve_quick_visual(
        self,
        inp: ASMAEInput,
        context: Dict[str, Any],
        permissions: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Serve a completed snapshot or a cheap, strictly non-spatial state."""
        from .snapshot_store import load_latest_snapshot
        from .background_jobs import latest_compatible_job, latest_job_for_plot
        from .job_manifest import JOB_RUNNER_CONTRACT_VERSION
        from .spatial_supersession import (
            attach_spatial_supersession,
            build_spatial_supersession_state,
            spatial_refresh_block_reason,
        )

        refresh = None
        scope_kwargs = _resolve_scope_kwargs(inp, context)
        scope_tenant_id = scope_kwargs.get("tenant_id")
        scope_farm_id = scope_kwargs.get("farm_id")
        scope_valid_time = scope_kwargs.get("valid_time")
        scope_knowledge_cutoff = scope_kwargs.get("knowledge_cutoff_time")
        k_dt = (
            _parse_utc_timestamp(scope_knowledge_cutoff)
            if scope_knowledge_cutoff is not None
            else None
        )

        expected_snapshot_id = str(
            context.get("expected_asmae_snapshot_id", "") or ""
        )
        candidate_snapshot = None
        if expected_snapshot_id and inp.plot_id and inp.geometry_hash:
            from .snapshot_store import load_snapshot_exact
            try:
                candidate_snapshot = load_snapshot_exact(
                    plot_id=inp.plot_id,
                    geometry_hash=inp.geometry_hash,
                    snapshot_id=expected_snapshot_id,
                    tenant_id=scope_tenant_id,
                    farm_id=scope_farm_id,
                    valid_time=scope_valid_time,
                    knowledge_cutoff_time=scope_knowledge_cutoff,
                )
            except Exception:
                candidate_snapshot = None
        if candidate_snapshot is None:
            candidate_snapshot = load_latest_snapshot(
                inp.plot_id,
                geometry_hash=inp.geometry_hash or None,
                tenant_id=scope_tenant_id,
                farm_id=scope_farm_id,
                valid_time=scope_valid_time,
                knowledge_cutoff_time=scope_knowledge_cutoff,
            )
        snapshot = candidate_snapshot
        if (
            snapshot
            and str(snapshot.get("geometry_hash") or "")
            != str(inp.geometry_hash or "")
        ):
            snapshot = None
        # Enforce bitemporal cutoff evidence_cutoff_at <= K directly on served snapshots
        if snapshot is not None and scope_knowledge_cutoff is not None:
            if k_dt is None:
                snapshot = None
            else:
                snap_art = (
                    snapshot.get("plot_state_artifact")
                    if isinstance(snapshot.get("plot_state_artifact"), dict)
                    else {}
                )
                snap_replay_qp = (
                    (snapshot.get("bitemporal_replay_receipt") or {}).get("query_parameters")
                    if isinstance(snapshot.get("bitemporal_replay_receipt"), dict)
                    else {}
                )
                snap_replay_qp = snap_replay_qp if isinstance(snap_replay_qp, dict) else {}
                cutoff_candidates = [
                    snapshot.get("evidence_cutoff_at"),
                    snapshot.get("spatial_evidence_cutoff"),
                    snapshot.get("knowledge_cutoff_time"),
                    snapshot.get("as_of"),
                    snap_art.get("evidence_cutoff_at"),
                    snap_art.get("spatial_evidence_cutoff"),
                    snap_art.get("as_of"),
                    snap_replay_qp.get("knowledge_cutoff_time"),
                ]
                observed_ts = False
                cutoff_valid = True
                for raw_ts in cutoff_candidates:
                    if raw_ts is None or str(raw_ts).strip() == "":
                        continue
                    parsed_ts = _parse_utc_timestamp(raw_ts)
                    if parsed_ts is None or parsed_ts > k_dt:
                        cutoff_valid = False
                        break
                    observed_ts = True
                if not observed_ts or not cutoff_valid:
                    snapshot = None

        compatible_job = latest_compatible_job(
            self._job_namespace(inp.plot_id, context),
            geometry_hash=inp.geometry_hash,
            capability_plan_hash=str(context.get("capability_plan_hash", "")),
            worker_contract_version=JOB_RUNNER_CONTRACT_VERSION,
        )
        reintegration_snapshot = bool(
            context.get("asmae_worker_reintegration") is True
            and expected_snapshot_id
            and snapshot
            and str(snapshot.get("snapshot_id", "")) == expected_snapshot_id
        )
        if not (
            snapshot
            and (
                reintegration_snapshot
                or (
                    compatible_job
                    and compatible_job.get("status") == "completed"
                    and str(compatible_job.get("final_snapshot_id", ""))
                    == str(snapshot.get("snapshot_id", ""))
                )
            )
        ):
            # Plot snapshots from older evidence/worker contracts are never
            # presented as current completed ASMAE results.
            snapshot = None
        max_age_days = float(self.config.get("asmae_snapshot_max_age_days", 1.0))
        if snapshot is not None:
            result = copy.deepcopy(snapshot)
            artifact = dict(result.get("plot_state_artifact") or {})
            if k_dt is not None:
                # During bitemporal replay, evaluate staleness relative to K
                # rather than wall-clock datetime.now().
                snap_ref_dt = None
                for ref_candidate in (
                    result.get("evidence_cutoff_at"),
                    artifact.get("evidence_cutoff_at"),
                    result.get("spatial_evidence_cutoff"),
                    artifact.get("spatial_evidence_cutoff"),
                    artifact.get("as_of"),
                    result.get("as_of"),
                    result.get("snapshot_published_at"),
                    result.get("generated_at"),
                ):
                    snap_ref_dt = _parse_utc_timestamp(ref_candidate)
                    if snap_ref_dt is not None:
                        break
                if snap_ref_dt is not None:
                    age = max(0.0, (k_dt - snap_ref_dt).total_seconds() / 86400.0)
                else:
                    age = None
                result["snapshot_age_days"] = age
                result["snapshot_staleness_reference_time"] = k_dt.isoformat()
            else:
                age = result.get("snapshot_age_days")
            stale = not isinstance(age, (int, float)) or float(age) > max_age_days
            if stale and artifact:
                artifact["state_availability"] = "LAST_KNOWN_GOOD_STALE"
                artifact["current_spatial_assimilation"] = False
                artifact["production_usable"] = False
                artifact["stale_age_days"] = age
                artifact["reason"] = "latest_known_good_snapshot_is_stale"
                from .plot_state import intersect_artifact_authority
                artifact = intersect_artifact_authority(
                    artifact,
                    production_allowed=False,
                    scientific_production_usable=False,
                )
                result["plot_state_artifact"] = artifact
                result["state_availability"] = "LAST_KNOWN_GOOD_STALE"
                result["authority_level"] = artifact["authority_level"]
                result["production_usable"] = False
                result["state_update_allowed"] = False
                result["layer1_export_allowed"] = False
                result["weak_label_export_allowed"] = False
                result["snapshot_status"] = "stale"
            if stale or context.get("force_asmae_refresh"):
                refresh = self._run_background_standard_asmae(
                    self._job_namespace(inp.plot_id, context), inp.run_id, context
                )
            # A request may reference an immutable snapshot, but cannot rename
            # the execution that produced it.
            result["publication_run_id"] = result.get("run_id")
            result["request_run_id"] = inp.run_id
            result["quick_visual_source"] = "completed_snapshot"
            result["refresh_job"] = refresh
            active_job = latest_job_for_plot(
                self._job_namespace(inp.plot_id, context)
            )
            attach_spatial_supersession(
                result,
                build_spatial_supersession_state(
                    current_result=result,
                    candidate_snapshot=candidate_snapshot,
                    active_job=active_job,
                    current_geometry_hash=inp.geometry_hash,
                    snapshot_accepted=True,
                    snapshot_stale=stale,
                ),
            )
            if "bitemporal_replay_receipt" in context:
                result["bitemporal_replay_receipt"] = context["bitemporal_replay_receipt"]
            return self._apply_execution_authority(result, permissions)

        # No completed snapshot exists. Compute only the inexpensive resilient
        # plot posterior; this path cannot construct operators, a graph, or a
        # raster.
        from .provenance import ASMAEProvenance

        provenance = ASMAEProvenance(
            run_id=inp.run_id,
            plot_id=inp.plot_id,
            geometry_hash=inp.geometry_hash,
            mode="quick_visual",
            started_at=datetime.now(timezone.utc),
        )
        refresh = self._run_background_standard_asmae(
            self._job_namespace(inp.plot_id, context), inp.run_id, context
        )
        durable_job = latest_job_for_plot(
            self._job_namespace(inp.plot_id, context)
        )
        refresh_status = str((refresh or {}).get("status", "") or (durable_job or {}).get("status", ""))
        refresh_truth = refresh or durable_job
        if refresh_status in ("failed", "degraded", "error"):
            self._engine._spatial_block_reason = "spatial_refresh_failed"
            self._engine._spatial_refresh_failure_code = str(
                (refresh or {}).get("failure_code") or (refresh or {}).get("reason") or (durable_job or {}).get("error") or "failed"
            )
        else:
            self._engine._spatial_block_reason = spatial_refresh_block_reason(
                refresh_truth
            )

        output = self._engine._no_scene_output(inp, provenance, None)
        result = self._serialize_output(output)
        result["quick_visual_source"] = "resilient_plot_state"
        result["snapshot_status"] = "missing"
        result["refresh_job"] = refresh
        result["cache_status"] = "bypass"
        result["current_served_at"] = datetime.now(timezone.utc).isoformat()
        attach_spatial_supersession(
            result,
            build_spatial_supersession_state(
                current_result=result,
                candidate_snapshot=candidate_snapshot,
                active_job=refresh_truth,
                current_geometry_hash=inp.geometry_hash,
                snapshot_accepted=False,
            ),
        )
        if "bitemporal_replay_receipt" in context:
            result["bitemporal_replay_receipt"] = context["bitemporal_replay_receipt"]
        return self._apply_execution_authority(result, permissions)




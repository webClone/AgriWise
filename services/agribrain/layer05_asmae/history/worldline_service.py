"""Legacy Worldline Service Adapter (Deprecated).

DEPRECATION WARNING: Canonical worldline ownership moved to:
    services.agribrain.world_model.canonical_worldline.CanonicalWorldlineService

This module remains as a thin delegating adapter for backward compatibility.

Delegation rules enforced:
  1. One-way delegation only to CanonicalWorldlineService.
  2. Does NOT calculate event IDs internally.
  3. Does NOT maintain its own sequence or latest head.
  4. Does NOT perform dual writes.
  5. Does NOT modify payloads.
  6. Does NOT accept caller-supplied canonical event IDs.
  7. Does NOT silently fall back to legacy implementation.

Lifecycle plan:
  R5.0: Adapter introduced, all writes canonical.
  R5.1: Internal callers migrated.
  R5.2: External import warnings become errors in tests.
  R5.3: Adapter removed after artifact compatibility review.
"""

from __future__ import annotations

import logging
import math
import warnings
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

try:
    from services.agribrain.world_model.canonical_worldline import (
        CANONICAL_WORLDLINE_ROOT,
        WORLDLINE_CONTRACT_VERSION,
        CanonicalWorldlineService,
        WorldlineEventProposal,
        ConcurrencyConflictError,
        CAS_UNSET,
        _canonical_geometry_key,
        _public,
        _resolve_effective_farm_id,
        _resolve_raw_geometry,
        _stable,
        _validate_and_resolve_worldline_scope,
    )
except ImportError:
    try:
        from world_model.canonical_worldline import (
            CANONICAL_WORLDLINE_ROOT,
            WORLDLINE_CONTRACT_VERSION,
            CanonicalWorldlineService,
            WorldlineEventProposal,
            ConcurrencyConflictError,
            CAS_UNSET,
            _canonical_geometry_key,
            _public,
            _resolve_effective_farm_id,
            _resolve_raw_geometry,
            _stable,
            _validate_and_resolve_worldline_scope,
        )
    except ImportError:
        from ...world_model.canonical_worldline import (
            CANONICAL_WORLDLINE_ROOT,
            WORLDLINE_CONTRACT_VERSION,
            CanonicalWorldlineService,
            WorldlineEventProposal,
            ConcurrencyConflictError,
            CAS_UNSET,
            _canonical_geometry_key,
            _public,
            _resolve_effective_farm_id,
            _resolve_raw_geometry,
            _stable,
            _validate_and_resolve_worldline_scope,
        )
from ..config import (
    AUTHORITY_CONTRACT_VERSION,
    STATE_SCHEMA_VERSION,
)

logger = logging.getLogger(__name__)

# Keep for backward compatibility of constants
WORLDLINE_ROOT = CANONICAL_WORLDLINE_ROOT


class PlotWorldlineService:
    """Delegating adapter for PlotWorldlineService (DEPRECATED).

    Delegates all reads and writes to CanonicalWorldlineService.
    Does not maintain separate state or perform dual writes.
    """

    def __init__(
        self,
        root: Optional[Path] = None,
        *,
        durable_anchor_root: Optional[Path] = None,
        require_durable_anchor: Optional[bool] = None,
        require_complete_scope: bool = False,
    ) -> None:
        warnings.warn(
            "layer05_asmae.history.worldline_service.PlotWorldlineService is deprecated. "
            "Use services.agribrain.world_model.canonical_worldline.CanonicalWorldlineService.",
            DeprecationWarning,
            stacklevel=2,
        )
        self._canonical = CanonicalWorldlineService(
            root=root,
            durable_anchor_root=durable_anchor_root,
            require_durable_anchor=require_durable_anchor,
            require_complete_scope=require_complete_scope,
        )
        self.root = self._canonical.root

    def _head_path(
        self,
        plot_id: str,
        tenant_id: str = "default_tenant",
        namespace: str = "default",
    ) -> Path:
        return self._canonical._head_path(plot_id, tenant_id, namespace)

    def _event_path(
        self,
        plot_id: str,
        event_id: str,
        tenant_id: str = "default_tenant",
        namespace: str = "default",
    ) -> Path:
        return self._canonical._event_path(plot_id, event_id, tenant_id, namespace)

    def load_head(
        self,
        plot_id: str,
        tenant_id: str = "default_tenant",
        namespace: str = "default",
    ) -> Dict[str, Any]:
        """Delegate head read to canonical service."""
        return self._canonical.load_head(plot_id, tenant_id, namespace)

    def load_event(
        self,
        plot_id: str,
        event_id: str,
        tenant_id: str = "default_tenant",
        namespace: str = "default",
    ) -> Dict[str, Any]:
        """Delegate event read to canonical service."""
        return self._canonical.load_event(plot_id, event_id, tenant_id, namespace)

    def load_all_events(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> List[Dict[str, Any]]:
        """Delegate event journal scan to canonical service."""
        return self._canonical.load_all_events(*args, **kwargs)

    def select_eligible_events(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> List[Dict[str, Any]]:
        """Delegate bitemporal event selection to canonical service."""
        return self._canonical.select_eligible_events(*args, **kwargs)

    def latest_eligible_payload(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> Optional[Dict[str, Any]]:
        """Delegate bitemporal latest payload lookup to canonical service."""
        return self._canonical.latest_eligible_payload(*args, **kwargs)

    def load_latest_hydraulic_checkpoint(
        self,
        plot_id: str,
        tenant_id: str = "default_tenant",
        namespace: str = "default",
        cycle_id: Optional[str] = None,
        geometry_version: Optional[str] = None,
        *,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Delegate hydraulic checkpoint read to canonical service."""
        return self._canonical.load_latest_hydraulic_checkpoint(
            plot_id,
            tenant_id,
            namespace,
            cycle_id=cycle_id,
            geometry_version=geometry_version,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
        )

    def save_hydraulic_checkpoint(
        self,
        *,
        plot_id: str,
        checkpoint_id: str,
        checkpoint_payload: Dict[str, Any],
        tenant_id: str = "default_tenant",
        namespace: str = "default",
        farm_id: Optional[str] = None,
        cycle_id: str = "default_cycle",
        geometry_version: str = "default_geom",
        geometry_hash: Optional[str] = None,
        expected_predecessor_head: Any = CAS_UNSET,
        fencing_guard: Optional[Any] = None,
        fencing_generation: Optional[int] = None,
        require_complete_scope: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Delegate hydraulic checkpoint commit to canonical service."""
        return self._canonical.save_hydraulic_checkpoint(
            plot_id=plot_id,
            checkpoint_id=checkpoint_id,
            checkpoint_payload=checkpoint_payload,
            tenant_id=tenant_id,
            namespace=namespace,
            farm_id=farm_id,
            cycle_id=cycle_id,
            geometry_version=geometry_version,
            geometry_hash=geometry_hash,
            expected_predecessor_head=expected_predecessor_head,
            fencing_guard=fencing_guard,
            fencing_generation=fencing_generation,
            require_complete_scope=require_complete_scope,
        )

    def advance_fencing_watermark(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Delegate fencing watermark advancement to canonical service."""
        return self._canonical.advance_fencing_watermark(*args, **kwargs)

    def commit_proposal(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Delegate proposal validation and commit to canonical service."""
        return self._canonical.commit_proposal(*args, **kwargs)

    def commit_event(
        self,
        *,
        plot_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        geometry_hash: str = "",
        geometry_version: Optional[str] = None,
        effective_at: Optional[Any] = None,
        observation_or_valid_time: Optional[Any] = None,
        parent_event_ids: Optional[Iterable[Any]] = None,
        authority: str = "",
        tenant_id: str = "default_tenant",
        farm_id: Optional[str] = None,
        namespace: str = "default",
        fencing_guard: Optional[Any] = None,
        fencing_generation: Optional[int] = None,
        require_complete_scope: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Delegate event commit to canonical service."""
        return self._canonical.commit_event(
            plot_id=plot_id,
            event_type=event_type,
            payload=payload,
            geometry_hash=geometry_hash,
            geometry_version=geometry_version,
            effective_at=effective_at,
            observation_or_valid_time=observation_or_valid_time,
            parent_event_ids=parent_event_ids,
            authority=authority,
            tenant_id=tenant_id,
            farm_id=farm_id,
            namespace=namespace,
            fencing_guard=fencing_guard,
            fencing_generation=fencing_generation,
            require_complete_scope=require_complete_scope,
        )

    def latest_payload(
        self,
        plot_id: str,
        event_type: str,
        tenant_id: str = "default_tenant",
        namespace: str = "default",
        *,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        geometry_version: Optional[str] = None,
        require_complete_scope: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Delegate latest payload read to canonical service."""
        return self._canonical.latest_payload(
            plot_id,
            event_type,
            tenant_id,
            namespace,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            geometry_version=geometry_version,
            require_complete_scope=require_complete_scope,
        )

    def hydrate_context(
        self,
        plot_id: str,
        context: Dict[str, Any],
        valid_time_T: Optional[Any] = None,
        knowledge_cutoff_K: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Delegate live/bitemporal context hydration to canonical service."""
        return self._canonical.hydrate_context(
            plot_id,
            context,
            valid_time_T=valid_time_T,
            knowledge_cutoff_K=knowledge_cutoff_K,
        )

    def commit_asmae_result(
        self,
        result: Mapping[str, Any],
        *,
        geometry_hash: str = "",
        geometry_version: Optional[str] = None,
        snapshot_ref: str = "",
        tenant_id: str = "default_tenant",
        farm_id: Optional[str] = None,
        namespace: str = "default",
        fencing_guard: Optional[Any] = None,
        fencing_generation: Optional[int] = None,
        require_complete_scope: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Delegate ASMAE result commit to canonical service."""
        return self._canonical.commit_asmae_result(
            result,
            geometry_hash=geometry_hash,
            geometry_version=geometry_version,
            snapshot_ref=snapshot_ref,
            tenant_id=tenant_id,
            farm_id=farm_id,
            namespace=namespace,
            fencing_guard=fencing_guard,
            fencing_generation=fencing_generation,
            require_complete_scope=require_complete_scope,
        )

    def commit_acquisition_plan(
        self,
        *,
        plot_id: str,
        geometry_hash: str = "",
        geometry_version: Optional[str] = None,
        reason: str,
        tenant_id: str = "default_tenant",
        farm_id: Optional[str] = None,
        namespace: str = "default",
        fencing_guard: Optional[Any] = None,
        fencing_generation: Optional[int] = None,
        require_complete_scope: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Delegate archive acquisition plan commit to canonical service."""
        return self._canonical.commit_acquisition_plan(
            plot_id=plot_id,
            geometry_hash=geometry_hash,
            geometry_version=geometry_version,
            reason=reason,
            tenant_id=tenant_id,
            farm_id=farm_id,
            namespace=namespace,
            fencing_guard=fencing_guard,
            fencing_generation=fencing_generation,
            require_complete_scope=require_complete_scope,
        )

    def refresh_archive_from_context(
        self,
        *,
        plot_id: str,
        geometry_hash: str = "",
        context: Mapping[str, Any],
        tenant_id: str = "",
        farm_id: Optional[str] = None,
        namespace: str = "",
        geometry_version: Optional[str] = None,
        fencing_guard: Optional[Any] = None,
        fencing_generation: Optional[int] = None,
        require_complete_scope: Optional[bool] = None,
        metrics_store: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """[DEPRECATED LEGACY MUTATOR] Run fenced historical filter via CanonicalWorldlineService & scoped ArchiveMetricsStore.

        Deprecated: archive lifecycle execution belongs to AutonomousLifecycleScheduler.
        """
        warnings.warn(
            "PlotWorldlineService.refresh_archive_from_context is deprecated. "
            "Use AutonomousLifecycleScheduler via ScheduledArchiveWorldlineService.",
            DeprecationWarning,
            stacklevel=2,
        )
        raw_farm = farm_id if farm_id is not None else context.get("farm_id")
        if raw_farm is None:
            pns = context.get("plot_namespace")
            if isinstance(pns, Mapping):
                raw_farm = pns.get("farm_id")
            elif pns is not None:
                raw_farm = getattr(pns, "farm_id", None)

        raw_geom = _resolve_raw_geometry(
            geometry_hash,
            geometry_version if geometry_version is not None else context.get("geometry_version"),
        )
        if not raw_geom:
            raise ValueError("geometry_hash is required for archive refresh")

        tenant_val = str(
            tenant_id or context.get("tenant_id") or "default_tenant"
        )
        namespace_val = str(
            namespace or context.get("worldline_namespace") or "default"
        )
        eff_guard = fencing_guard if fencing_guard is not None else context.get("fencing_guard")
        eff_gen = (
            fencing_generation
            if fencing_generation is not None
            else context.get("fencing_generation")
        )
        strict_scope = (
            self._canonical.require_complete_scope
            if require_complete_scope is None
            else bool(require_complete_scope)
        )
        t_clean, eff_farm, ns_clean, p_clean, canon_geom, scope_hash = (
            _validate_and_resolve_worldline_scope(
                tenant_id=tenant_val,
                farm_id=str(raw_farm).strip() if raw_farm is not None else None,
                namespace=namespace_val,
                plot_id=plot_id,
                geometry_hash=raw_geom,
                geometry_version=geometry_version,
                require_complete_scope=strict_scope,
                require_geometry=True,
            )
        )

        # Enforce fencing BEFORE any ArchiveMetricsStore or CanonicalWorldlineService write.
        wm_path = self._canonical._fencing_watermark_path(p_clean, t_clean, ns_clean)
        with self._canonical._head_lock(p_clean, t_clean, ns_clean):
            self._canonical._enforce_fencing_unlocked(
                wm_path=wm_path,
                scope_hash=scope_hash,
                eff_farm=eff_farm,
                canon_geom=canon_geom,
                fencing_guard=eff_guard,
                fencing_generation=eff_gen,
            )

        raw_records = (
            context.get("historical_scene_records")
            or context.get("archive_scene_records")
            or []
        )
        records = list(raw_records) if isinstance(raw_records, (list, tuple)) else []
        if not records:
            event = self._canonical.commit_acquisition_plan(
                plot_id=p_clean,
                geometry_hash=raw_geom,
                reason="no_admitted_historical_scene_records",
                tenant_id=t_clean,
                farm_id=eff_farm or None,
                namespace=ns_clean,
                fencing_guard=eff_guard,
                fencing_generation=eff_gen,
                require_complete_scope=strict_scope,
            )
            return {"status": "acquisition_required", "event_id": event.get("event_id")}

        from layer0.archive.scene_manifest import validate_scene_for_asmae

        admitted = [
            record for record in records
            if getattr(record, "plot_id", None) == p_clean
            and _canonical_geometry_key(getattr(record, "geometry_hash", None)) == canon_geom
            and validate_scene_for_asmae(record)
        ]
        distinct: Dict[str, Any] = {}
        for record in admitted:
            content_hash = str(getattr(record, "source_content_hash", "") or "")
            if content_hash:
                distinct.setdefault(content_hash, record)
        admitted = sorted(
            distinct.values(),
            key=lambda item: str(getattr(item, "acquisition_time", "")),
        )
        if len(admitted) < 3:
            event = self._canonical.commit_acquisition_plan(
                plot_id=p_clean,
                geometry_hash=raw_geom,
                reason="fewer_than_three_content_distinct_admitted_scenes",
                tenant_id=t_clean,
                farm_id=eff_farm or None,
                namespace=ns_clean,
                fencing_guard=eff_guard,
                fencing_generation=eff_gen,
                require_complete_scope=strict_scope,
            )
            return {
                "status": "insufficient_archive_evidence",
                "admitted_scene_count": len(admitted),
                "event_id": event.get("event_id"),
            }

        from .historical_assimilation_runner import HistoricalAssimilationRunner
        from .historical_stack_builder import HistoricalStackBuilder
        from ..resilient_posterior import (
            build_archive_posterior_contract,
            build_historical_state_support_ledger,
        )
        from ..retrovalidation.yearly_backtest import YearlyBacktest
        from .archive_metrics_store import ArchiveMetricsStore
        from .weather_archive_adapter import normalize_weather_archive

        stack = HistoricalStackBuilder().build_stack(
            p_clean, raw_geom, admitted
        )
        weather = normalize_weather_archive(
            context.get("weather_archive")
            or context.get("weather_context")
            or context.get("weather_records")
        )
        daily_weather = dict(weather.get("weather_daily_series") or {})
        runner = HistoricalAssimilationRunner(
            str(Path(__file__).resolve().parents[4])
        )
        historical_output = runner.run_assimilation(
            p_clean,
            raw_geom,
            stack,
            daily_weather,
            crop_params=dict(context.get("crop_context") or {}),
            management_events=context.get("management_events"),
        )
        backtest = YearlyBacktest(runner).run_backtest(
            p_clean, raw_geom, stack.scenes, daily_weather
        )
        r2 = backtest.get("r2")
        validation_pass = bool(
            backtest.get("status") == "success"
            and isinstance(r2, (int, float))
            and not isinstance(r2, bool)
            and math.isfinite(float(r2))
            and int(backtest.get("num_folds", 0) or 0) > 0
            and float(r2) >= 0.5
        )
        support = build_historical_state_support_ledger(stack, daily_weather)
        archive_posterior = build_archive_posterior_contract(
            historical_output,
            crop_context=dict(context.get("crop_context") or {}),
            scene_ids=[
                str(getattr(record, "scene_id", "")) for record in admitted
            ],
            historical_validation_status=(
                "validated" if validation_pass else "failed"
            ),
            state_support_ledger=support,
        )
        historical_metrics = {
            "archive_policy_version": "plot_worldline_archive_v1",
            "scene_count": len(admitted),
            "content_distinct_scene_count": len(distinct),
            "date_start": str(getattr(admitted[0], "acquisition_time", "")),
            "date_end": str(getattr(admitted[-1], "acquisition_time", "")),
            "diagnostics": _public(
                getattr(historical_output, "diagnostics", {})
            ),
        }
        retrovalidation = {
            "retrovalidation_policy_version": "worldline_yearly_backtest_v1",
            **_public(backtest),
        }
        archive_bma = {
            "archive_bma_policy_version": "worldline_archive_bma_v1",
            "status": "unavailable",
            "reason": "independent_archive_expert_scoring_not_supplied",
            "weights": {},
        }
        baseline = {
            "baseline_policy_version": "worldline_baseline_v1",
            "status": "pending_season_profile_builder",
        }
        archive_run_id = _stable({
            "tenant_id": t_clean,
            "farm_id": eff_farm,
            "plot_id": p_clean,
            "geometry_hash": raw_geom,
            "scene_hashes": sorted(distinct),
            "weather_hash": weather.get("weather_archive_hash"),
        })[:24]

        # Re-verify fencing before writing scoped ArchiveMetricsStore artifacts.
        with self._canonical._head_lock(p_clean, t_clean, ns_clean):
            self._canonical._enforce_fencing_unlocked(
                wm_path=wm_path,
                scope_hash=scope_hash,
                eff_farm=eff_farm,
                canon_geom=canon_geom,
                fencing_guard=eff_guard,
                fencing_generation=eff_gen,
            )

        store = metrics_store or ArchiveMetricsStore(
            metrics_root=context.get("archive_metrics_root")
        )
        store_farm_id = eff_farm or None
        store.save_all_metrics(
            p_clean,
            raw_geom,
            archive_run_id,
            historical_metrics,
            retrovalidation,
            archive_bma,
            baseline,
            archive_posterior=archive_posterior,
            tenant_id=t_clean,
            farm_id=store_farm_id,
        )
        metrics_info = store.get_latest_metrics_info(
            p_clean,
            geometry_hash=raw_geom,
            tenant_id=t_clean,
            farm_id=store_farm_id,
        ) or {}
        event_type = (
            "ARCHIVE_POSTERIOR_VALIDATED"
            if validation_pass
            else "ARCHIVE_POSTERIOR_REJECTED"
        )
        event = self._canonical.commit_event(
            plot_id=p_clean,
            event_type=event_type,
            geometry_hash=raw_geom,
            effective_at=archive_posterior.get("last_update_date"),
            observation_or_valid_time=archive_posterior.get(
                "last_update_date"
            ),
            authority="RETROVALIDATED" if validation_pass else "DIAGNOSTIC",
            tenant_id=t_clean,
            farm_id=eff_farm or None,
            namespace=ns_clean,
            fencing_guard=eff_guard,
            fencing_generation=eff_gen,
            require_complete_scope=strict_scope,
            parent_event_ids=[
                str(value) for value in [
                    context.get("archive_trigger_event_id")
                ] if value
            ],
            payload={
                "archive_posterior": archive_posterior,
                "historical_metrics": historical_metrics,
                "retrovalidation": retrovalidation,
                "archive_bma": archive_bma,
                "baseline": baseline,
                "archive_metrics_hash": metrics_info.get(
                    "archive_metrics_hash"
                ),
                "archive_run_id": archive_run_id,
            },
        )
        return {
            "status": "validated" if validation_pass else "rejected",
            "archive_run_id": archive_run_id,
            "event_id": event.get("event_id"),
            "archive_posterior": archive_posterior,
        }

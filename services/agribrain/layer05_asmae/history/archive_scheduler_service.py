"""Canonical bridge from scoped worldline heads to AutonomousLifecycleScheduler."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Union

try:
    from services.agribrain.world_model.canonical_worldline import (
        CANONICAL_WORLDLINE_ROOT,
        CanonicalWorldlineService,
        _canonical_geometry_key,
        _resolve_effective_farm_id,
    )
except ImportError:
    from world_model.canonical_worldline import (
        CANONICAL_WORLDLINE_ROOT,
        CanonicalWorldlineService,
        _canonical_geometry_key,
        _resolve_effective_farm_id,
    )

try:
    from services.agribrain.layer05_asmae.history.autonomous_scheduler import (
        AutonomousLifecycleScheduler,
    )
except ImportError:
    from .autonomous_scheduler import AutonomousLifecycleScheduler


def _read(path: Path) -> Dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError, TypeError):
        return {}


def _extract_source_geometry(src: Optional[Mapping[str, Any]]) -> tuple[str, str, str]:
    """Extract (geometry_hash, geometry_version, canonical_key) from a single mapping."""
    if not isinstance(src, Mapping):
        return ("", "", "")
    gh = str(src.get("geometry_hash") or "").strip()
    gv = str(src.get("geometry_version") or "").strip()
    if not gh and not gv:
        return ("", "", "")
    canon = _canonical_geometry_key(gh or None, gv or None)
    return (gh, gv, canon)


def _find_matching_scoped_head(
    scope_meta: Optional[Mapping[str, Any]],
    current: Optional[Mapping[str, Any]],
    head: Optional[Mapping[str, Any]],
    resolved_canon: str = "",
) -> Optional[Mapping[str, Any]]:
    if not isinstance(head, Mapping):
        return None
    scoped_heads = head.get("scoped_heads")
    if not isinstance(scoped_heads, Mapping) or not scoped_heads:
        return None

    # 1. Exact scope_hash match
    for candidate_src in (scope_meta, current):
        if isinstance(candidate_src, Mapping):
            s_hash = str(candidate_src.get("scope_hash") or "").strip()
            if s_hash and isinstance(scoped_heads.get(s_hash), Mapping):
                return scoped_heads[s_hash]

    # 2. Match by event_id / latest_event_id / CURRENT_POSTERIOR_VALIDATED
    target_event_id = ""
    if isinstance(current, Mapping):
        target_event_id = str(current.get("event_id") or "").strip()
    if not target_event_id and isinstance(scope_meta, Mapping):
        target_event_id = str(scope_meta.get("latest_event_id") or "").strip()
    if target_event_id:
        for entry in scoped_heads.values():
            if not isinstance(entry, Mapping):
                continue
            entry_latest = str(entry.get("latest_event_id") or "").strip()
            entry_types = (
                entry.get("latest_by_type")
                if isinstance(entry.get("latest_by_type"), Mapping)
                else {}
            )
            entry_curr = str(
                entry_types.get("CURRENT_POSTERIOR_VALIDATED") or ""
            ).strip()
            if target_event_id in (entry_latest, entry_curr):
                return entry

    # 3. Match by already-resolved canonical geometry + compatible scope identity
    if resolved_canon:
        matches: List[Mapping[str, Any]] = []
        for entry in scoped_heads.values():
            if not isinstance(entry, Mapping):
                continue
            try:
                _, _, entry_canon = _extract_source_geometry(entry)
            except ValueError:
                continue
            if entry_canon != resolved_canon:
                continue
            if isinstance(scope_meta, Mapping):
                mismatch = False
                for key in ("tenant_id", "farm_id", "namespace", "plot_id"):
                    s_val = str(scope_meta.get(key) or "").strip()
                    e_val = str(entry.get(key) or "").strip()
                    if s_val and e_val and s_val != e_val:
                        mismatch = True
                        break
                if mismatch:
                    continue
            matches.append(entry)
        if len(matches) == 1:
            return matches[0]

    # 4. Unique scope identity match when geometry was absent in scope_meta and current
    if isinstance(scope_meta, Mapping):
        id_keys = ("tenant_id", "farm_id", "namespace", "plot_id")
        if any(str(scope_meta.get(k) or "").strip() for k in id_keys):
            id_matches: List[Mapping[str, Any]] = []
            for entry in scoped_heads.values():
                if not isinstance(entry, Mapping):
                    continue
                if all(
                    (not str(scope_meta.get(k) or "").strip())
                    or str(scope_meta.get(k) or "").strip() == str(entry.get(k) or "").strip()
                    for k in id_keys
                ):
                    id_matches.append(entry)
            if len(id_matches) == 1:
                return id_matches[0]

    return None


def _resolve_geometry_fields(
    scope_meta: Optional[Mapping[str, Any]] = None,
    current: Optional[Mapping[str, Any]] = None,
    head: Optional[Mapping[str, Any]] = None,
) -> tuple[str, str]:
    """Resolve (geometry_hash, geometry_version) from scope_meta -> current -> matching scoped_head without cross-geometry leakage."""
    gh = ""
    gv = ""
    resolved_canon = ""

    def _merge(src: Optional[Mapping[str, Any]], *, strict_conflict: bool = False) -> None:
        nonlocal gh, gv, resolved_canon
        cand_gh, cand_gv, cand_canon = _extract_source_geometry(src)
        if not cand_canon:
            return
        if not resolved_canon:
            resolved_canon = cand_canon
            gh = cand_gh
            gv = cand_gv
            return
        if cand_canon != resolved_canon:
            if strict_conflict:
                raise ValueError(
                    f"Conflicting geometry between scope_meta/current/scoped_head: "
                    f"existing={resolved_canon!r}, candidate={cand_canon!r}"
                )
            return
        if not gh and cand_gh:
            gh = cand_gh
        if not gv and cand_gv:
            gv = cand_gv

    _merge(scope_meta, strict_conflict=True)
    _merge(current, strict_conflict=True)

    has_scoped_heads = (
        isinstance(head, Mapping)
        and isinstance(head.get("scoped_heads"), Mapping)
        and bool(head.get("scoped_heads"))
    )
    if has_scoped_heads:
        _merge(
            _find_matching_scoped_head(scope_meta, current, head, resolved_canon),
            strict_conflict=True,
        )
    else:
        _merge(head, strict_conflict=False)

    return (gh or gv, gv or gh)


def _default_scheduler_state_dir(worldline: CanonicalWorldlineService) -> Path:
    env_artifacts = os.environ.get("AGRIBRAIN_ARTIFACTS_DIR", "").strip()
    wl_root = Path(worldline.root).resolve()
    canon_root = Path(CANONICAL_WORLDLINE_ROOT).resolve()
    if wl_root != canon_root:
        return wl_root.parent / "autonomous_scheduler"
    if env_artifacts:
        return Path(env_artifacts).resolve() / "autonomous_scheduler"
    return canon_root.parent / "autonomous_scheduler"


class ScheduledArchiveWorldlineService:
    """Canonical bridge scanning scoped worldline heads into AutonomousLifecycleScheduler."""

    def __init__(
        self,
        worldline: Optional[CanonicalWorldlineService] = None,
        scheduler: Optional[AutonomousLifecycleScheduler] = None,
        *,
        scheduler_state_dir: Optional[Union[Path, str]] = None,
        lifecycle_factory: Optional[Any] = None,
        lifecycle: Optional[Any] = None,
        executor: Optional[Any] = None,
        run_cycle_kwargs_factory: Optional[
            Callable[[Dict[str, Any]], Mapping[str, Any]]
        ] = None,
        cadence_seconds: int = 21600,
    ) -> None:
        self.worldline = worldline or CanonicalWorldlineService()
        if scheduler is not None:
            self.scheduler = scheduler
        else:
            state_dir = (
                Path(scheduler_state_dir)
                if scheduler_state_dir is not None
                else _default_scheduler_state_dir(self.worldline)
            )
            self.scheduler = AutonomousLifecycleScheduler(state_dir=state_dir)
        self.lifecycle_factory = (
            lifecycle_factory
            if lifecycle_factory is not None
            else (lifecycle if lifecycle is not None else executor)
        )
        self.run_cycle_kwargs_factory = run_cycle_kwargs_factory
        self.cadence_seconds = max(60, int(cadence_seconds))

    def _due_plot_heads(self) -> List[Dict[str, Any]]:
        heads: List[Dict[str, Any]] = []
        worldline_root = Path(self.worldline.root)
        if not worldline_root.exists():
            return heads

        for path in sorted(worldline_root.glob("*/*/*/head.json")):
            head = _read(path)
            if not head:
                continue
            head_tenant = str(head.get("tenant_id") or "").strip()
            head_ns = str(head.get("namespace") or "").strip()
            head_plot = str(head.get("plot_id") or "").strip()
            if not head_tenant or not head_ns or not head_plot:
                continue

            scoped_heads = head.get("scoped_heads")
            scoped_latest = head.get("scoped_latest_by_type") or {}
            if isinstance(scoped_heads, dict) and scoped_heads:
                for scope_hash, scope_meta in sorted(scoped_heads.items()):
                    if not isinstance(scope_meta, dict):
                        continue
                    t_id = str(scope_meta.get("tenant_id") or head_tenant).strip()
                    ns_val = str(scope_meta.get("namespace") or head_ns).strip()
                    p_id = str(scope_meta.get("plot_id") or head_plot).strip()
                    if not t_id or not ns_val or not p_id:
                        continue
                    scope_types = (
                        scope_meta.get("latest_by_type")
                        or scoped_latest.get(scope_hash)
                        or {}
                    )
                    current_id = scope_types.get("CURRENT_POSTERIOR_VALIDATED")
                    if not current_id:
                        continue
                    current = self.worldline.load_event(
                        p_id, str(current_id), t_id, ns_val
                    )
                    if not current:
                        continue
                    archive_id = scope_types.get("ARCHIVE_POSTERIOR_VALIDATED")
                    archive = (
                        self.worldline.load_event(
                            p_id, str(archive_id), t_id, ns_val
                        )
                        if archive_id
                        else {}
                    )
                    if archive and int(archive.get("sequence", 0) or 0) >= int(
                        current.get("sequence", 0) or 0
                    ):
                        continue
                    raw_farm = (
                        scope_meta.get("farm_id")
                        or current.get("farm_id")
                        or head.get("farm_id")
                    )
                    eff_farm = _resolve_effective_farm_id(
                        str(raw_farm).strip() if raw_farm is not None else None,
                        ns_val,
                    )
                    scope_error: Optional[str] = None
                    geom_hash = ""
                    geom_version = ""
                    try:
                        geom_hash, geom_version = _resolve_geometry_fields(
                            scope_meta, current, head
                        )
                    except ValueError as exc:
                        scope_error = str(exc)
                    heads.append({
                        "head": head,
                        "scope_meta": scope_meta,
                        "scope_hash": scope_hash,
                        "current": current,
                        "tenant_id": t_id,
                        "farm_id": eff_farm,
                        "namespace": ns_val,
                        "plot_id": p_id,
                        "geometry_hash": geom_hash,
                        "geometry_version": geom_version,
                        "scope_error": scope_error,
                    })
                continue

            # Legacy head fallback (no scoped_heads map yet)
            latest = head.get("latest_by_type") or {}
            current_id = latest.get("CURRENT_POSTERIOR_VALIDATED")
            if not current_id:
                continue
            current = self.worldline.load_event(
                head_plot, str(current_id), head_tenant, head_ns
            )
            if not current:
                continue
            archive_id = latest.get("ARCHIVE_POSTERIOR_VALIDATED")
            archive = (
                self.worldline.load_event(
                    head_plot, str(archive_id), head_tenant, head_ns
                )
                if archive_id
                else {}
            )
            if archive and int(archive.get("sequence", 0) or 0) >= int(
                current.get("sequence", 0) or 0
            ):
                continue
            raw_farm = current.get("farm_id") or head.get("farm_id")
            eff_farm = _resolve_effective_farm_id(
                str(raw_farm).strip() if raw_farm is not None else None,
                head_ns,
            )
            scope_error = None
            geom_hash = ""
            geom_version = ""
            try:
                geom_hash, geom_version = _resolve_geometry_fields({}, current, head)
            except ValueError as exc:
                scope_error = str(exc)
            heads.append({
                "head": head,
                "scope_meta": {},
                "scope_hash": "",
                "current": current,
                "tenant_id": head_tenant,
                "farm_id": eff_farm,
                "namespace": head_ns,
                "plot_id": head_plot,
                "geometry_hash": geom_hash,
                "geometry_version": geom_version,
                "scope_error": scope_error,
            })

        return sorted(
            heads,
            key=lambda item: int(
                (item.get("current") or {}).get("sequence", 0) or 0
            ),
        )

    def run_cycle(
        self,
        max_plots: int = 4,
        *,
        lifecycle_factory: Optional[Any] = None,
        run_cycle_kwargs_factory: Optional[
            Callable[[Dict[str, Any]], Mapping[str, Any]]
        ] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        stats: Dict[str, Any] = {
            "status": "completed",
            "due": 0,
            "attempted": 0,
            "validated": 0,
            "rejected": 0,
            "acquisition_required": 0,
            "scheduled": 0,
            "errors": [],
        }
        due = self._due_plot_heads()
        stats["due"] = len(due)
        eff_executor = (
            lifecycle_factory
            if lifecycle_factory is not None
            else self.lifecycle_factory
        )
        eff_kwargs_factory = (
            run_cycle_kwargs_factory
            if run_cycle_kwargs_factory is not None
            else self.run_cycle_kwargs_factory
        )

        for item in due[: max(0, int(max_plots))]:
            current = item.get("current") or {}
            plot_id = str(item.get("plot_id") or "")
            tenant_id = str(item.get("tenant_id") or "")
            farm_id = str(item.get("farm_id") or "")
            namespace = str(item.get("namespace") or "default")
            geometry_hash = str(item.get("geometry_hash") or "")
            geometry_version = str(item.get("geometry_version") or geometry_hash)

            if item.get("scope_error"):
                stats["errors"].append({
                    "plot_id": plot_id,
                    "reason": str(item["scope_error"]),
                })
                continue
            if not tenant_id or not farm_id or not plot_id or not geometry_hash:
                stats["errors"].append({
                    "plot_id": plot_id,
                    "reason": (
                        f"incomplete_worldline_scope:tenant_id={tenant_id},"
                        f"farm_id={farm_id},plot_id={plot_id},geometry_hash={geometry_hash}"
                    ),
                })
                continue

            crop_payload = self.worldline.latest_payload(
                plot_id,
                "CROP_POSTERIOR",
                tenant_id,
                namespace,
                farm_id=farm_id,
                geometry_hash=geometry_hash,
                geometry_version=geometry_version,
            )
            crop_posterior = crop_payload.get("crop_posterior") or {}
            crop_context = {
                "crop": crop_posterior.get("declared_crop_normalized"),
                "crop_group_posterior": crop_posterior.get(
                    "crop_group_posterior", {}
                ),
                "crop_posterior_hash": crop_posterior.get("content_hash"),
            }
            metadata = {
                "source": "ScheduledArchiveWorldlineService",
                "archive_trigger_event_id": current.get("event_id"),
                "geometry_hash": geometry_hash,
                "geometry_version": geometry_version,
                "crop_context": crop_context,
            }

            try:
                plot_rec = self.scheduler.register_plot(
                    tenant_id=tenant_id,
                    farm_id=farm_id,
                    plot_id=plot_id,
                    geometry_hash=geometry_hash,
                    namespace=namespace,
                    cadence_seconds=self.cadence_seconds,
                    enabled=True,
                    metadata=metadata,
                )
                stats["scheduled"] += 1
            except Exception as exc:
                stats["errors"].append({
                    "plot_id": plot_id,
                    "reason": str(exc),
                })
                continue

            if eff_executor is None:
                continue

            stats["attempted"] += 1
            try:
                lifecycle_obj = self.scheduler._resolve_lifecycle(
                    eff_executor, plot_rec
                )
                cycle_kwargs = (
                    dict(eff_kwargs_factory(plot_rec) or {})
                    if eff_kwargs_factory is not None
                    else {}
                )
                managed = self.scheduler.run_plot_cycle_managed(
                    lifecycle_obj,
                    tenant_id=tenant_id,
                    farm_id=farm_id,
                    plot_id=plot_id,
                    geometry_hash=geometry_hash,
                    namespace=namespace,
                    force=force,
                    raise_on_error=False,
                    run_cycle_kwargs=cycle_kwargs,
                )
                managed_status = str(managed.get("status") or "").upper()
                if managed_status == "COMPLETED":
                    receipt = managed.get("receipt") or {}
                    receipt_status = str(receipt.get("status") or "").strip().lower()
                    if receipt_status in {
                        "validated",
                        "completed",
                        "completed_validated",
                        "completed-validated",
                    }:
                        stats["validated"] += 1
                    elif receipt_status in {
                        "acquisition_required",
                        "insufficient_archive_evidence",
                    }:
                        stats["acquisition_required"] += 1
                    elif receipt_status in {"rejected", "failed"}:
                        stats["rejected"] += 1
                    else:
                        stats["rejected"] += 1
                        stats["errors"].append({
                            "plot_id": plot_id,
                            "reason": (
                                f"unexpected_receipt_status:{receipt_status or 'missing'}"
                            ),
                        })
                elif managed_status in {"SKIPPED_NOT_DUE", "SKIPPED_DISABLED"}:
                    continue
                else:
                    stats["rejected"] += 1
                    stats["errors"].append({
                        "plot_id": plot_id,
                        "reason": str(
                            managed.get("error_message")
                            or managed_status
                            or "managed_cycle_failed"
                        ),
                    })
            except Exception as exc:
                stats["errors"].append({
                    "plot_id": plot_id,
                    "reason": str(exc),
                })

        if stats["errors"] and stats["validated"] == 0 and stats["scheduled"] == 0:
            stats["status"] = "failed"
        elif stats["errors"]:
            stats["status"] = "partial"
        elif eff_executor is None and stats["scheduled"] > 0:
            stats["status"] = "scheduled"
        else:
            stats["status"] = "completed"
        return stats

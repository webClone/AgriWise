"""Canonical latest-snapshot store used by latency-bounded visual requests."""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

try:
    from services.agribrain.common.plot_namespace import (
        DomainScopeKey,
        compute_domain_scope_hash,
        is_placeholder_identifier,
        validate_strict_scope_identifier,
    )
except ImportError:  # pragma: no cover - short PYTHONPATH fallback
    from common.plot_namespace import (  # type: ignore[no-redef]
        DomainScopeKey,
        compute_domain_scope_hash,
        is_placeholder_identifier,
        validate_strict_scope_identifier,
    )


SNAPSHOT_CONTRACT_VERSION = "asmae_latest_snapshot_v2"
SNAPSHOT_DIR = Path(__file__).resolve().parents[1] / "artifacts" / "asmae_snapshots"
SNAPSHOT_NODE_DIR = SNAPSHOT_DIR / "nodes"

_STRICT_FORBIDDEN_PLACEHOLDERS = frozenset({
    "default_tenant",
    "default",
    "f750290c",
    "g1",
    "e1",
    "default_plot",
    "default_farm",
    "default_geom",
})


class SnapshotIntegrityError(ValueError):
    """An immutable ASMAE snapshot reference failed its identity contract."""


def _clean_opt_str(value: Any) -> str:
    if value is None or isinstance(value, (bool, dict, list, tuple, set)):
        return ""
    return str(value).strip()


def _normalize_opt_time(value: Any) -> str:
    if value is None or isinstance(value, (bool, dict, list, tuple, set)):
        return ""
    if hasattr(value, "isoformat") and not isinstance(value, str):
        return value.isoformat()
    return str(value).strip()


def _parse_utc_iso(value: Any) -> Optional[datetime]:
    if value is None or isinstance(value, (bool, dict, list, tuple, set)):
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if hasattr(value, "isoformat") and not isinstance(value, str):
        value = value.isoformat()
    raw = str(value).strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        if len(raw) == 10 and raw.count("-") == 2:
            dt = datetime.fromisoformat(raw).replace(
                hour=23, minute=59, second=59, microsecond=999999, tzinfo=timezone.utc
            )
        else:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _extract_result_tenant(result: Mapping[str, Any]) -> str:
    ns = result.get("plot_namespace")
    ns_tenant = ns.get("tenant_id") if isinstance(ns, Mapping) else getattr(ns, "tenant_id", "")
    return _clean_opt_str(result.get("tenant_id") or ns_tenant)


def _extract_result_farm(result: Mapping[str, Any]) -> str:
    ns = result.get("plot_namespace")
    ns_farm = ns.get("farm_id") if isinstance(ns, Mapping) else getattr(ns, "farm_id", "")
    return _clean_opt_str(result.get("farm_id") or ns_farm)


def _extract_result_valid_time(result: Mapping[str, Any]) -> str:
    plot_state = result.get("plot_state_artifact") if isinstance(result.get("plot_state_artifact"), Mapping) else {}
    replay_qp = (
        (result.get("bitemporal_replay_receipt") or {}).get("query_parameters")
        if isinstance(result.get("bitemporal_replay_receipt"), Mapping)
        else {}
    )
    replay_qp = replay_qp if isinstance(replay_qp, Mapping) else {}
    return _normalize_opt_time(
        result.get("valid_time")
        or result.get("observation_or_valid_time")
        or plot_state.get("valid_time")
        or replay_qp.get("observation_valid_time")
    )


def _extract_result_knowledge_cutoff(result: Mapping[str, Any]) -> str:
    plot_state = result.get("plot_state_artifact") if isinstance(result.get("plot_state_artifact"), Mapping) else {}
    replay_qp = (
        (result.get("bitemporal_replay_receipt") or {}).get("query_parameters")
        if isinstance(result.get("bitemporal_replay_receipt"), Mapping)
        else {}
    )
    replay_qp = replay_qp if isinstance(replay_qp, Mapping) else {}
    return _normalize_opt_time(
        result.get("knowledge_cutoff_time")
        or result.get("evidence_cutoff_at")
        or plot_state.get("evidence_cutoff_at")
        or replay_qp.get("knowledge_cutoff_time")
    )


def _is_strict_placeholder(value: Any) -> bool:
    if is_placeholder_identifier(value):
        return True
    raw = str(value).strip().lower()
    unprefixed = raw[7:] if raw.startswith("sha256:") else raw
    return raw in _STRICT_FORBIDDEN_PLACEHOLDERS or unprefixed in _STRICT_FORBIDDEN_PLACEHOLDERS


def _validate_strict_scope_or_raise(
    *,
    tenant_id: str,
    farm_id: str,
    plot_id: str,
    geometry_hash: str,
) -> DomainScopeKey:
    for field_name, val in (
        ("tenant_id", tenant_id),
        ("farm_id", farm_id),
        ("plot_id", plot_id),
        ("geometry_hash", geometry_hash),
    ):
        if _is_strict_placeholder(val):
            raise SnapshotIntegrityError(f"strict_snapshot_scope_required:{field_name}={val!r}")
    try:
        return DomainScopeKey(
            tenant_id=validate_strict_scope_identifier(tenant_id, field_name="tenant_id"),
            farm_id=validate_strict_scope_identifier(farm_id, field_name="farm_id"),
            plot_id=validate_strict_scope_identifier(plot_id, field_name="plot_id"),
            geometry_hash=validate_strict_scope_identifier(geometry_hash, field_name="geometry_hash"),
        )
    except ValueError as exc:
        raise SnapshotIntegrityError(str(exc)) from exc


def _compute_scoped_head_hash(
    *,
    tenant_id: str,
    farm_id: str,
    plot_id: str,
    geometry_hash: str,
) -> str:
    t_id = _clean_opt_str(tenant_id)
    f_id = _clean_opt_str(farm_id)
    p_id = _clean_opt_str(plot_id)
    g_hash = _clean_opt_str(geometry_hash)
    if (
        not is_placeholder_identifier(t_id)
        and not is_placeholder_identifier(f_id)
        and not is_placeholder_identifier(p_id)
        and not is_placeholder_identifier(g_hash)
    ):
        try:
            return compute_domain_scope_hash(t_id, f_id, p_id, g_hash, "default")
        except ValueError:
            pass
    canonical = json.dumps(
        [t_id, f_id, p_id, g_hash, "default"],
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _plot_key(plot_id: str) -> str:
    return hashlib.sha256(str(plot_id).encode("utf-8")).hexdigest()[:32]


def _path(plot_id: str) -> Path:
    return SNAPSHOT_DIR / f"{_plot_key(plot_id)}.json"


def _scoped_path(
    plot_id: str,
    *,
    tenant_id: str,
    farm_id: str,
    geometry_hash: str,
) -> Path:
    scope_hash = _compute_scoped_head_hash(
        tenant_id=tenant_id,
        farm_id=farm_id,
        plot_id=plot_id,
        geometry_hash=geometry_hash,
    )
    return SNAPSHOT_DIR / "scoped" / f"{scope_hash}.json"


def _output_content_hash(result: Dict[str, Any]) -> str:
    plot_state = result.get("plot_state_artifact") or {}
    return str(result.get("content_hash") or plot_state.get("content_hash") or "")


def _read_envelope(path: Path) -> Optional[Dict[str, Any]]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _snapshot_respects_knowledge_cutoff(
    envelope: Mapping[str, Any],
    result: Mapping[str, Any],
    knowledge_cutoff_time: Any,
) -> bool:
    """Return True iff every evidence_cutoff_at/as_of timestamp on the snapshot is <= knowledge_cutoff_time."""
    req_k_dt = _parse_utc_iso(knowledge_cutoff_time)
    if req_k_dt is None:
        return False
    plot_state = result.get("plot_state_artifact") if isinstance(result.get("plot_state_artifact"), Mapping) else {}
    replay_qp = (
        (result.get("bitemporal_replay_receipt") or {}).get("query_parameters")
        if isinstance(result.get("bitemporal_replay_receipt"), Mapping)
        else {}
    )
    replay_qp = replay_qp if isinstance(replay_qp, Mapping) else {}

    candidates = [
        envelope.get("evidence_cutoff_at"),
        envelope.get("knowledge_cutoff_time"),
        result.get("evidence_cutoff_at"),
        result.get("knowledge_cutoff_time"),
        result.get("as_of"),
        plot_state.get("evidence_cutoff_at"),
        plot_state.get("as_of"),
        replay_qp.get("knowledge_cutoff_time"),
    ]
    observed_any = False
    for raw_ts in candidates:
        ts_str = _normalize_opt_time(raw_ts)
        if not ts_str:
            continue
        ts_dt = _parse_utc_iso(ts_str)
        if ts_dt is None:
            return False
        observed_any = True
        if ts_dt > req_k_dt:
            return False
    return observed_any


def _validate_envelope(
    envelope: Dict[str, Any],
    *,
    snapshot_id: Optional[str] = None,
    plot_id: Optional[str] = None,
    geometry_hash: Optional[str] = None,
    tenant_id: Optional[str] = None,
    farm_id: Optional[str] = None,
    valid_time: Optional[Any] = None,
    knowledge_cutoff_time: Optional[Any] = None,
    worker_contract_version: Optional[str] = None,
    mode: Optional[str] = None,
    require_scoped: bool = False,
) -> bool:
    """Validate identity, scope, and bitemporal cutoff fields before accepting an immutable snapshot node."""
    if envelope.get("contract_version") != SNAPSHOT_CONTRACT_VERSION:
        return False
    node_snapshot_id = str(envelope.get("snapshot_id") or "")
    result = envelope.get("result")
    node_plot_id = str(envelope.get("plot_id") or "")
    node_geometry_hash = str(envelope.get("geometry_hash") or "")
    if not node_snapshot_id or not isinstance(result, dict):
        return False
    if str(result.get("plot_id") or "") != node_plot_id:
        return False
    if str(envelope.get("output_content_hash") or "") != _output_content_hash(result):
        return False

    node_tenant_id = _clean_opt_str(envelope.get("tenant_id"))
    node_farm_id = _clean_opt_str(envelope.get("farm_id"))
    result_tenant = _extract_result_tenant(result)
    result_farm = _extract_result_farm(result)
    if node_tenant_id and result_tenant and node_tenant_id != result_tenant:
        return False
    if node_farm_id and result_farm and node_farm_id != result_farm:
        return False

    node_valid_time = _normalize_opt_time(envelope.get("valid_time"))
    node_cutoff = _normalize_opt_time(envelope.get("knowledge_cutoff_time"))
    node_worker_ver = _clean_opt_str(envelope.get("worker_contract_version"))
    node_mode = _clean_opt_str(envelope.get("mode"))

    if require_scoped:
        try:
            _validate_strict_scope_or_raise(
                tenant_id=node_tenant_id,
                farm_id=node_farm_id,
                plot_id=node_plot_id,
                geometry_hash=node_geometry_hash,
            )
        except SnapshotIntegrityError:
            return False

    try:
        recomputed = compute_snapshot_id(
            result,
            geometry_hash=node_geometry_hash,
            tenant_id=node_tenant_id or None,
            farm_id=node_farm_id or None,
            valid_time=node_valid_time or None,
            knowledge_cutoff_time=node_cutoff or None,
            worker_contract_version=node_worker_ver or None,
            mode=node_mode or None,
            require_scoped=False,
        )
    except SnapshotIntegrityError:
        return False
    if recomputed != node_snapshot_id:
        return False
    if snapshot_id is not None and node_snapshot_id != str(snapshot_id):
        return False
    if plot_id is not None and node_plot_id != str(plot_id):
        return False
    if geometry_hash is not None and node_geometry_hash != str(geometry_hash):
        return False
    effective_node_tenant = node_tenant_id or result_tenant
    effective_node_farm = node_farm_id or result_farm
    if tenant_id is not None:
        req_t = _clean_opt_str(tenant_id)
        if not req_t or effective_node_tenant != req_t:
            return False
    elif effective_node_tenant:
        return False
    if farm_id is not None:
        req_f = _clean_opt_str(farm_id)
        if not req_f or effective_node_farm != req_f:
            return False
    elif effective_node_farm:
        return False
    if worker_contract_version is not None:
        req_w = _clean_opt_str(worker_contract_version)
        if not req_w or node_worker_ver != req_w:
            return False
    if mode is not None:
        req_m = _clean_opt_str(mode)
        if not req_m or node_mode != req_m:
            return False
    if valid_time is not None:
        req_vt_str = _normalize_opt_time(valid_time)
        cand_vt_str = node_valid_time or _extract_result_valid_time(result) or _normalize_opt_time(
            (result.get("plot_state_artifact") or {}).get("as_of")
        )
        if not req_vt_str or not cand_vt_str:
            return False
        req_vt_dt = _parse_utc_iso(req_vt_str)
        cand_vt_dt = _parse_utc_iso(cand_vt_str)
        if req_vt_dt is not None and cand_vt_dt is not None:
            if cand_vt_dt != req_vt_dt:
                return False
        elif cand_vt_str != req_vt_str:
            return False
    if knowledge_cutoff_time is not None:
        if not _snapshot_respects_knowledge_cutoff(envelope, result, knowledge_cutoff_time):
            return False
    return True


def _node_path_for(snapshot_id: str) -> Path:
    clean_id = str(snapshot_id or "")
    if not clean_id.startswith("ASMAE-SNAPSHOT-") or any(
        marker in clean_id for marker in ("/", "\\", "..")
    ):
        raise SnapshotIntegrityError("invalid immutable ASMAE snapshot id")
    return SNAPSHOT_NODE_DIR / f"{clean_id}.json"


def _snapshot_id_from_ref(snapshot_ref: str) -> str:
    ref = str(snapshot_ref or "")
    candidate = Path(ref).name
    snapshot_id = candidate[:-5] if candidate.endswith(".json") else candidate
    # A reference must name exactly one content-addressed node; the mutable
    # per-plot latest head is deliberately not accepted here.
    if not snapshot_id.startswith("ASMAE-SNAPSHOT-"):
        raise SnapshotIntegrityError("snapshot_ref does not identify an immutable node")
    return snapshot_id


def _resolve_consistent_scope_ids(
    result: Mapping[str, Any],
    *,
    tenant_id: Optional[str] = None,
    farm_id: Optional[str] = None,
) -> tuple[str, str]:
    """Resolve effective tenant_id/farm_id and fail closed on contradictory explicit vs result scope."""
    raw_res_tenant = _clean_opt_str(result.get("tenant_id"))
    raw_res_farm = _clean_opt_str(result.get("farm_id"))
    ns = result.get("plot_namespace")
    ns_tenant = _clean_opt_str(ns.get("tenant_id") if isinstance(ns, Mapping) else getattr(ns, "tenant_id", ""))
    ns_farm = _clean_opt_str(ns.get("farm_id") if isinstance(ns, Mapping) else getattr(ns, "farm_id", ""))
    if raw_res_tenant and ns_tenant and raw_res_tenant != ns_tenant:
        raise SnapshotIntegrityError(
            f"contradictory_tenant_id:result={raw_res_tenant!r}:plot_namespace={ns_tenant!r}"
        )
    if raw_res_farm and ns_farm and raw_res_farm != ns_farm:
        raise SnapshotIntegrityError(
            f"contradictory_farm_id:result={raw_res_farm!r}:plot_namespace={ns_farm!r}"
        )
    result_tenant = raw_res_tenant or ns_tenant
    result_farm = raw_res_farm or ns_farm
    explicit_tenant = _clean_opt_str(tenant_id)
    explicit_farm = _clean_opt_str(farm_id)
    if explicit_tenant and result_tenant and explicit_tenant != result_tenant:
        raise SnapshotIntegrityError(
            f"contradictory_tenant_id:explicit={explicit_tenant!r}:result={result_tenant!r}"
        )
    if explicit_farm and result_farm and explicit_farm != result_farm:
        raise SnapshotIntegrityError(
            f"contradictory_farm_id:explicit={explicit_farm!r}:result={result_farm!r}"
        )
    return explicit_tenant or result_tenant, explicit_farm or result_farm


def compute_snapshot_id(
    result: Dict[str, Any],
    *,
    geometry_hash: str,
    tenant_id: Optional[str] = None,
    farm_id: Optional[str] = None,
    valid_time: Optional[Any] = None,
    knowledge_cutoff_time: Optional[Any] = None,
    worker_contract_version: Optional[str] = None,
    mode: Optional[str] = None,
    require_scoped: bool = False,
) -> str:
    """Content-address one completed ASMAE evidence snapshot."""
    plot_state = result.get("plot_state_artifact") or {}
    eff_tenant, eff_farm = _resolve_consistent_scope_ids(
        result, tenant_id=tenant_id, farm_id=farm_id
    )
    eff_valid_time = _normalize_opt_time(valid_time) or _extract_result_valid_time(result)
    eff_cutoff = _normalize_opt_time(knowledge_cutoff_time) or _extract_result_knowledge_cutoff(result)
    eff_worker_ver = _clean_opt_str(worker_contract_version) or _clean_opt_str(
        result.get("worker_contract_version")
    )
    eff_mode = _clean_opt_str(mode) or _clean_opt_str(result.get("mode"))

    if require_scoped:
        _validate_strict_scope_or_raise(
            tenant_id=eff_tenant,
            farm_id=eff_farm,
            plot_id=str(result.get("plot_id", "")),
            geometry_hash=str(geometry_hash or ""),
        )

    identity: Dict[str, Any] = {
        "contract_version": SNAPSHOT_CONTRACT_VERSION,
        "plot_id": str(result.get("plot_id", "")),
        "geometry_hash": str(geometry_hash or ""),
        "output_content_hash": str(
            result.get("content_hash")
            or plot_state.get("content_hash")
            or ""
        ),
        "crop_posterior_lineage": str(
            result.get("crop_posterior_lineage", "") or ""
        ),
        "crop_influence_manifest_hash": str(
            result.get("crop_influence_manifest_hash", "") or ""
        ),
        "crop_evidence_ledger_hash": str(
            result.get("crop_evidence_ledger_hash", "") or ""
        ),
        "as_of": str(plot_state.get("as_of", "") or ""),
    }
    if eff_tenant:
        identity["tenant_id"] = eff_tenant
    if eff_farm:
        identity["farm_id"] = eff_farm
    if eff_valid_time:
        identity["valid_time"] = eff_valid_time
    if eff_cutoff:
        identity["knowledge_cutoff_time"] = eff_cutoff
    if eff_worker_ver:
        identity["worker_contract_version"] = eff_worker_ver
    if eff_mode:
        identity["mode"] = eff_mode

    digest = hashlib.sha256(
        json.dumps(identity, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return f"ASMAE-SNAPSHOT-{digest[:32]}"


def publish_latest_snapshot(
    result: Dict[str, Any],
    *,
    context_hash: str,
    geometry_hash: str,
    tenant_id: Optional[str] = None,
    farm_id: Optional[str] = None,
    valid_time: Optional[Any] = None,
    knowledge_cutoff_time: Optional[Any] = None,
    worker_contract_version: Optional[str] = None,
    mode: Optional[str] = None,
    require_scoped: bool = False,
) -> str:
    """Publish an immutable evidence node and atomically advance its scoped or legacy head.

    The returned reference is always the write-once content-addressed node.
    The per-plot/per-scope latest file is only a discovery head and must never be bound
    into a worker record or used for durable scientific lineage.
    """
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    plot_id_str = str(result.get("plot_id", ""))
    eff_tenant, eff_farm = _resolve_consistent_scope_ids(
        result, tenant_id=tenant_id, farm_id=farm_id
    )
    eff_valid_time = _normalize_opt_time(valid_time) or _extract_result_valid_time(result)
    eff_cutoff = _normalize_opt_time(knowledge_cutoff_time) or _extract_result_knowledge_cutoff(result)
    eff_worker_ver = _clean_opt_str(worker_contract_version) or _clean_opt_str(
        result.get("worker_contract_version")
    )
    eff_mode = _clean_opt_str(mode) or _clean_opt_str(result.get("mode"))

    if require_scoped:
        _validate_strict_scope_or_raise(
            tenant_id=eff_tenant,
            farm_id=eff_farm,
            plot_id=plot_id_str,
            geometry_hash=str(geometry_hash or ""),
        )

    is_scoped = bool(eff_tenant or eff_farm)
    if is_scoped:
        path = _scoped_path(
            plot_id_str,
            tenant_id=eff_tenant,
            farm_id=eff_farm,
            geometry_hash=str(geometry_hash or ""),
        )
        path.parent.mkdir(parents=True, exist_ok=True)
    else:
        path = _path(plot_id_str)

    previous = _read_envelope(path) or {}
    snapshot_id = compute_snapshot_id(
        result,
        geometry_hash=geometry_hash,
        tenant_id=eff_tenant or None,
        farm_id=eff_farm or None,
        valid_time=eff_valid_time or None,
        knowledge_cutoff_time=eff_cutoff or None,
        worker_contract_version=eff_worker_ver or None,
        mode=eff_mode or None,
        require_scoped=require_scoped,
    )
    plot_state = result.get("plot_state_artifact") if isinstance(result.get("plot_state_artifact"), Mapping) else {}
    evidence_cutoff_val = eff_cutoff or _normalize_opt_time(
        result.get("evidence_cutoff_at") or plot_state.get("evidence_cutoff_at") or plot_state.get("as_of")
    )

    candidate_envelope: Dict[str, Any] = {
        "contract_version": SNAPSHOT_CONTRACT_VERSION,
        "snapshot_id": snapshot_id,
        "plot_id": result.get("plot_id"),
        "geometry_hash": geometry_hash,
        "context_hash": context_hash,
        "output_content_hash": _output_content_hash(result),
        "published_at": datetime.now(timezone.utc).isoformat(),
        "supersedes_snapshot_id": previous.get("snapshot_id"),
        "result": result,
    }
    if eff_tenant:
        candidate_envelope["tenant_id"] = eff_tenant
    if eff_farm:
        candidate_envelope["farm_id"] = eff_farm
    if is_scoped:
        candidate_envelope["scope_hash"] = _compute_scoped_head_hash(
            tenant_id=eff_tenant,
            farm_id=eff_farm,
            plot_id=plot_id_str,
            geometry_hash=str(geometry_hash or ""),
        )
    if eff_valid_time:
        candidate_envelope["valid_time"] = eff_valid_time
    if eff_cutoff:
        candidate_envelope["knowledge_cutoff_time"] = eff_cutoff
    if evidence_cutoff_val:
        candidate_envelope["evidence_cutoff_at"] = evidence_cutoff_val
    if eff_worker_ver:
        candidate_envelope["worker_contract_version"] = eff_worker_ver
    if eff_mode:
        candidate_envelope["mode"] = eff_mode

    if knowledge_cutoff_time is not None or eff_cutoff:
        cutoff_to_check = knowledge_cutoff_time if knowledge_cutoff_time is not None else eff_cutoff
        if not _snapshot_respects_knowledge_cutoff(candidate_envelope, result, cutoff_to_check):
            raise SnapshotIntegrityError(
                f"snapshot_violates_knowledge_cutoff_time:{cutoff_to_check!r}"
            )

    # The caller and every downstream layer receive the exact same identity.
    result["snapshot_id"] = snapshot_id
    result["intelligence_snapshot_id"] = snapshot_id

    SNAPSHOT_NODE_DIR.mkdir(parents=True, exist_ok=True)
    node_path = _node_path_for(snapshot_id)
    # Content-addressed nodes are write-once.  O_EXCL closes the exists/replace
    # race between two workers publishing the same scientific result.
    try:
        descriptor = os.open(
            node_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        )
    except FileExistsError:
        envelope = _read_envelope(node_path)
        if not envelope or not _validate_envelope(
            envelope,
            snapshot_id=snapshot_id,
            plot_id=plot_id_str,
            geometry_hash=geometry_hash,
            tenant_id=eff_tenant or None,
            farm_id=eff_farm or None,
            valid_time=eff_valid_time or None,
            knowledge_cutoff_time=eff_cutoff or None,
            worker_contract_version=eff_worker_ver or None,
            mode=eff_mode or None,
            require_scoped=require_scoped,
        ):
            raise SnapshotIntegrityError(
                "existing immutable ASMAE snapshot node failed validation"
            )
    else:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(candidate_envelope, handle, sort_keys=True, default=str)
            handle.flush()
            os.fsync(handle.fileno())
        envelope = candidate_envelope

    # Reuse the immutable node exactly as it was committed.  A later latest
    # head is allowed to move, but it can never replace or rewrite this node.
    head_envelope = dict(envelope)
    head_envelope["supersedes_snapshot_id"] = previous.get("snapshot_id")
    temporary = path.with_suffix(
        path.suffix + f".{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )
    try:
        with open(temporary, "x", encoding="utf-8") as handle:
            json.dump(head_envelope, handle, sort_keys=True, default=str)
            handle.flush()
            os.fsync(handle.fileno())
        last_error = None
        for attempt in range(8):
            try:
                os.replace(temporary, path)
                break
            except OSError as exc:
                last_error = exc
                if attempt == 7:
                    raise
                time.sleep(0.01 * (2 ** attempt))
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
    return str(node_path)


def load_snapshot_exact(
    *,
    plot_id: str,
    geometry_hash: str,
    snapshot_ref: Optional[str] = None,
    snapshot_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    farm_id: Optional[str] = None,
    valid_time: Optional[Any] = None,
    knowledge_cutoff_time: Optional[Any] = None,
    worker_contract_version: Optional[str] = None,
    mode: Optional[str] = None,
    require_scoped: bool = False,
) -> Optional[Dict[str, Any]]:
    """Load exactly one validated immutable node for a plot/grid identity.

    Callers must provide a content-addressed ``snapshot_ref`` or
    ``snapshot_id``.  Passing both is permitted only when they agree.  This
    intentionally cannot follow the mutable latest head.
    """
    if not plot_id or not geometry_hash:
        raise SnapshotIntegrityError("exact snapshot loading requires plot and geometry")
    if require_scoped:
        _validate_strict_scope_or_raise(
            tenant_id=_clean_opt_str(tenant_id),
            farm_id=_clean_opt_str(farm_id),
            plot_id=str(plot_id),
            geometry_hash=str(geometry_hash),
        )
    ref_id = _snapshot_id_from_ref(snapshot_ref) if snapshot_ref else None
    if snapshot_id and ref_id and str(snapshot_id) != ref_id:
        raise SnapshotIntegrityError("snapshot_ref and snapshot_id do not agree")
    requested_id = str(snapshot_id or ref_id or "")
    if not requested_id:
        raise SnapshotIntegrityError("exact snapshot loading requires snapshot_ref or snapshot_id")
    node_path = _node_path_for(requested_id)
    envelope = _read_envelope(node_path)
    if not envelope or not _validate_envelope(
        envelope,
        snapshot_id=requested_id,
        plot_id=str(plot_id),
        geometry_hash=str(geometry_hash),
        tenant_id=tenant_id,
        farm_id=farm_id,
        valid_time=valid_time,
        knowledge_cutoff_time=knowledge_cutoff_time,
        worker_contract_version=worker_contract_version,
        mode=mode,
        require_scoped=require_scoped,
    ):
        return None
    result = dict(envelope["result"])
    try:
        published = datetime.fromisoformat(
            str(envelope.get("published_at", "")).replace("Z", "+00:00")
        )
        age_days = max(
            0.0,
            (datetime.now(timezone.utc) - published.astimezone(timezone.utc)).total_seconds()
            / 86400.0,
        )
    except (ValueError, TypeError):
        age_days = None
    result["snapshot_status"] = "immutable_exact"
    result["snapshot_age_days"] = age_days
    result["snapshot_ref"] = str(node_path)
    result["snapshot_id"] = requested_id
    result["intelligence_snapshot_id"] = requested_id
    result.setdefault("geometry_hash", envelope.get("geometry_hash"))
    result.setdefault("snapshot_published_at", envelope.get("published_at"))
    if envelope.get("tenant_id"):
        result.setdefault("tenant_id", envelope.get("tenant_id"))
    if envelope.get("farm_id"):
        result.setdefault("farm_id", envelope.get("farm_id"))
    return result


def load_latest_snapshot(
    plot_id: str,
    geometry_hash: Optional[str] = None,
    *,
    tenant_id: Optional[str] = None,
    farm_id: Optional[str] = None,
    valid_time: Optional[Any] = None,
    knowledge_cutoff_time: Optional[Any] = None,
    worker_contract_version: Optional[str] = None,
    mode: Optional[str] = None,
    require_scoped: bool = False,
) -> Optional[Dict[str, Any]]:
    eff_tenant = _clean_opt_str(tenant_id)
    eff_farm = _clean_opt_str(farm_id)
    if require_scoped:
        _validate_strict_scope_or_raise(
            tenant_id=eff_tenant,
            farm_id=eff_farm,
            plot_id=str(plot_id or ""),
            geometry_hash=str(geometry_hash or ""),
        )
    if eff_tenant or eff_farm:
        if not geometry_hash:
            return None
        path = _scoped_path(
            str(plot_id),
            tenant_id=eff_tenant,
            farm_id=eff_farm,
            geometry_hash=str(geometry_hash),
        )
    else:
        path = _path(plot_id)
    envelope = _read_envelope(path)
    if not envelope or not _validate_envelope(
        envelope,
        plot_id=str(plot_id),
        geometry_hash=geometry_hash,
        tenant_id=tenant_id,
        farm_id=farm_id,
        valid_time=valid_time,
        knowledge_cutoff_time=knowledge_cutoff_time,
        worker_contract_version=worker_contract_version,
        mode=mode,
        require_scoped=require_scoped,
    ):
        return None
    stored_geometry = str(envelope.get("geometry_hash") or "")
    if geometry_hash and stored_geometry != geometry_hash:
        return None
    result = load_snapshot_exact(
        plot_id=str(plot_id),
        geometry_hash=stored_geometry,
        snapshot_id=str(envelope.get("snapshot_id") or ""),
        tenant_id=tenant_id,
        farm_id=farm_id,
        valid_time=valid_time,
        knowledge_cutoff_time=knowledge_cutoff_time,
        worker_contract_version=worker_contract_version,
        mode=mode,
        require_scoped=require_scoped,
    )
    if result is None:
        return None
    result["snapshot_status"] = "latest_known_good"
    return result


def snapshot_is_compatible(
    plot_id: str,
    *,
    geometry_hash: str,
    snapshot_id: Optional[str],
    crop_posterior_lineage: str = "",
    tenant_id: Optional[str] = None,
    farm_id: Optional[str] = None,
    valid_time: Optional[Any] = None,
    knowledge_cutoff_time: Optional[Any] = None,
    worker_contract_version: Optional[str] = None,
    mode: Optional[str] = None,
    require_scoped: bool = False,
) -> bool:
    if not snapshot_id:
        return False
    try:
        snapshot = load_snapshot_exact(
            plot_id=plot_id,
            geometry_hash=geometry_hash,
            snapshot_id=snapshot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            valid_time=valid_time,
            knowledge_cutoff_time=knowledge_cutoff_time,
            worker_contract_version=worker_contract_version,
            mode=mode,
            require_scoped=require_scoped,
        )
    except SnapshotIntegrityError:
        return False
    if not snapshot:
        return False
    if crop_posterior_lineage and snapshot.get(
        "crop_posterior_lineage"
    ) != crop_posterior_lineage:
        return False
    return True

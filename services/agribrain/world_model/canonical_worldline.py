"""R5.0: Canonical worldline service — system-wide owner.

This is the SINGLE canonical implementation for plot worldline events.
It validates, assigns identity, and persists events. ASMAE and other
layers propose events through WorldlineEventProposal but do NOT
directly write or assign canonical identity.

Migration path from layer05_asmae/history/worldline_service.py:
  R5.0: This module created; old module becomes delegating adapter.
  R5.1: Internal callers migrated.
  R5.2: External import warnings become test errors.
  R5.3: Adapter removed after artifact compatibility review.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from services.agribrain.scientific_contracts.exceptions import ContractViolation

try:
    from services.agribrain.common.plot_namespace import (
        DomainScopeKey,
        LeaseLostError,
        PlotNamespace,
        compute_domain_scope_hash,
        is_placeholder_identifier,
        resolve_and_validate_fencing_generation,
        validate_strict_scope_identifier,
    )
except ImportError:  # pragma: no cover - short PYTHONPATH fallback
    from common.plot_namespace import (  # type: ignore[no-redef]
        DomainScopeKey,
        LeaseLostError,
        PlotNamespace,
        compute_domain_scope_hash,
        is_placeholder_identifier,
        resolve_and_validate_fencing_generation,
        validate_strict_scope_identifier,
    )

_STRICT_FORBIDDEN_PLACEHOLDERS = frozenset({
    "default_tenant",
    "default",
    "f750290c",
    "g1",
    "e1",
    "default_plot",
    "default_farm",
    "default_geom",
    "default_cycle",
})


def _is_strict_placeholder(value: Any) -> bool:
    if is_placeholder_identifier(value):
        return True
    raw = str(value).strip().lower()
    unprefixed = raw[7:] if raw.startswith("sha256:") else raw
    return raw in _STRICT_FORBIDDEN_PLACEHOLDERS or unprefixed in _STRICT_FORBIDDEN_PLACEHOLDERS


def _canonical_geometry_key(
    geometry_hash: Optional[str] = None,
    geometry_version: Optional[str] = None,
) -> str:
    """Normalize geometry_hash and geometry_version equivalence (including sha256: prefix)."""
    gh = str(geometry_hash or "").strip()
    gv = str(geometry_version or "").strip()
    if gh and gv:
        gh_canon = gh[7:] if gh.lower().startswith("sha256:") else gh
        gv_canon = gv[7:] if gv.lower().startswith("sha256:") else gv
        if gh_canon != gv_canon:
            raise ValueError(
                f"geometry_hash_and_geometry_version_mismatch:geometry_hash={gh!r}:geometry_version={gv!r}"
            )
        return gh_canon
    raw = gh or gv
    if not raw:
        return ""
    return raw[7:] if raw.lower().startswith("sha256:") else raw


def _resolve_raw_geometry(
    geometry_hash: Optional[str] = None,
    geometry_version: Optional[str] = None,
) -> str:
    """Validate geometry_hash/geometry_version equivalence and return the canonical raw token."""
    _canonical_geometry_key(geometry_hash, geometry_version)
    gh = str(geometry_hash or "").strip()
    gv = str(geometry_version or "").strip()
    return gh or gv


def _resolve_effective_farm_id(farm_id: Optional[str], namespace: str) -> str:
    if farm_id is not None and str(farm_id).strip():
        return str(farm_id).strip()
    ns_clean = str(namespace or "").strip()
    if ns_clean and ns_clean.lower() != "default":
        return ns_clean
    return ""


def _compute_worldline_scope_hash(
    tenant_id: str,
    farm_id: str,
    plot_id: str,
    geometry_hash: str,
    namespace: str = "default",
) -> str:
    t_id = str(tenant_id or "").strip()
    f_id = str(farm_id or "").strip()
    p_id = str(plot_id or "").strip()
    g_key = str(geometry_hash or "").strip()
    ns = str(namespace or "").strip() or "default"
    if (
        not is_placeholder_identifier(t_id)
        and not is_placeholder_identifier(f_id)
        and not is_placeholder_identifier(p_id)
        and not is_placeholder_identifier(g_key)
    ):
        try:
            return compute_domain_scope_hash(t_id, f_id, p_id, g_key, ns)
        except ValueError:
            pass
    canonical_key = json.dumps(
        [t_id, f_id, p_id, g_key, ns],
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical_key.encode("utf-8")).hexdigest()


def _validate_and_resolve_worldline_scope(
    *,
    tenant_id: str,
    farm_id: Optional[str],
    namespace: str,
    plot_id: str,
    geometry_hash: Optional[str] = None,
    geometry_version: Optional[str] = None,
    require_complete_scope: bool = False,
    require_geometry: bool = True,
) -> Tuple[str, str, str, str, str, str]:
    """Resolve and optionally enforce strict scope identity and return (tenant_id, eff_farm, namespace, plot_id, canon_geom, scope_hash)."""
    t_clean = str(tenant_id or "").strip()
    ns_clean = str(namespace or "").strip()
    p_clean = str(plot_id or "").strip()
    eff_farm = _resolve_effective_farm_id(farm_id, ns_clean)
    raw_geom = _resolve_raw_geometry(geometry_hash, geometry_version)
    canon_geom = _canonical_geometry_key(geometry_hash, geometry_version)

    if require_complete_scope:
        if _is_strict_placeholder(t_clean):
            raise ValueError(f"invalid_or_placeholder_scope_tenant_id:{tenant_id!r}")
        validate_strict_scope_identifier(t_clean, field_name="tenant_id")
        if _is_strict_placeholder(eff_farm):
            raise ValueError(f"invalid_or_placeholder_scope_farm_id:{(farm_id if farm_id is not None else namespace)!r}")
        validate_strict_scope_identifier(eff_farm, field_name="farm_id")
        if _is_strict_placeholder(p_clean):
            raise ValueError(f"invalid_or_placeholder_scope_plot_id:{plot_id!r}")
        validate_strict_scope_identifier(p_clean, field_name="plot_id")
        if require_geometry:
            if _is_strict_placeholder(raw_geom):
                raise ValueError(
                    f"invalid_or_placeholder_scope_geometry_hash:{(geometry_hash or geometry_version)!r}"
                )
            validate_strict_scope_identifier(raw_geom, field_name="geometry_hash")
            # Construct canonical DomainScopeKey preserving exact geometry_hash (never strip 'sha256:')
            dsk = DomainScopeKey(
                tenant_id=t_clean,
                farm_id=eff_farm,
                plot_id=p_clean,
                geometry_hash=raw_geom,
                namespace=ns_clean or "default",
            )
            return t_clean, eff_farm, dsk.namespace, p_clean, canon_geom, dsk.scope_hash

    scope_hash = _compute_worldline_scope_hash(
        t_clean,
        eff_farm,
        p_clean,
        raw_geom,
        ns_clean or "default",
    )
    return t_clean, eff_farm, ns_clean or "default", p_clean, canon_geom, scope_hash


class SecurityViolation(ContractViolation):
    """Raised when an operation violates filesystem containment or namespace boundaries."""
    pass


class CorruptedWorldlineError(ContractViolation):
    """Raised when a worldline file exists but contains corrupted or invalid JSON."""
    pass


class ConcurrencyConflictError(ContractViolation):
    """Raised when a compare-and-swap on predecessor head detects concurrent update."""
    pass


CAS_UNSET = object()


from .event_identity import (
    WORLDLINE_CONTRACT_VERSION,
    WORLDLINE_IDENTITY_V2,
    EventIdentityInput,
    EventIdentityRecord,
    ExternalParentRef,
    ParentRef,
    compute_payload_hash,
    compute_v2_identity,
)

logger = logging.getLogger(__name__)


CANONICAL_WORLDLINE_ROOT = (
    Path(__file__).resolve().parents[1] / "artifacts" / "plot_worldlines"
)

VOLATILE_IDENTITY_KEYS = {
    "generated_at",
    "published_at",
    "run_started_at",
    "run_completed_at",
    "artifact_published_at",
    "render_published_at",
    "evidence_hash",
    "interval_hash",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_utc_iso(val: Any) -> datetime:
    """Parse timestamp into UTC timezone-aware datetime."""
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc)
        return val.astimezone(timezone.utc)
    if hasattr(val, "isoformat") and not isinstance(val, str):
        val = val.isoformat()
    s = str(val or "").strip()
    if not s:
        raise ValueError("Timestamp cannot be blank")
    s = s.replace("Z", "+00:00")
    if len(s) == 10 and s.count("-") == 2:
        dt = datetime.fromisoformat(s).replace(hour=23, minute=59, second=59, microsecond=999999, tzinfo=timezone.utc)
    else:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _stable(value: Any) -> str:
    return compute_payload_hash(_public(value))


def _public(value: Any) -> Any:
    """Strip volatile keys from payload for identity computation."""
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, Mapping):
        return {
            str(key): _public(item)
            for key, item in value.items()
            if str(key) not in VOLATILE_IDENTITY_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_public(item) for item in value]
    if hasattr(value, "__dict__"):
        return {
            key: _public(item)
            for key, item in vars(value).items()
            if not key.startswith("_") and key not in VOLATILE_IDENTITY_KEYS
        }
    return value


def _canonical_parent(parent: Any) -> tuple[str, Optional[Dict[str, Any]]]:
    if isinstance(parent, ExternalParentRef):
        return parent.identity_token(), parent.to_dict()
    if isinstance(parent, ParentRef):
        parent.validate()
        return parent.event_id, None
    if isinstance(parent, str) and parent.strip():
        return parent.strip(), None
    raise ValueError("parent references must be ParentRef, ExternalParentRef, or nonblank internal event ID")


def compute_canonical_journal_digest(events: Sequence[Mapping[str, Any]]) -> str:
    """Compute SHA-256 digest over canonical bitemporal event entries.

    Binds bitemporal authority across:
    - sequence: continuous integer sequence
    - event_id: canonical v2 event identity
    - committed_at: physical transaction commit timestamp
    - observation_or_valid_time: valid time T
    - effective_at: effective timestamp
    - payload_hash: cryptographic hash of scientific payload
    - parent_event_ids: sorted parent lineage
    - authority: signing/authorizing authority reference
    - event_type: typed event role

    Any post-hoc mutation of committed_at, sequence, or lineage produces
    an immediate digest mismatch and fails closed.
    """
    tokens = []
    for e in events:
        seq = str(e.get("sequence") or "")
        ev_id = str(e.get("event_id") or "")
        comm = str(e.get("committed_at") or "")
        valid_t = str(e.get("observation_or_valid_time") or "")
        eff_t = str(e.get("effective_at") or "")
        p_hash = str(e.get("payload_hash") or "")
        parents = ",".join(sorted(str(p) for p in (e.get("parent_event_ids") or [])))
        auth = str(e.get("authority") or e.get("authority_ref") or "")
        ev_type = str(e.get("event_type") or "")
        token = f"{seq}|{ev_id}|{comm}|{valid_t}|{eff_t}|{p_hash}|{parents}|{auth}|{ev_type}"
        tokens.append(token)
    return hashlib.sha256("::".join(tokens).encode("utf-8")).hexdigest() if tokens else ""


class CanonicalWorldlineService:
    """System-wide canonical worldline service.

    Owns the single backing store for all plot worldline events.
    ASMAE and other layers interact through proposals, not direct writes.
    """

    def __init__(
        self,
        root: Optional[Union[Path, str]] = None,
        durable_anchor_root: Optional[Union[Path, str]] = None,
        require_durable_anchor: Optional[bool] = None,
        require_complete_scope: bool = False,
    ) -> None:
        self.require_complete_scope = bool(require_complete_scope)
        if root is not None:
            clean_str = str(root).strip()
            if not clean_str:
                raise ValueError("worldline root cannot be empty string")
            if ".." in clean_str.split("/") or ".." in clean_str.split("\\"):
                raise SecurityViolation(f"Path traversal in worldline root: {clean_str}")
            self.root = Path(clean_str).resolve()
        else:
            self.root = Path(CANONICAL_WORLDLINE_ROOT).resolve()

        anchor_env = durable_anchor_root or os.environ.get("CANONICAL_DURABLE_CHECKPOINT_ROOT")
        if anchor_env:
            clean_anchor = str(anchor_env).strip()
            if ".." in clean_anchor.split("/") or ".." in clean_anchor.split("\\"):
                raise SecurityViolation(f"Path traversal in durable checkpoint root: {clean_anchor}")
            self.durable_anchor_root: Optional[Path] = Path(clean_anchor).resolve()
        else:
            self.durable_anchor_root = None

        if require_durable_anchor is None:
            self.require_durable_anchor = os.environ.get(
                "CANONICAL_REQUIRE_DURABLE_ANCHOR", ""
            ).lower() in ("true", "1", "yes")
        else:
            self.require_durable_anchor = bool(require_durable_anchor)

        if self.require_durable_anchor:
            if not self.durable_anchor_root:
                raise CorruptedWorldlineError("Authoritative historical replay requires configured durable_anchor_root")
            if not self.durable_anchor_root.exists() or not self.durable_anchor_root.is_dir():
                raise CorruptedWorldlineError(
                    f"Authoritative historical replay requires accessible and mounted durable anchor root: {self.durable_anchor_root}"
                )

    @staticmethod
    def _plot_key(plot_id: str) -> str:
        return hashlib.sha256(str(plot_id).encode("utf-8")).hexdigest()[:32]

    def _plot_dir(self, plot_id: str, tenant_id: str = "default_tenant", namespace: str = "default") -> Path:
        if not str(plot_id).strip():
            raise ValueError("plot_id is required")
        t_clean = str(tenant_id).strip()
        ns_clean = str(namespace).strip()
        if not t_clean:
            raise ValueError("tenant_id is required")
        if not ns_clean:
            raise ValueError("namespace is required")

        for seg in (t_clean, ns_clean):
            if ".." in seg or "/" in seg or "\\" in seg:
                raise SecurityViolation(f"Path traversal detected in tenant or namespace: {seg}")

        resolved_root = self.root.resolve()
        target = (self.root / t_clean / ns_clean / self._plot_key(plot_id)).resolve()
        if not target.is_relative_to(resolved_root):
            raise SecurityViolation(f"Path traversal detected in worldline access: {target}")
        return target

    def _head_path(self, plot_id: str, tenant_id: str = "default_tenant", namespace: str = "default") -> Path:
        return self._plot_dir(plot_id, tenant_id, namespace) / "head.json"

    def _event_path(self, plot_id: str, event_id: str, tenant_id: str = "default_tenant", namespace: str = "default") -> Path:
        clean_eid = str(event_id).strip()
        if not clean_eid or ".." in clean_eid or "/" in clean_eid or "\\" in clean_eid:
            raise SecurityViolation(f"Invalid event_id {event_id}: path traversal characters not permitted")
        plot_events = (self._plot_dir(plot_id, tenant_id, namespace) / "events").resolve()
        target = (plot_events / f"{clean_eid}.json").resolve()
        if not target.is_relative_to(plot_events):
            raise SecurityViolation(f"Event ID {event_id} escapes plot events directory")
        return target

    @staticmethod
    def _read(path: Path) -> Dict[str, Any]:
        if not path.exists():
            return {}
        try:
            content = path.read_text(encoding="utf-8")
            if not content.strip():
                raise CorruptedWorldlineError(f"Empty worldline file at {path}")
            value = json.loads(content)
            if not isinstance(value, dict):
                raise CorruptedWorldlineError(f"Worldline file at {path} did not contain a JSON object")
            return value
        except json.JSONDecodeError as exc:
            raise CorruptedWorldlineError(f"Worldline storage corruption at {path}: {exc}") from exc
        except OSError as exc:
            raise CorruptedWorldlineError(f"Failed to read worldline file at {path}: {exc}") from exc

    @staticmethod
    def _atomic(path: Path, payload: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(
            path.suffix
            + f".{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp"
        )
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, default=str)
            handle.flush()
            os.fsync(handle.fileno())
        last_error = None
        for attempt in range(8):
            try:
                os.replace(temporary, path)
                return
            except OSError as exc:
                last_error = exc
                time.sleep(0.01 * (2 ** attempt))
        temporary.unlink(missing_ok=True)
        raise last_error or OSError(f"could not publish worldline file {path}")

    @contextmanager
    def _head_lock(self, plot_id: str, tenant_id: str = "default_tenant", namespace: str = "default"):
        plot_dir = self._plot_dir(plot_id, tenant_id, namespace)
        plot_dir.mkdir(parents=True, exist_ok=True)
        lock_path = plot_dir / "head.lock"
        descriptor = None
        for _ in range(100):
            try:
                descriptor = os.open(
                    str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY
                )
                break
            except FileExistsError:
                try:
                    if time.time() - lock_path.stat().st_mtime > 180.0:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                time.sleep(0.01)
        if descriptor is None:
            raise TimeoutError("plot worldline head is locked")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(str(os.getpid()))
            yield
        finally:
            try:
                lock_path.unlink()
            except OSError:
                pass

    def load_head(self, plot_id: str, tenant_id: str = "default_tenant", namespace: str = "default") -> Dict[str, Any]:
        """Load current head state for a tenant plot."""
        return self._read(self._head_path(plot_id, tenant_id, namespace))

    def _hydraulic_head_path(self, plot_id: str, tenant_id: str = "default_tenant", namespace: str = "default") -> Path:
        return self._plot_dir(plot_id, tenant_id, namespace) / "hydraulic_head.json"

    @staticmethod
    def _farm_checkpoint_partition(farm_id: Optional[str], namespace: str) -> str:
        eff_farm = _resolve_effective_farm_id(farm_id, namespace)
        ns_clean = str(namespace or "").strip() or "default"
        if eff_farm and eff_farm != ns_clean:
            if ".." in eff_farm or "/" in eff_farm or "\\" in eff_farm:
                raise SecurityViolation(f"Path traversal detected in farm_id: {eff_farm}")
            return hashlib.sha256(eff_farm.encode("utf-8")).hexdigest()[:24]
        return ""

    def _hydraulic_checkpoint_path(
        self,
        plot_id: str,
        checkpoint_id: str,
        tenant_id: str = "default_tenant",
        namespace: str = "default",
        farm_id: Optional[str] = None,
    ) -> Path:
        clean_id = str(checkpoint_id).strip()
        if not clean_id or ".." in clean_id or "/" in clean_id or "\\" in clean_id:
            raise ValueError(f"Invalid checkpoint_id {checkpoint_id}: path traversal characters not permitted")
        checkpoints_dir = (self._plot_dir(plot_id, tenant_id, namespace) / "checkpoints").resolve()
        farm_part = self._farm_checkpoint_partition(farm_id, namespace)
        base_dir = (checkpoints_dir / "farms" / farm_part).resolve() if farm_part else checkpoints_dir
        target_path = (base_dir / f"{clean_id}.json").resolve()
        try:
            target_path.relative_to(checkpoints_dir)
        except ValueError:
            raise ValueError(f"Checkpoint ID {checkpoint_id} escapes checkpoints directory")
        return target_path

    def _read_hydraulic_checkpoint_for_farm(
        self,
        plot_id: str,
        checkpoint_id: str,
        tenant_id: str,
        namespace: str,
        *,
        eff_farm: str,
        explicit_farm: bool,
    ) -> Dict[str, Any]:
        cp_path = self._hydraulic_checkpoint_path(
            plot_id,
            checkpoint_id,
            tenant_id,
            namespace,
            farm_id=eff_farm if explicit_farm else None,
        )
        res = self._read(cp_path)
        if res:
            return res
        if explicit_farm:
            # Backward-compatible read of pre-partitioned checkpoint only if its farm_id matches
            legacy_path = self._hydraulic_checkpoint_path(
                plot_id, checkpoint_id, tenant_id, namespace, farm_id=None
            )
            legacy_res = self._read(legacy_path)
            if legacy_res and str(legacy_res.get("farm_id") or "") == eff_farm:
                return legacy_res
        return {}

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
        """Load latest committed hydraulic checkpoint for a tenant plot, optionally scoped by cycle/geometry/farm."""
        head_data = self._read(self._hydraulic_head_path(plot_id, tenant_id, namespace))
        if not head_data or not head_data.get("latest_checkpoint_id"):
            return None

        resolved_geom_arg = _resolve_raw_geometry(geometry_hash, geometry_version) if (geometry_hash is not None or geometry_version is not None) else None
        canon_geom_arg = _canonical_geometry_key(geometry_hash, geometry_version) if resolved_geom_arg is not None else None
        eff_farm = _resolve_effective_farm_id(farm_id, namespace)
        explicit_farm = bool(farm_id is not None and str(farm_id).strip() and str(farm_id).strip() != str(namespace).strip())

        def _attach_seq(rec: Dict[str, Any], cp_id_val: str, matched_key: Optional[str]) -> Dict[str, Any]:
            res_out = dict(rec)
            scoped_seqs = head_data.get("scoped_sequences", {}) or {}
            cp_seqs = head_data.get("checkpoint_sequences", {}) or {}
            pub_seq = None
            if matched_key is not None and scoped_seqs.get(matched_key) is not None:
                pub_seq = scoped_seqs[matched_key]
            elif explicit_farm and cp_seqs.get(f"{eff_farm}::{cp_id_val}") is not None:
                pub_seq = cp_seqs[f"{eff_farm}::{cp_id_val}"]
            elif (not explicit_farm) and cp_seqs.get(cp_id_val) is not None:
                pub_seq = cp_seqs[cp_id_val]
            elif head_data.get("latest_checkpoint_id") == cp_id_val and (
                not explicit_farm or str(head_data.get("farm_id") or "") == eff_farm
            ) and head_data.get("sequence"):
                pub_seq = int(head_data["sequence"])
            if pub_seq is not None:
                res_out["sequence"] = pub_seq
                res_out["publication_generation"] = pub_seq
            return res_out

        # Check if caller requested specific cycle/geometry/farm scope
        if cycle_id is not None or resolved_geom_arg is not None or explicit_farm:
            c_target = cycle_id or "default_cycle"
            g_target = resolved_geom_arg or "default_geom"
            g_canon_target = canon_geom_arg or _canonical_geometry_key(None, g_target)
            candidate_scope_keys = []
            if explicit_farm:
                candidate_scope_keys.append(f"{eff_farm}::{c_target}::{g_canon_target}")
                if g_target != g_canon_target:
                    candidate_scope_keys.append(f"{eff_farm}::{c_target}::{g_target}")
            else:
                candidate_scope_keys.append(f"{c_target}::{g_canon_target}")
                if g_target != g_canon_target:
                    candidate_scope_keys.append(f"{c_target}::{g_target}")
            scoped_heads = head_data.get("scoped_heads", {}) or {}
            matched_scope_key = next((k for k in candidate_scope_keys if k in scoped_heads), None)
            if matched_scope_key is not None:
                cp_id = scoped_heads[matched_scope_key]
                res = self._read_hydraulic_checkpoint_for_farm(
                    plot_id, cp_id, tenant_id, namespace, eff_farm=eff_farm, explicit_farm=explicit_farm
                )
                if res:
                    return _attach_seq(res, cp_id, matched_scope_key)

            # Fallback: traverse predecessor chain starting from latest_checkpoint_id
            curr_id = head_data.get("latest_checkpoint_id")
            visited = set()
            while curr_id and curr_id not in visited:
                visited.add(curr_id)
                cp_data = self._read_hydraulic_checkpoint_for_farm(
                    plot_id, curr_id, tenant_id, namespace, eff_farm=eff_farm, explicit_farm=explicit_farm
                )
                if not cp_data:
                    break
                cp_cycle = cp_data.get("cycle_id", "default_cycle")
                cp_geom_raw = cp_data.get("geometry_version") or cp_data.get("geometry_hash") or "default_geom"
                cp_geom_canon = _canonical_geometry_key(None, cp_geom_raw)
                cp_farm = str(cp_data.get("farm_id") or "")
                farm_matches = (not explicit_farm) or (cp_farm == eff_farm)
                if cp_cycle == c_target and (cp_geom_raw == g_target or cp_geom_canon == g_canon_target) and farm_matches:
                    return _attach_seq(cp_data, curr_id, None)
                curr_id = cp_data.get("predecessor_head")

            return None

        cp_id = head_data.get("latest_checkpoint_id")
        head_farm = str(head_data.get("farm_id") or "").strip()
        head_explicit_farm = bool(head_farm and head_farm != str(namespace).strip())
        res = self._read_hydraulic_checkpoint_for_farm(
            plot_id,
            cp_id,
            tenant_id,
            namespace,
            eff_farm=head_farm,
            explicit_farm=head_explicit_farm,
        )
        if res:
            res_out = dict(res)
            cp_seqs = head_data.get("checkpoint_sequences", {}) or {}
            pub_seq = (
                cp_seqs.get(f"{head_farm}::{cp_id}")
                if head_explicit_farm and cp_seqs.get(f"{head_farm}::{cp_id}") is not None
                else cp_seqs.get(cp_id)
            )
            if pub_seq is not None:
                res_out["sequence"] = pub_seq
                res_out["publication_generation"] = pub_seq
            elif head_data.get("sequence"):
                res_out["sequence"] = int(head_data["sequence"])
                res_out["publication_generation"] = int(head_data["sequence"])
            return res_out
        return None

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
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
        require_complete_scope: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Commit a scoped hydraulic checkpoint with compare-and-swap on predecessor head and fencing enforcement."""
        strict_scope = (
            self.require_complete_scope
            if require_complete_scope is None
            else bool(require_complete_scope)
        )
        # Normalize geometry_hash and geometry_version equivalence.
        if geometry_hash is not None and str(geometry_hash).strip():
            if geometry_version != "default_geom" and str(geometry_version or "").strip():
                _canonical_geometry_key(geometry_hash, geometry_version)
            effective_geometry_version = str(geometry_hash).strip()
        else:
            effective_geometry_version = str(geometry_version or "default_geom").strip() or "default_geom"

        t_clean, eff_farm, ns_clean, p_clean, canon_geom, scope_hash = _validate_and_resolve_worldline_scope(
            tenant_id=tenant_id,
            farm_id=farm_id,
            namespace=namespace,
            plot_id=plot_id,
            geometry_hash=geometry_hash,
            geometry_version=effective_geometry_version,
            require_complete_scope=strict_scope,
            require_geometry=True,
        )
        explicit_farm = bool(farm_id is not None and str(farm_id).strip() and str(farm_id).strip() != ns_clean)
        clean_id = str(checkpoint_id).strip()

        # R08 + R17: Checkpoint path containment validation (farm-partitioned on shared namespace)
        cp_path = self._hydraulic_checkpoint_path(
            p_clean,
            checkpoint_id,
            t_clean,
            ns_clean,
            farm_id=eff_farm if explicit_farm else None,
        )
        wm_path = self._fencing_watermark_path(p_clean, t_clean, ns_clean)

        with self._head_lock(p_clean, t_clean, ns_clean):
            eff_generation, wm_data, _effective_min, exact_min = self._enforce_fencing_unlocked(
                wm_path=wm_path,
                scope_hash=scope_hash,
                eff_farm=eff_farm,
                canon_geom=canon_geom,
                fencing_guard=fencing_guard,
                fencing_generation=fencing_generation,
            )

            head_path = self._hydraulic_head_path(p_clean, t_clean, ns_clean)
            current_head = self._read(head_path)
            current_head_id = current_head.get("head_hash") or current_head.get("latest_checkpoint_id")

            scope_key = (
                f"{eff_farm}::{cycle_id}::{canon_geom}"
                if explicit_farm
                else f"{cycle_id}::{canon_geom}"
            )
            legacy_unnormalized_scope_key = (
                f"{eff_farm}::{cycle_id}::{effective_geometry_version}"
                if explicit_farm
                else f"{cycle_id}::{effective_geometry_version}"
            )
            scoped_heads = dict(current_head.get("scoped_heads", {}) or {})
            if not scoped_heads and current_head_id:
                # Migrate legacy un-scoped head: traverse chain and seed latest head for each scope
                curr_mig = current_head_id
                visited_mig = set()
                while curr_mig and curr_mig not in visited_mig:
                    visited_mig.add(curr_mig)
                    c_path = self._hydraulic_checkpoint_path(p_clean, curr_mig, t_clean, ns_clean)
                    c_data = self._read(c_path)
                    if not c_data:
                        break
                    c_cyc = c_data.get("cycle_id", "default_cycle")
                    c_geom = c_data.get("geometry_version", "default_geom")
                    c_geom_canon = _canonical_geometry_key(c_data.get("geometry_hash"), c_geom)
                    c_farm = str(c_data.get("farm_id") or "")
                    c_key = (
                        f"{c_farm}::{c_cyc}::{c_geom_canon}"
                        if c_farm and c_farm != ns_clean
                        else f"{c_cyc}::{c_geom_canon}"
                    )
                    if c_key not in scoped_heads:
                        scoped_heads[c_key] = curr_mig
                    curr_mig = c_data.get("predecessor_head")

            scoped_head = scoped_heads.get(scope_key)
            if scoped_head is None and legacy_unnormalized_scope_key != scope_key:
                scoped_head = scoped_heads.pop(legacy_unnormalized_scope_key, None)
                if scoped_head is not None:
                    scoped_heads[scope_key] = scoped_head
            if scoped_head is None and not scoped_heads and not explicit_farm:
                if (
                    current_head.get("cycle_id", "default_cycle") == cycle_id
                    and _canonical_geometry_key(
                        current_head.get("geometry_hash"),
                        current_head.get("geometry_version", "default_geom"),
                    )
                    == canon_geom
                ):
                    scoped_head = current_head_id
            target_predecessor = scoped_head
            cp_seq_key = f"{eff_farm}::{checkpoint_id}" if explicit_farm else checkpoint_id

            # R08 + V11: Immutability, full record identity, and interrupted publication recovery
            if cp_path.exists():
                existing = self._read(cp_path)
                existing_payload = _public(existing.get("payload")) if existing else None
                new_payload = _public(checkpoint_payload)
                matches_payload = (existing_payload is not None) and (existing_payload == new_payload)
                matches_cycle = existing and (existing.get("cycle_id", "default_cycle") == cycle_id)
                existing_geom_canon = _canonical_geometry_key(
                    existing.get("geometry_hash") if existing else None,
                    existing.get("geometry_version", "default_geom") if existing else "default_geom",
                )
                matches_geom = existing and (existing_geom_canon == canon_geom)
                matches_farm = (not explicit_farm) or (str(existing.get("farm_id") or "") == eff_farm)
                if matches_payload and matches_cycle and matches_geom and matches_farm:
                    # Check if head publication is committed
                    if (
                        scoped_heads.get(scope_key) == checkpoint_id
                        or (not explicit_farm and not scoped_heads and current_head_id == checkpoint_id)
                    ):
                        self._advance_fencing_watermark_unlocked(
                            wm_path=wm_path,
                            wm_data=wm_data,
                            tenant_id=t_clean,
                            farm_id=eff_farm,
                            namespace=ns_clean,
                            plot_id=p_clean,
                            canon_geom=canon_geom,
                            raw_geom=effective_geometry_version,
                            scope_hash=scope_hash,
                            eff_generation=eff_generation,
                            exact_min=exact_min,
                        )
                        # Already published head: return existing record idempotently
                        rec_out = dict(existing)
                        scoped_seqs_cur = current_head.get("scoped_sequences", {}) or {}
                        cp_seqs = current_head.get("checkpoint_sequences", {}) or {}
                        pub_seq = (
                            scoped_seqs_cur.get(scope_key)
                            if scoped_seqs_cur.get(scope_key) is not None
                            else (
                                cp_seqs.get(cp_seq_key)
                                if cp_seqs.get(cp_seq_key) is not None
                                else (cp_seqs.get(checkpoint_id) if not explicit_farm else None)
                            )
                        )
                        if pub_seq is not None:
                            rec_out["sequence"] = pub_seq
                            rec_out["publication_generation"] = pub_seq
                        elif (
                            current_head_id == checkpoint_id
                            and (not explicit_farm or str(current_head.get("farm_id") or "") == eff_farm)
                            and current_head.get("sequence")
                        ):
                            pub_seq = int(current_head["sequence"])
                            rec_out["sequence"] = pub_seq
                            rec_out["publication_generation"] = pub_seq
                        return rec_out

                    # V11: Interrupted publication recovery: checkpoint exists, head was not updated
                    # Recover head ONLY if predecessor_head matches the expected predecessor head!
                    if existing.get("predecessor_head") == target_predecessor or (
                        not explicit_farm and not scoped_heads and existing.get("predecessor_head") == current_head_id
                    ):
                        head_seq = int(current_head.get("sequence", 0) or 0)
                        orphan_seq = int(existing.get("sequence", 0) or 0)
                        seq = max(head_seq + 1, orphan_seq)
                        scoped_heads[scope_key] = checkpoint_id
                        scoped_seqs = dict(current_head.get("scoped_sequences", {}) or {})
                        if legacy_unnormalized_scope_key != scope_key:
                            scoped_seqs.pop(legacy_unnormalized_scope_key, None)
                        cp_seqs = dict(current_head.get("checkpoint_sequences", {}) or {})
                        latest_cp = current_head.get("latest_checkpoint_id") or current_head_id
                        if (latest_cp or current_head_id) and current_head.get("sequence"):
                            prev_seq = int(current_head["sequence"])
                            prev_farm = str(current_head.get("farm_id") or "").strip()
                            prev_explicit_farm = bool(prev_farm and prev_farm != ns_clean)
                            prev_cp_key = f"{prev_farm}::{latest_cp}" if (prev_explicit_farm and latest_cp) else latest_cp
                            if prev_cp_key and prev_cp_key not in cp_seqs:
                                cp_seqs[prev_cp_key] = prev_seq
                            if not prev_explicit_farm and current_head_id and current_head_id not in cp_seqs:
                                cp_seqs[current_head_id] = prev_seq
                            for s_key, s_head in scoped_heads.items():
                                if s_head in (latest_cp, current_head_id) and s_key not in scoped_seqs:
                                    scoped_seqs[s_key] = prev_seq
                            prev_geom_canon = _canonical_geometry_key(
                                current_head.get("geometry_hash"),
                                current_head.get("geometry_version", "default_geom"),
                            )
                            cur_sc = (
                                f"{prev_farm}::{current_head.get('cycle_id', 'default_cycle')}::{prev_geom_canon}"
                                if prev_explicit_farm
                                else f"{current_head.get('cycle_id', 'default_cycle')}::{prev_geom_canon}"
                            )
                            if cur_sc not in scoped_seqs and (not scoped_heads or scoped_heads.get(cur_sc) in (latest_cp, current_head_id)):
                                scoped_seqs[cur_sc] = prev_seq
                        scoped_seqs[scope_key] = seq
                        cp_seqs[cp_seq_key] = seq
                        new_head = {
                            "tenant_id": t_clean,
                            "farm_id": eff_farm,
                            "namespace": ns_clean,
                            "plot_id": p_clean,
                            "sequence": seq,
                            "latest_checkpoint_id": checkpoint_id,
                            "head_hash": checkpoint_id,
                            "cycle_id": cycle_id,
                            "geometry_version": effective_geometry_version,
                            "geometry_hash": effective_geometry_version,
                            "scope_hash": scope_hash,
                            "scoped_heads": scoped_heads,
                            "scoped_sequences": scoped_seqs,
                            "checkpoint_sequences": cp_seqs,
                            "updated_at": _now(),
                        }
                        self._atomic(head_path, new_head)
                        self._advance_fencing_watermark_unlocked(
                            wm_path=wm_path,
                            wm_data=wm_data,
                            tenant_id=t_clean,
                            farm_id=eff_farm,
                            namespace=ns_clean,
                            plot_id=p_clean,
                            canon_geom=canon_geom,
                            raw_geom=effective_geometry_version,
                            scope_hash=scope_hash,
                            eff_generation=eff_generation,
                            exact_min=exact_min,
                        )
                        rec_out = dict(existing)
                        rec_out["sequence"] = seq
                        rec_out["publication_generation"] = seq
                        return rec_out
                    else:
                        raise ConcurrencyConflictError(
                            f"Checkpoint {checkpoint_id} exists but is an uncommitted orphan whose predecessor does not match current head {current_head_id}"
                        )
                raise ConcurrencyConflictError(
                    f"Checkpoint {checkpoint_id} already exists with differing payload/metadata; checkpoints are immutable"
                )

            # R08: Self-parent loop prevention
            if checkpoint_id == target_predecessor or (
                not explicit_farm and not scoped_heads and checkpoint_id == current_head_id
            ):
                raise ValueError(f"Self-parent loop rejected: checkpoint {checkpoint_id} cannot have itself as predecessor head")
            if expected_predecessor_head is not CAS_UNSET and checkpoint_id == expected_predecessor_head:
                raise ValueError(f"Self-parent loop rejected: checkpoint {checkpoint_id} cannot have itself as predecessor head")

            if expected_predecessor_head is not CAS_UNSET and target_predecessor != expected_predecessor_head:
                raise ConcurrencyConflictError(
                    f"Predecessor head conflict for plot {p_clean}: expected {expected_predecessor_head}, found {target_predecessor}"
                )

            seq = int(current_head.get("sequence", 0) or 0) + 1
            record = {
                "checkpoint_id": checkpoint_id,
                "tenant_id": t_clean,
                "farm_id": eff_farm,
                "namespace": ns_clean,
                "plot_id": p_clean,
                "cycle_id": cycle_id,
                "geometry_version": effective_geometry_version,
                "geometry_hash": effective_geometry_version,
                "scope_hash": scope_hash,
                "sequence": seq,
                "predecessor_head": target_predecessor,
                "committed_at": _now(),
                "payload": _public(checkpoint_payload),
            }

            self._atomic(cp_path, record)

            if self.durable_anchor_root:
                anchor_cp_dir = self.durable_anchor_root / t_clean / ns_clean / self._plot_key(p_clean) / "checkpoints"
                farm_part = self._farm_checkpoint_partition(eff_farm if explicit_farm else None, ns_clean)
                if farm_part:
                    anchor_cp_dir = anchor_cp_dir / "farms" / farm_part
                anchor_cp_dir.mkdir(parents=True, exist_ok=True)
                self._atomic(anchor_cp_dir / f"{clean_id}.json", record)

            scoped_heads[scope_key] = checkpoint_id
            scoped_seqs = dict(current_head.get("scoped_sequences", {}) or {})
            if legacy_unnormalized_scope_key != scope_key:
                scoped_seqs.pop(legacy_unnormalized_scope_key, None)
            cp_seqs = dict(current_head.get("checkpoint_sequences", {}) or {})
            latest_cp = current_head.get("latest_checkpoint_id") or current_head_id
            if (latest_cp or current_head_id) and current_head.get("sequence"):
                prev_seq = int(current_head["sequence"])
                prev_farm = str(current_head.get("farm_id") or "").strip()
                prev_explicit_farm = bool(prev_farm and prev_farm != ns_clean)
                prev_cp_key = f"{prev_farm}::{latest_cp}" if (prev_explicit_farm and latest_cp) else latest_cp
                if prev_cp_key and prev_cp_key not in cp_seqs:
                    cp_seqs[prev_cp_key] = prev_seq
                if not prev_explicit_farm and current_head_id and current_head_id not in cp_seqs:
                    cp_seqs[current_head_id] = prev_seq
                for s_key, s_head in scoped_heads.items():
                    if s_head in (latest_cp, current_head_id) and s_key not in scoped_seqs:
                        scoped_seqs[s_key] = prev_seq
                prev_geom_canon = _canonical_geometry_key(
                    current_head.get("geometry_hash"),
                    current_head.get("geometry_version", "default_geom"),
                )
                cur_sc = (
                    f"{prev_farm}::{current_head.get('cycle_id', 'default_cycle')}::{prev_geom_canon}"
                    if prev_explicit_farm
                    else f"{current_head.get('cycle_id', 'default_cycle')}::{prev_geom_canon}"
                )
                if cur_sc not in scoped_seqs and (not scoped_heads or scoped_heads.get(cur_sc) in (latest_cp, current_head_id)):
                    scoped_seqs[cur_sc] = prev_seq
            scoped_seqs[scope_key] = seq
            cp_seqs[cp_seq_key] = seq
            new_head = {
                "tenant_id": t_clean,
                "farm_id": eff_farm,
                "namespace": ns_clean,
                "plot_id": p_clean,
                "sequence": seq,
                "latest_checkpoint_id": checkpoint_id,
                "head_hash": checkpoint_id,
                "cycle_id": cycle_id,
                "geometry_version": effective_geometry_version,
                "geometry_hash": effective_geometry_version,
                "scope_hash": scope_hash,
                "scoped_heads": scoped_heads,
                "scoped_sequences": scoped_seqs,
                "checkpoint_sequences": cp_seqs,
                "updated_at": _now(),
            }
            self._atomic(head_path, new_head)
            self._advance_fencing_watermark_unlocked(
                wm_path=wm_path,
                wm_data=wm_data,
                tenant_id=t_clean,
                farm_id=eff_farm,
                namespace=ns_clean,
                plot_id=p_clean,
                canon_geom=canon_geom,
                raw_geom=effective_geometry_version,
                scope_hash=scope_hash,
                eff_generation=eff_generation,
                exact_min=exact_min,
            )
            record["publication_generation"] = seq
            return record

    def load_event(self, plot_id: str, event_id: str, tenant_id: str = "default_tenant", namespace: str = "default") -> Dict[str, Any]:
        """Load specific event by ID for a tenant plot."""
        return self._read(self._event_path(plot_id, event_id, tenant_id, namespace))

    def save_durable_checkpoint(
        self,
        plot_id: str,
        checkpoint_id: str,
        watermark_sequence: Optional[int] = None,
        latest_event_id: Optional[str] = None,
        journal_digest: Optional[str] = None,
        tenant_id: str = "default_tenant",
        namespace: str = "default",
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Save an explicit durable checkpoint anchored both locally and out-of-band."""
        clean_id = str(checkpoint_id).strip()
        if ".." in clean_id or "/" in clean_id or "\\" in clean_id:
            raise SecurityViolation(f"Path traversal in checkpoint_id: {clean_id}")

        head = self.load_head(plot_id, tenant_id, namespace)
        seq = watermark_sequence if watermark_sequence is not None else int(head.get("sequence", 0) or 0)
        events = self.load_all_events(plot_id, tenant_id, namespace, fail_on_corrupt=False)
        last_ev = latest_event_id or (events[seq - 1].get("event_id") if seq > 0 and len(events) >= seq else head.get("latest_event_id"))
        last_comm = events[seq - 1].get("committed_at") if seq > 0 and len(events) >= seq else None

        if journal_digest is None:
            journal_digest = compute_canonical_journal_digest(events[:seq])

        trust_root_id = hashlib.sha256(f"{tenant_id}::{namespace}::{plot_id}::{seq}".encode()).hexdigest()[:16]

        record = {
            "checkpoint_id": clean_id,
            "tenant_id": tenant_id,
            "namespace": namespace,
            "plot_id": plot_id,
            "sequence": seq,
            "watermark_sequence": seq,
            "checkpoint_generation": seq,
            "latest_event_id": last_ev,
            "latest_committed_at": last_comm,
            "journal_digest": journal_digest,
            "trust_root_id": trust_root_id,
            "committed_at": _now(),
            "payload": _public(payload or {}),
        }

        # Check existing checkpoint immutability & conflicting writers
        local_cp_dir = self._plot_dir(plot_id, tenant_id, namespace) / "checkpoints"
        local_cp_dir.mkdir(parents=True, exist_ok=True)
        local_cp_path = local_cp_dir / f"{clean_id}.json"

        anchor_cp_path = None
        if self.durable_anchor_root:
            anchor_cp_dir = self.durable_anchor_root / str(tenant_id).strip() / str(namespace).strip() / self._plot_key(plot_id) / "checkpoints"
            anchor_cp_dir.mkdir(parents=True, exist_ok=True)
            anchor_cp_path = anchor_cp_dir / f"{clean_id}.json"

        for check_path in [local_cp_path, anchor_cp_path]:
            if check_path and check_path.exists():
                try:
                    existing = self._read(check_path)
                    if isinstance(existing, dict):
                        ex_digest = existing.get("journal_digest")
                        ex_seq = int(existing.get("sequence") or existing.get("watermark_sequence") or 0)
                        ex_ev = existing.get("latest_event_id")
                        if (ex_digest and ex_digest != journal_digest) or ex_seq != seq or (ex_ev and ex_ev != last_ev):
                            raise CorruptedWorldlineError(
                                f"Conflicting checkpoint write detected for generation {clean_id}: "
                                f"checkpoint is immutable and cannot be rewritten with conflicting state"
                            )
                except Exception as exc:
                    if isinstance(exc, CorruptedWorldlineError):
                        raise
                    raise CorruptedWorldlineError(f"Failed to verify existing checkpoint at {check_path}: {exc}") from exc

        # Verify no conflicting write exists for the same sequence with different ID and different digest
        for cp_f in local_cp_dir.glob("*.json"):
            if cp_f.name != f"{clean_id}.json":
                try:
                    other_cp = self._read(cp_f)
                    other_seq = int(other_cp.get("sequence") or other_cp.get("watermark_sequence") or 0)
                    if other_seq == seq and other_cp.get("journal_digest") and other_cp.get("journal_digest") != journal_digest:
                        raise CorruptedWorldlineError(
                            f"Conflicting concurrent checkpoint write for sequence {seq}: "
                            f"existing checkpoint {cp_f.name} has conflicting digest"
                        )
                except Exception as exc:
                    if isinstance(exc, CorruptedWorldlineError):
                        raise

        # Write local
        self._atomic(local_cp_path, record)

        # Write out-of-band durable anchor
        if anchor_cp_path:
            self._atomic(anchor_cp_path, record)

        return record

    def load_all_events(
        self,
        plot_id: str,
        tenant_id: str = "default_tenant",
        namespace: str = "default",
        fail_on_corrupt: bool = False,
        require_durable_anchor: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        """Load all persisted events for a tenant plot, ordered by sequence."""
        effective_require_anchor = (
            self.require_durable_anchor
            if require_durable_anchor is None
            else bool(require_durable_anchor)
        )
        if effective_require_anchor:
            if not self.durable_anchor_root:
                raise CorruptedWorldlineError(
                    f"Authoritative historical replay requires configured durable_anchor_root for plot {plot_id}"
                )
            if not self.durable_anchor_root.exists() or not self.durable_anchor_root.is_dir():
                raise CorruptedWorldlineError(
                    f"Authoritative historical replay requires accessible and mounted durable anchor root: {self.durable_anchor_root}"
                )

        events_dir = self._plot_dir(plot_id, tenant_id, namespace) / "events"
        if not events_dir.exists() or not events_dir.is_dir():
            if fail_on_corrupt:
                head = self.load_head(plot_id, tenant_id, namespace)
                head_seq = int(head.get("sequence") or 0) if head else 0
                if head_seq > 0:
                    raise CorruptedWorldlineError(
                        f"Worldline journal tail truncation detected for plot {plot_id}: head watermark sequence {head_seq} but events directory missing or empty"
                    )
            return []
        events = []
        for file in events_dir.glob("*.json"):
            try:
                rec = self._read(file)
                if not rec or not isinstance(rec, dict) or "event_id" not in rec:
                    if fail_on_corrupt:
                        raise CorruptedWorldlineError(f"Worldline file {file} is not a valid event record")
                    continue
                events.append(rec)
            except Exception as exc:
                if fail_on_corrupt:
                    if isinstance(exc, CorruptedWorldlineError):
                        raise
                    raise CorruptedWorldlineError(f"Worldline event file corruption at {file}: {exc}") from exc
                logger.warning("Could not read worldline event file %s: %s", file, exc)
        events.sort(
            key=lambda e: (
                int(e.get("sequence") or 0),
                str(e.get("committed_at") or ""),
                str(e.get("effective_at") or ""),
            )
        )
        if fail_on_corrupt:
            if events:
                # 1. Check for sequence continuity and valid committed_at timestamps (IR03-V02, IR03-V03)
                for idx, event in enumerate(events):
                    seq = event.get("sequence")
                    if seq is None:
                        raise CorruptedWorldlineError(f"Event {event.get('event_id')} missing sequence number")
                    expected_seq = idx + 1
                    if int(seq) != expected_seq:
                        raise CorruptedWorldlineError(
                            f"Worldline sequence gap detected for plot {plot_id}: expected sequence {expected_seq}, found {seq}"
                        )
                    comm_str = event.get("committed_at")
                    if not comm_str:
                        raise CorruptedWorldlineError(f"Event {event.get('event_id')} missing committed_at timestamp")
                    try:
                        _parse_utc_iso(comm_str)
                    except Exception as exc:
                        raise CorruptedWorldlineError(
                            f"Event {event.get('event_id')} has invalid committed_at timestamp '{comm_str}': {exc}"
                        ) from exc

            # 2. Check head watermark against event count (detects tail truncation)
            head = self.load_head(plot_id, tenant_id, namespace)
            head_seq = int(head.get("sequence") or 0) if head else 0
            if head_seq > 0:
                if len(events) != head_seq:
                    raise CorruptedWorldlineError(
                        f"Worldline journal tail truncation detected for plot {plot_id}: head watermark sequence {head_seq} but found {len(events)} events"
                    )
                if events and int(events[-1].get("sequence") or 0) != head_seq:
                    raise CorruptedWorldlineError(
                        f"Worldline journal sequence mismatch for plot {plot_id}: head watermark sequence {head_seq} but last event sequence is {events[-1].get('sequence')}"
                    )
            elif events:
                raise CorruptedWorldlineError(
                    f"Worldline journal missing head watermark for plot {plot_id} while {len(events)} events exist"
                )

            # 3. Check against durable checkpoints to detect joint head+journal rollback, event substitution,
            # and committed_at / bitemporal authority tampering.
            candidate_checkpoint_dirs = [self._plot_dir(plot_id, tenant_id, namespace) / "checkpoints"]
            anchor_cp_dir = None
            if self.durable_anchor_root:
                anchor_cp_dir = self.durable_anchor_root / str(tenant_id).strip() / str(namespace).strip() / self._plot_key(plot_id) / "checkpoints"
                candidate_checkpoint_dirs.append(anchor_cp_dir)

            # Detect outdated, regressed, or missing durable anchor
            local_max_cp_seq = 0
            local_cp_dir = candidate_checkpoint_dirs[0]
            if local_cp_dir.exists() and local_cp_dir.is_dir():
                for cp_file in local_cp_dir.glob("*.json"):
                    try:
                        cdata = self._read(cp_file)
                        cseq = int(cdata.get("sequence") or cdata.get("watermark_sequence") or 0)
                        if cseq > local_max_cp_seq:
                            local_max_cp_seq = cseq
                    except Exception:
                        pass

            if anchor_cp_dir is not None:
                if not anchor_cp_dir.exists() or not anchor_cp_dir.is_dir():
                    if effective_require_anchor:
                        raise CorruptedWorldlineError(
                            f"Durable anchor checkpoints directory missing or unmounted for plot {plot_id}: {anchor_cp_dir}"
                        )
                else:
                    anchor_max_cp_seq = 0
                    for cp_file in anchor_cp_dir.glob("*.json"):
                        try:
                            cdata = self._read(cp_file)
                            cseq = int(cdata.get("sequence") or cdata.get("watermark_sequence") or 0)
                            if cseq > anchor_max_cp_seq:
                                anchor_max_cp_seq = cseq
                        except Exception:
                            pass
                    if effective_require_anchor and local_max_cp_seq > 0 and anchor_max_cp_seq < local_max_cp_seq:
                        raise CorruptedWorldlineError(
                            f"Outdated or rolled-back durable anchor mounted for plot {plot_id}: "
                            f"local checkpoint watermark {local_max_cp_seq} exceeds mounted durable anchor watermark {anchor_max_cp_seq}"
                        )

            for checkpoints_dir in candidate_checkpoint_dirs:
                if checkpoints_dir.exists() and checkpoints_dir.is_dir():
                    for cp_file in sorted(checkpoints_dir.glob("*.json")):
                        try:
                            cp_data = self._read(cp_file)
                        except Exception as exc:
                            if fail_on_corrupt:
                                raise CorruptedWorldlineError(
                                    f"Corrupt or unreadable durable checkpoint detected at {cp_file}: {exc}"
                                ) from exc
                            logger.warning("Could not read checkpoint %s: %s", cp_file, exc)
                            continue

                        if not isinstance(cp_data, dict):
                            if fail_on_corrupt:
                                raise CorruptedWorldlineError(f"Malformed checkpoint format in {cp_file}")
                            continue

                        cp_seq = int(cp_data.get("sequence") or cp_data.get("watermark_sequence") or cp_data.get("head_sequence") or 0)
                        if cp_seq > head_seq:
                            raise CorruptedWorldlineError(
                                f"Worldline journal rollback detected for plot {plot_id}: checkpoint watermark sequence {cp_seq} exceeds current head sequence {head_seq}"
                            )

                        # Detect same-length event substitution and bitemporal authority tampering
                        if cp_seq > 0 and cp_seq <= len(events):
                            ev_at_seq = events[cp_seq - 1]
                            expected_ev_id = cp_data.get("latest_event_id") or cp_data.get("event_id")
                            if expected_ev_id and ev_at_seq.get("event_id") != expected_ev_id:
                                raise CorruptedWorldlineError(
                                    f"Worldline same-length event substitution detected for plot {plot_id} at sequence {cp_seq}: expected event {expected_ev_id}, found {ev_at_seq.get('event_id')}"
                                )
                            expected_comm = cp_data.get("latest_committed_at")
                            if expected_comm and ev_at_seq.get("committed_at") != expected_comm:
                                raise CorruptedWorldlineError(
                                    f"Worldline committed_at tampering detected for plot {plot_id} at sequence {cp_seq}: expected committed_at {expected_comm}, found {ev_at_seq.get('committed_at')}"
                                )
                            expected_digest = cp_data.get("journal_digest")
                            if expected_digest:
                                slice_digest = compute_canonical_journal_digest(events[:cp_seq])
                                legacy_digest = hashlib.sha256("::".join(e.get("event_id", "") for e in events[:cp_seq] if e.get("event_id")).encode("utf-8")).hexdigest()
                                if slice_digest != expected_digest and legacy_digest != expected_digest:
                                    raise CorruptedWorldlineError(
                                        f"Worldline journal bitemporal authority tampering detected for plot {plot_id} at sequence {cp_seq}: digest mismatch {slice_digest} != {expected_digest}"
                                    )
        return events

    def select_eligible_events(
        self,
        plot_id: str,
        event_type: str,
        valid_time_T: Any,
        knowledge_cutoff_K: Any,
        tenant_id: str = "default_tenant",
        namespace: str = "default",
        fail_on_corrupt: bool = True,
        require_durable_anchor: Optional[bool] = None,
        *,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        geometry_version: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Walk immutable event journal and select events strictly satisfying:
          1. event.tenant_id == tenant_id
          2. event.plot_id == plot_id
          3. event.event_type == event_type
          4. event.committed_at <= knowledge_cutoff_K
          5. (event.observation_or_valid_time or event.effective_at) <= valid_time_T
          6. All ancestor parent events committed_at <= knowledge_cutoff_K (provenance integrity)
        Ordered deterministically by (valid_time ASC, sequence ASC, committed_at ASC).
        """
        canon_geom_filter = (
            _canonical_geometry_key(geometry_hash, geometry_version)
            if (geometry_hash is not None or geometry_version is not None)
            else ""
        )
        farm_filter = str(farm_id or "").strip()
        ns_clean = str(namespace or "").strip() or "default"

        all_events = self.load_all_events(
            plot_id=plot_id,
            tenant_id=tenant_id,
            namespace=namespace,
            fail_on_corrupt=fail_on_corrupt,
            require_durable_anchor=require_durable_anchor,
        )

        t_dt = _parse_utc_iso(valid_time_T)
        k_dt = _parse_utc_iso(knowledge_cutoff_K)

        # Index already-loaded journal events in memory so O(N^2) ancestor DAG checks avoid
        # repeating N^2 Path.resolve() and JSON disk reads on large historical worldlines.
        events_by_id: Dict[str, Dict[str, Any]] = {}
        for ev in all_events:
            eid = str(ev.get("event_id") or "").strip()
            if eid:
                events_by_id[eid] = ev
        ancestor_meta_cache: Dict[str, tuple[bool, Optional[tuple[str, ...]]]] = {}

        eligible: List[tuple[datetime, int, datetime, Dict[str, Any]]] = []
        for rec in all_events:
            if rec.get("event_type") != event_type:
                continue
            if rec.get("plot_id") != plot_id or rec.get("tenant_id") != tenant_id:
                continue
            if farm_filter:
                rec_farm = _resolve_effective_farm_id(rec.get("farm_id"), str(rec.get("namespace") or ""))
                if rec_farm != farm_filter:
                    continue
            elif farm_id is not None or ns_clean.lower() == "default":
                # Unscoped query on shared 'default' namespace (farm_id=None) or explicit blank farm_id:
                # admit ONLY events with no farm_id (never leak farm-scoped events).
                rec_farm = _resolve_effective_farm_id(rec.get("farm_id"), str(rec.get("namespace") or ""))
                if rec_farm:
                    continue
            if canon_geom_filter:
                rec_geom = _canonical_geometry_key(rec.get("geometry_hash"), rec.get("geometry_version"))
                if rec_geom != canon_geom_filter:
                    continue

            committed_str = rec.get("committed_at")
            valid_str = rec.get("observation_or_valid_time") or rec.get("effective_at")
            if not committed_str or not valid_str:
                if fail_on_corrupt:
                    raise CorruptedWorldlineError(
                        f"Event {rec.get('event_id')} missing committed_at or valid_time"
                    )
                continue

            try:
                committed_dt = _parse_utc_iso(committed_str)
                valid_dt = _parse_utc_iso(valid_str)
            except Exception as exc:
                if fail_on_corrupt:
                    raise CorruptedWorldlineError(
                        f"Event {rec.get('event_id')} has unparseable timestamp: {exc}"
                    ) from exc
                continue

            # Dual-clock filter: committed_at <= K and valid_time <= T
            if committed_dt > k_dt or valid_dt > t_dt:
                continue

            # Evidence Classification Guard (IR03-V08):
            # Forecasts, scenario projections, and synthetic data must never masquerade as historical observations
            payload = rec.get("payload") or {}
            if isinstance(payload, dict):
                if payload.get("is_forecast") or payload.get("scenario") or payload.get("synthetic"):
                    logger.warning("Event %s contains forecast/scenario/synthetic data; rejected from historical observation set", rec.get("event_id"))
                    continue
            if rec.get("event_kind") in {"forecast", "scenario", "synthetic"}:
                logger.warning("Event %s is classified as %s; rejected from historical observation set", rec.get("event_id"), rec.get("event_kind"))
                continue

            # Recursive Dependency Provenance Check (IR03-V04):
            # Traverse complete DAG of parent/ancestor references; ensure NO ancestor committed at t > K
            dependency_violation = False
            visited_ancestors: set[str] = set()
            ancestor_queue: list[str] = [str(pid).strip() for pid in (rec.get("parent_event_ids") or []) if str(pid).strip()]
            while ancestor_queue:
                ancestor_id = ancestor_queue.pop(0)
                if ancestor_id in visited_ancestors:
                    continue
                visited_ancestors.add(ancestor_id)

                if ancestor_id == rec.get("event_id"):
                    if fail_on_corrupt:
                        raise CorruptedWorldlineError(f"Causal cycle detected: event {rec.get('event_id')} references itself as parent")
                    dependency_violation = True
                    break

                if ".." in ancestor_id or "/" in ancestor_id or "\\" in ancestor_id:
                    raise SecurityViolation(
                        f"Invalid event_id {ancestor_id}: path traversal characters not permitted"
                    )

                cached_anc = ancestor_meta_cache.get(ancestor_id)
                if cached_anc is not None:
                    anc_ok, parent_ids_tuple = cached_anc
                    if not anc_ok:
                        dependency_violation = True
                        break
                    for clean_gpid in parent_ids_tuple or ():
                        if clean_gpid not in visited_ancestors:
                            ancestor_queue.append(clean_gpid)
                    continue

                p_rec = events_by_id.get(ancestor_id)
                if p_rec is None:
                    p_path = self._event_path(plot_id, ancestor_id, tenant_id, namespace)
                    if not p_path.exists():
                        logger.warning(
                            "Derived event %s references missing ancestor %s; fail closed",
                            rec.get("event_id"), ancestor_id
                        )
                        if fail_on_corrupt:
                            raise CorruptedWorldlineError(
                                f"Derived event {rec.get('event_id')} references missing ancestor event {ancestor_id}"
                            )
                        dependency_violation = True
                        break
                    p_rec_raw: Optional[Dict[str, Any]] = None
                else:
                    p_rec_raw = p_rec

                try:
                    if p_rec_raw is None:
                        p_rec = self._read(p_path)
                    else:
                        p_rec = p_rec_raw
                    if not p_rec:
                        if fail_on_corrupt:
                            raise CorruptedWorldlineError(
                                f"Derived event {rec.get('event_id')} references empty/unreadable ancestor {ancestor_id}"
                            )
                        dependency_violation = True
                        break

                    p_comm_str = p_rec.get("committed_at")
                    p_val_str = p_rec.get("observation_or_valid_time") or p_rec.get("effective_at")
                    if p_comm_str:
                        p_comm_dt = _parse_utc_iso(p_comm_str)
                        if p_comm_dt > k_dt:
                            logger.warning(
                                "Derived event %s references ancestor %s committed after cutoff (%s > %s)",
                                rec.get("event_id"), ancestor_id, p_comm_str, k_dt.isoformat()
                            )
                            ancestor_meta_cache[ancestor_id] = (False, None)
                            dependency_violation = True
                            break

                    if p_val_str:
                        p_val_dt = _parse_utc_iso(p_val_str)
                        if p_val_dt > t_dt:
                            logger.warning(
                                "Derived event %s references ancestor %s observed after valid time T (%s > %s)",
                                rec.get("event_id"), ancestor_id, p_val_str, t_dt.isoformat()
                            )
                            ancestor_meta_cache[ancestor_id] = (False, None)
                            dependency_violation = True
                            break

                    # Check nested provider/BMA calibration/cutoff inside ancestor payload
                    anc_payload = p_rec.get("payload") or {}
                    if isinstance(anc_payload, dict):
                        bma_meta = anc_payload.get("bma_weights") or anc_payload.get("calibration") or {}
                        if isinstance(bma_meta, dict):
                            cal_at = bma_meta.get("calibrated_at") or bma_meta.get("derived_at") or bma_meta.get("cutoff_at")
                            if cal_at:
                                cal_dt = _parse_utc_iso(cal_at)
                                if cal_dt > k_dt:
                                    logger.warning(
                                        "Derived event %s ancestor %s has nested BMA/calibration derived after cutoff (%s > %s)",
                                        rec.get("event_id"), ancestor_id, cal_at, k_dt.isoformat()
                                    )
                                    ancestor_meta_cache[ancestor_id] = (False, None)
                                    dependency_violation = True
                                    break

                    # Queue transitive ancestors and memoize clean node metadata
                    parent_ids_tuple = tuple(
                        str(gp_id).strip()
                        for gp_id in (p_rec.get("parent_event_ids") or [])
                        if str(gp_id).strip()
                    )
                    ancestor_meta_cache[ancestor_id] = (True, parent_ids_tuple)
                    for clean_gpid in parent_ids_tuple:
                        if clean_gpid not in visited_ancestors:
                            ancestor_queue.append(clean_gpid)
                except Exception as p_exc:
                    if fail_on_corrupt:
                        if isinstance(p_exc, CorruptedWorldlineError):
                            raise
                        raise CorruptedWorldlineError(
                            f"Failed to verify ancestor {ancestor_id} for event {rec.get('event_id')}: {p_exc}"
                        ) from p_exc
                    dependency_violation = True
                    break
            if dependency_violation:
                continue

            seq = int(rec.get("sequence") or 0)
            eligible.append((valid_dt, seq, committed_dt, rec))

        # Deterministic sort: valid_time ASC, sequence ASC, committed_at ASC
        eligible.sort(key=lambda item: (item[0], item[1], item[2]))
        return [item[3] for item in eligible]

    def latest_eligible_payload(
        self,
        plot_id: str,
        event_type: str,
        valid_time_T: Any,
        knowledge_cutoff_K: Any,
        tenant_id: str = "default_tenant",
        namespace: str = "default",
        fail_on_corrupt: bool = True,
        *,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        geometry_version: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Select latest payload satisfying (T, K) without inspecting mutable head."""
        events = self.select_eligible_events(
            plot_id=plot_id,
            event_type=event_type,
            valid_time_T=valid_time_T,
            knowledge_cutoff_K=knowledge_cutoff_K,
            tenant_id=tenant_id,
            namespace=namespace,
            fail_on_corrupt=fail_on_corrupt,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            geometry_version=geometry_version,
        )
        if not events:
            return None
        latest_event = events[-1]
        payload = dict(latest_event.get("payload") or {})
        payload["_worldline_event_id"] = latest_event.get("event_id")
        payload["_worldline_committed_at"] = latest_event.get("committed_at")
        payload["_worldline_valid_time"] = (
            latest_event.get("observation_or_valid_time")
            or latest_event.get("effective_at")
        )
        payload["_worldline_sequence"] = latest_event.get("sequence")
        payload["_worldline_payload_hash"] = latest_event.get("payload_hash")
        return payload

    def validate_proposal(
        self, proposal: "WorldlineEventProposal", plot_id: str, tenant_id: str = "default_tenant", namespace: str = "default"
    ) -> List[str]:
        """Validate a proposal before committing."""
        violations = []
        if not plot_id or not str(plot_id).strip():
            violations.append("plot_id is required")
        if not tenant_id or not str(tenant_id).strip():
            violations.append("tenant_id is required")
        if not namespace or not str(namespace).strip():
            violations.append("namespace is required")
        if not proposal.event_type:
            violations.append("event_type is required")
        if not proposal.geometry_version:
            violations.append("geometry_version is required")
        if not proposal.model_version:
            violations.append("model_version is required")
        if not proposal.evidence_set_hash:
            violations.append("evidence_set_hash is required")
        if not proposal.authority_contract_version:
            violations.append("authority_contract_version is required")
        if not proposal.authority_ref or not str(proposal.authority_ref).strip():
            violations.append("authority_ref is required")
        if not proposal.observation_or_valid_time or not str(proposal.observation_or_valid_time).strip():
            violations.append("observation_or_valid_time is required")

        # External lineage must be a typed, evidence-bearing ExternalParentRef.
        for parent in proposal.parent_event_ids:
            try:
                parent_id, external = _canonical_parent(parent)
            except (ValueError, TypeError) as exc:
                violations.append(f"invalid_parent_ref:{exc}")
                continue
            if external is not None:
                continue
            event_path = self._event_path(plot_id, str(parent_id), tenant_id, namespace)
            if not event_path.exists():
                violations.append(f"parent_event_not_found:{parent_id}")

        return violations

    def _fencing_watermark_path(
        self, plot_id: str, tenant_id: str = "default_tenant", namespace: str = "default"
    ) -> Path:
        return self._plot_dir(plot_id, tenant_id, namespace) / "fencing_watermark.json"

    @staticmethod
    def _get_scoped_min_generation(
        wm_data: Dict[str, Any],
        *,
        scope_hash: str,
        eff_farm: str,
        canon_geom: str,
    ) -> Tuple[int, int]:
        """Return (effective_min_generation, exact_bucket_min_generation) for the given scope.

        Scoped geometry watermarks are isolated per scope_hash so geomA gen=10 never blocks
        geomB gen=1, and distinct farms never collide on namespace='default'. Legacy unscoped
        plot-level watermarks still apply to unscoped callers without a distinct farm_id.
        """
        by_scope = wm_data.get("by_scope") if isinstance(wm_data.get("by_scope"), dict) else {}
        unscoped_by_farm = (
            wm_data.get("unscoped_by_farm")
            if isinstance(wm_data.get("unscoped_by_farm"), dict)
            else {}
        )
        legacy_unscoped_min = int(wm_data.get("min_generation", 0) or 0)
        if canon_geom:
            scoped_entry = by_scope.get(scope_hash)
            scoped_min = (
                int(scoped_entry.get("min_generation", 0) or 0)
                if isinstance(scoped_entry, dict)
                else 0
            )
            equiv_min = 0
            for entry in by_scope.values():
                if not isinstance(entry, dict):
                    continue
                if (
                    str(entry.get("farm_id") or "") == eff_farm
                    and str(entry.get("canonical_geometry_key") or "") == canon_geom
                ):
                    equiv_min = max(equiv_min, int(entry.get("min_generation", 0) or 0))
            farm_entry = unscoped_by_farm.get(eff_farm) if eff_farm else None
            farm_min = (
                int(farm_entry.get("min_generation", 0) or 0)
                if isinstance(farm_entry, dict)
                else 0
            )
            applicable_legacy_min = legacy_unscoped_min if not eff_farm else 0
            return max(scoped_min, equiv_min, farm_min, applicable_legacy_min), scoped_min
        if eff_farm:
            farm_entry = unscoped_by_farm.get(eff_farm)
            farm_min = (
                int(farm_entry.get("min_generation", 0) or 0)
                if isinstance(farm_entry, dict)
                else 0
            )
            return farm_min, farm_min
        return legacy_unscoped_min, legacy_unscoped_min

    def _enforce_fencing_unlocked(
        self,
        *,
        wm_path: Path,
        scope_hash: str,
        eff_farm: str,
        canon_geom: str,
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
        require_generation: bool = False,
    ) -> Tuple[Optional[int], Dict[str, Any], int, int]:
        """Validate fencing_guard + fencing_generation against scoped durable watermark inside _head_lock."""
        eff_generation = resolve_and_validate_fencing_generation(
            fencing_guard=fencing_guard,
            fencing_generation=fencing_generation,
            require_generation=require_generation,
            expected_scope_hash=scope_hash,
        )
        wm_data = self._read(wm_path)
        effective_min, exact_min = self._get_scoped_min_generation(
            wm_data,
            scope_hash=scope_hash,
            eff_farm=eff_farm,
            canon_geom=canon_geom,
        )
        if eff_generation is None and effective_min > 0:
            raise LeaseLostError(
                f"unfenced_write_blocked_at_worldline_write_boundary:"
                f"scope={scope_hash[:12]}:min_generation={effective_min}"
            )
        if eff_generation is not None and eff_generation < effective_min:
            raise LeaseLostError(
                f"stale_fencing_generation_blocked_at_worldline_write_boundary:"
                f"scope={scope_hash[:12]}:generation={eff_generation}<min_generation={effective_min}"
            )
        return eff_generation, wm_data, effective_min, exact_min

    def _advance_fencing_watermark_unlocked(
        self,
        *,
        wm_path: Path,
        wm_data: Dict[str, Any],
        tenant_id: str,
        farm_id: str,
        namespace: str,
        plot_id: str,
        canon_geom: str,
        raw_geom: str,
        scope_hash: str,
        eff_generation: Optional[int],
        exact_min: int,
        force_write: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Atomically advance the scoped partition of fencing_watermark.json inside _head_lock."""
        if eff_generation is None:
            return None
        if not force_write and eff_generation <= exact_min:
            return None
        now_ts = _now()
        new_min = max(exact_min, eff_generation)
        updated = dict(wm_data) if isinstance(wm_data, dict) else {}
        by_scope = dict(updated.get("by_scope") or {}) if isinstance(updated.get("by_scope"), dict) else {}
        unscoped_by_farm = (
            dict(updated.get("unscoped_by_farm") or {})
            if isinstance(updated.get("unscoped_by_farm"), dict)
            else {}
        )
        legacy_min = int(updated.get("min_generation", 0) or 0)

        if canon_geom:
            by_scope[scope_hash] = {
                "tenant_id": tenant_id,
                "farm_id": farm_id,
                "namespace": namespace,
                "plot_id": plot_id,
                "geometry_hash": raw_geom or canon_geom,
                "geometry_version": raw_geom or canon_geom,
                "canonical_geometry_key": canon_geom,
                "scope_hash": scope_hash,
                "min_generation": new_min,
                "previous_min_generation": exact_min,
                "updated_at": now_ts,
            }
        elif farm_id:
            unscoped_by_farm[farm_id] = {
                "tenant_id": tenant_id,
                "farm_id": farm_id,
                "namespace": namespace,
                "plot_id": plot_id,
                "min_generation": new_min,
                "previous_min_generation": exact_min,
                "updated_at": now_ts,
            }
        else:
            legacy_min = new_min

        persisted = {
            "schema_version": "worldline_fencing_watermark_v2",
            "tenant_id": tenant_id,
            "namespace": namespace,
            "plot_id": plot_id,
            "min_generation": legacy_min,
            "unscoped_by_farm": unscoped_by_farm,
            "by_scope": by_scope,
            "updated_at": now_ts,
        }
        self._atomic(wm_path, persisted)
        return {
            "tenant_id": tenant_id,
            "farm_id": farm_id,
            "namespace": namespace,
            "plot_id": plot_id,
            "geometry_hash": raw_geom or canon_geom,
            "geometry_version": raw_geom or canon_geom,
            "scope_hash": scope_hash,
            "min_generation": new_min,
            "previous_min_generation": exact_min,
            "updated_at": now_ts,
        }

    def advance_fencing_watermark(
        self,
        *,
        plot_id: str,
        fencing_generation: int,
        tenant_id: str = "default_tenant",
        namespace: str = "default",
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        geometry_version: Optional[str] = None,
        fencing_guard: Optional[Callable[[], Any]] = None,
        require_complete_scope: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Atomically advance the durable per-scope write-boundary fencing generation watermark."""
        strict_scope = (
            self.require_complete_scope
            if require_complete_scope is None
            else bool(require_complete_scope)
        )
        raw_geom = _resolve_raw_geometry(geometry_hash, geometry_version)
        t_clean, eff_farm, ns_clean, p_clean, canon_geom, scope_hash = _validate_and_resolve_worldline_scope(
            tenant_id=tenant_id,
            farm_id=farm_id,
            namespace=namespace,
            plot_id=plot_id,
            geometry_hash=geometry_hash,
            geometry_version=geometry_version,
            require_complete_scope=strict_scope,
            require_geometry=bool(strict_scope and (geometry_hash is not None or geometry_version is not None)),
        )
        with self._head_lock(p_clean, t_clean, ns_clean):
            wm_path = self._fencing_watermark_path(p_clean, t_clean, ns_clean)
            eff_generation, wm_data, _effective_min, exact_min = self._enforce_fencing_unlocked(
                wm_path=wm_path,
                scope_hash=scope_hash,
                eff_farm=eff_farm,
                canon_geom=canon_geom,
                fencing_guard=fencing_guard,
                fencing_generation=fencing_generation,
                require_generation=True,
            )
            assert eff_generation is not None
            result = self._advance_fencing_watermark_unlocked(
                wm_path=wm_path,
                wm_data=wm_data,
                tenant_id=t_clean,
                farm_id=eff_farm,
                namespace=ns_clean,
                plot_id=p_clean,
                canon_geom=canon_geom,
                raw_geom=raw_geom,
                scope_hash=scope_hash,
                eff_generation=eff_generation,
                exact_min=exact_min,
                force_write=True,
            )
            assert result is not None
            return result

    def commit_proposal(
        self,
        *,
        plot_id: str,
        proposal: "WorldlineEventProposal",
        namespace: str = "default",
        tenant_id: str = "default_tenant",
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        effective_at: Optional[Any] = None,
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
        require_complete_scope: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Validate and commit a worldline event proposal.

        ASMAE proposes. This service validates, assigns canonical identity,
        and commits. ASMAE never assigns its own event ID.
        """
        if not tenant_id or not tenant_id.strip():
            raise ValueError("tenant_id must not be blank")

        strict_scope = (
            self.require_complete_scope
            if require_complete_scope is None
            else bool(require_complete_scope)
        )
        effective_time = (
            effective_at.isoformat()
            if hasattr(effective_at, "isoformat")
            else str(effective_at or "")
        )
        if not effective_time.strip():
            raise ValueError("effective_at is required")

        violations = self.validate_proposal(proposal, plot_id, tenant_id, namespace)
        if violations:
            raise ValueError(
                f"Event proposal validation failed: {'; '.join(violations)}"
            )

        proposal_geom = str(proposal.geometry_version or getattr(proposal, "geometry_hash", "") or "").strip()
        raw_geom = _resolve_raw_geometry(geometry_hash, proposal_geom)
        t_clean, eff_farm, ns_clean, p_clean, canon_geom, scope_hash = _validate_and_resolve_worldline_scope(
            tenant_id=tenant_id,
            farm_id=farm_id,
            namespace=namespace,
            plot_id=plot_id,
            geometry_hash=geometry_hash,
            geometry_version=proposal_geom,
            require_complete_scope=strict_scope,
            require_geometry=True,
        )

        scientific_payload = _public(dict(proposal.payload or {}))
        payload_hash = compute_payload_hash(scientific_payload)
        explicit_geom_hash = str(geometry_hash or "").strip()
        if not explicit_geom_hash:
            oq_payload = scientific_payload.get("observation_qualified")
            oq_geom = oq_payload.get("geometry_hash") if isinstance(oq_payload, Mapping) else None
            explicit_geom_hash = str(
                oq_geom or scientific_payload.get("geometry_hash") or ""
            ).strip()

        normalized_parents = [
            _canonical_parent(parent) for parent in (proposal.parent_event_ids or [])
        ]
        parent_ids = [parent_id for parent_id, _ in normalized_parents]
        external_parent_refs = [
            external for _, external in normalized_parents if external is not None
        ]

        # Canonicalize parent ordering
        sorted_parents = tuple(sorted(set(parent_ids)))

        # Distinct farms sharing namespace='default' must not collide on event_id.
        # Keep identity_namespace == namespace for legacy callers when farm_id is absent or matches namespace.
        explicit_distinct_farm = bool(
            farm_id is not None and str(farm_id).strip() and str(farm_id).strip() != ns_clean
        )
        identity_namespace = (
            f"{ns_clean}::farm:{eff_farm}" if explicit_distinct_farm else ns_clean
        )

        # Build v2 identity input
        identity_input = EventIdentityInput(
            tenant_id=t_clean,
            namespace=identity_namespace,
            plot_id=p_clean,
            geometry_version=proposal.geometry_version or raw_geom,
            event_type=proposal.event_type,
            effective_time=effective_time,
            observation_or_valid_time=str(proposal.observation_or_valid_time or ""),
            sorted_parent_ids=sorted_parents,
            evidence_set_hash=proposal.evidence_set_hash,
            payload_hash=payload_hash,
            model_version=proposal.model_version,
            calibration_version=proposal.calibration_version,
            authority_contract_version=proposal.authority_contract_version,
            authority_ref=proposal.authority_ref,
            state_schema_version=proposal.state_schema_version,
            worldline_contract_version=WORLDLINE_CONTRACT_VERSION,
        )

        event_id = compute_v2_identity(identity_input)
        authority_ref = proposal.authority_ref

        event_record = {
            "event_id": event_id,
            "identity_version": WORLDLINE_IDENTITY_V2,
            "contract_version": WORLDLINE_CONTRACT_VERSION,
            "tenant_id": t_clean,
            "farm_id": eff_farm,
            "namespace": ns_clean,
            "plot_id": p_clean,
            "scope_hash": scope_hash,
            "event_type": proposal.event_type,
            "geometry_version": proposal.geometry_version or raw_geom,
            "geometry_hash": explicit_geom_hash,
            "effective_at": effective_time,
            "observation_or_valid_time": str(
                proposal.observation_or_valid_time or ""
            ),
            "parent_event_ids": list(sorted_parents),
            "external_parent_refs": external_parent_refs,
            "evidence_set_hash": proposal.evidence_set_hash,
            "payload_hash": payload_hash,
            "model_version": proposal.model_version,
            "calibration_version": proposal.calibration_version,
            "authority_contract_version": proposal.authority_contract_version,
            "state_schema_version": proposal.state_schema_version,
            "authority": authority_ref,
            "authority_ref": authority_ref,
            "payload": scientific_payload,
            "committed_at": _now(),
        }

        event_path = self._event_path(p_clean, event_id, t_clean, ns_clean)
        wm_path = self._fencing_watermark_path(p_clean, t_clean, ns_clean)
        with self._head_lock(p_clean, t_clean, ns_clean):
            eff_generation, wm_data, _effective_min, exact_min = self._enforce_fencing_unlocked(
                wm_path=wm_path,
                scope_hash=scope_hash,
                eff_farm=eff_farm,
                canon_geom=canon_geom,
                fencing_guard=fencing_guard,
                fencing_generation=fencing_generation,
            )

            if event_path.exists():
                # Idempotent — same proposal produces same ID
                existing = self._read(event_path)
                head = self.load_head(p_clean, t_clean, ns_clean)
                existing_seq = int(existing.get("sequence") or 1)
                head_seq = int(head.get("sequence") or 0)
                scoped_latest_by_type = {
                    str(k): dict(v)
                    for k, v in (head.get("scoped_latest_by_type") or {}).items()
                    if isinstance(v, dict)
                }
                scoped_heads = {
                    str(k): dict(v)
                    for k, v in (head.get("scoped_heads") or {}).items()
                    if isinstance(v, dict)
                }
                scope_prev_seq = int((scoped_heads.get(scope_hash) or {}).get("sequence") or 0)
                # ONLY update head if recommitted event is >= current head sequence (prevent rollback)
                if not head or existing_seq >= head_seq or existing_seq >= scope_prev_seq:
                    now_ts = _now()
                    latest_by_type = dict(head.get("latest_by_type") or {})
                    if not head or existing_seq >= head_seq:
                        latest_by_type[proposal.event_type] = event_id
                    scope_types = dict(scoped_latest_by_type.get(scope_hash) or {})
                    if existing_seq >= scope_prev_seq:
                        scope_types[proposal.event_type] = event_id
                        scoped_latest_by_type[scope_hash] = scope_types
                        scoped_heads[scope_hash] = {
                            "tenant_id": t_clean,
                            "farm_id": eff_farm,
                            "namespace": ns_clean,
                            "plot_id": p_clean,
                            "geometry_hash": raw_geom,
                            "geometry_version": proposal.geometry_version or raw_geom,
                            "canonical_geometry_key": canon_geom,
                            "scope_hash": scope_hash,
                            "sequence": max(existing_seq, scope_prev_seq),
                            "latest_event_id": event_id,
                            "latest_event_type": proposal.event_type,
                            "latest_by_type": scope_types,
                            "updated_at": now_ts,
                        }
                    sequence = max(existing_seq, head_seq)
                    self._atomic(self._head_path(p_clean, t_clean, ns_clean), {
                        "contract_version": WORLDLINE_CONTRACT_VERSION,
                        "tenant_id": t_clean,
                        "namespace": ns_clean,
                        "plot_id": p_clean,
                        "sequence": sequence,
                        "latest_event_id": event_id if (not head or existing_seq >= head_seq) else head.get("latest_event_id"),
                        "latest_event_type": proposal.event_type if (not head or existing_seq >= head_seq) else head.get("latest_event_type"),
                        "latest_by_type": latest_by_type,
                        "scoped_latest_by_type": scoped_latest_by_type,
                        "scoped_heads": scoped_heads,
                        "updated_at": now_ts,
                    })
                self._advance_fencing_watermark_unlocked(
                    wm_path=wm_path,
                    wm_data=wm_data,
                    tenant_id=t_clean,
                    farm_id=eff_farm,
                    namespace=ns_clean,
                    plot_id=p_clean,
                    canon_geom=canon_geom,
                    raw_geom=raw_geom,
                    scope_hash=scope_hash,
                    eff_generation=eff_generation,
                    exact_min=exact_min,
                )
                logger.info(
                    "Idempotent event commit: %s already exists (seq %d vs head seq %d)",
                    event_id[:16], existing_seq, head_seq
                )
                return existing

            # Assign contiguous plot-level journal sequence under _head_lock
            head = self.load_head(p_clean, t_clean, ns_clean)
            sequence = int(head.get("sequence", 0) or 0) + 1
            event_record["sequence"] = sequence

            # Persist event
            self._atomic(event_path, event_record)

            # Update head with scoped latest_by_type partition
            now_ts = _now()
            latest_by_type = dict(head.get("latest_by_type") or {})
            latest_by_type[proposal.event_type] = event_id
            scoped_latest_by_type = {
                str(k): dict(v)
                for k, v in (head.get("scoped_latest_by_type") or {}).items()
                if isinstance(v, dict)
            }
            scoped_heads = {
                str(k): dict(v)
                for k, v in (head.get("scoped_heads") or {}).items()
                if isinstance(v, dict)
            }
            scope_types = dict(scoped_latest_by_type.get(scope_hash) or {})
            scope_types[proposal.event_type] = event_id
            scoped_latest_by_type[scope_hash] = scope_types
            scoped_heads[scope_hash] = {
                "tenant_id": t_clean,
                "farm_id": eff_farm,
                "namespace": ns_clean,
                "plot_id": p_clean,
                "geometry_hash": raw_geom,
                "geometry_version": proposal.geometry_version or raw_geom,
                "canonical_geometry_key": canon_geom,
                "scope_hash": scope_hash,
                "sequence": sequence,
                "latest_event_id": event_id,
                "latest_event_type": proposal.event_type,
                "latest_by_type": scope_types,
                "updated_at": now_ts,
            }
            self._atomic(self._head_path(p_clean, t_clean, ns_clean), {
                "contract_version": WORLDLINE_CONTRACT_VERSION,
                "tenant_id": t_clean,
                "namespace": ns_clean,
                "plot_id": p_clean,
                "sequence": sequence,
                "latest_event_id": event_id,
                "latest_event_type": proposal.event_type,
                "latest_by_type": latest_by_type,
                "scoped_latest_by_type": scoped_latest_by_type,
                "scoped_heads": scoped_heads,
                "updated_at": now_ts,
            })
            self._advance_fencing_watermark_unlocked(
                wm_path=wm_path,
                wm_data=wm_data,
                tenant_id=t_clean,
                farm_id=eff_farm,
                namespace=ns_clean,
                plot_id=p_clean,
                canon_geom=canon_geom,
                raw_geom=raw_geom,
                scope_hash=scope_hash,
                eff_generation=eff_generation,
                exact_min=exact_min,
            )

        logger.info(
            "Committed worldline event %s (type=%s, seq=%d)",
            event_id[:16], proposal.event_type, sequence,
        )
        return event_record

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
        """Retrieve latest payload for a specific event_type, partitioned by complete scope when provided."""
        strict_scope = (
            self.require_complete_scope
            if require_complete_scope is None
            else bool(require_complete_scope)
        )
        scoped_query = (
            farm_id is not None
            or geometry_hash is not None
            or geometry_version is not None
            or strict_scope
        )
        head = self.load_head(plot_id, tenant_id, namespace)
        event_id: Optional[str] = None
        if scoped_query:
            t_clean, eff_farm, ns_clean, p_clean, canon_geom, scope_hash = _validate_and_resolve_worldline_scope(
                tenant_id=tenant_id,
                farm_id=farm_id,
                namespace=namespace,
                plot_id=plot_id,
                geometry_hash=geometry_hash,
                geometry_version=geometry_version,
                require_complete_scope=strict_scope,
                require_geometry=bool(strict_scope or geometry_hash is not None or geometry_version is not None),
            )
            scoped_map = head.get("scoped_latest_by_type") or {}
            if canon_geom:
                event_id = (scoped_map.get(scope_hash) or {}).get(event_type)
                if not event_id:
                    scoped_heads = head.get("scoped_heads") or {}
                    best_seq = -1
                    for s_hash, s_meta in scoped_heads.items():
                        if not isinstance(s_meta, dict):
                            continue
                        if (
                            str(s_meta.get("farm_id") or "") != eff_farm
                            or str(s_meta.get("canonical_geometry_key") or "") != canon_geom
                        ):
                            continue
                        cand_id = (scoped_map.get(s_hash) or {}).get(event_type)
                        cand_seq = int(s_meta.get("sequence") or 0)
                        if cand_id and cand_seq >= best_seq:
                            best_seq = cand_seq
                            event_id = str(cand_id)
            else:
                # Farm-scoped without explicit geometry: select highest-sequence matching farm scope.
                scoped_heads = head.get("scoped_heads") or {}
                best_seq = -1
                for s_hash, s_meta in scoped_heads.items():
                    if not isinstance(s_meta, dict):
                        continue
                    if str(s_meta.get("farm_id") or "") != eff_farm:
                        continue
                    cand_id = (scoped_map.get(s_hash) or {}).get(event_type)
                    cand_seq = int(s_meta.get("sequence") or 0)
                    if cand_id and cand_seq >= best_seq:
                        best_seq = cand_seq
                        event_id = str(cand_id)
            if not event_id and not scoped_map:
                # Backward-compatible read of pre-V45 head without scoped_latest_by_type
                legacy_id = (head.get("latest_by_type") or {}).get(event_type)
                if legacy_id:
                    legacy_ev = self.load_event(p_clean, str(legacy_id), t_clean, ns_clean)
                    if legacy_ev:
                        ev_farm = _resolve_effective_farm_id(
                            legacy_ev.get("farm_id"), str(legacy_ev.get("namespace") or "")
                        )
                        ev_geom = _canonical_geometry_key(
                            legacy_ev.get("geometry_hash"), legacy_ev.get("geometry_version")
                        )
                        farm_ok = (not eff_farm) or (ev_farm == eff_farm)
                        geom_ok = (not canon_geom) or (ev_geom == canon_geom)
                        if farm_ok and geom_ok:
                            event_id = str(legacy_id)
        else:
            event_id = (head.get("latest_by_type") or {}).get(event_type)

        event = (
            self.load_event(plot_id, str(event_id), tenant_id, namespace)
            if event_id else {}
        )
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return {}
        result = dict(payload)
        result["_worldline_event_id"] = event.get("event_id")
        return result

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
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
        require_complete_scope: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Convenience method to propose and commit an event in one canonical step."""
        if not str(authority or "").strip():
            raise ValueError("authority is required for worldline writes")
        raw_geom = _resolve_raw_geometry(geometry_hash, geometry_version)
        if not raw_geom:
            raise ValueError("geometry_hash is required for worldline writes")

        payload_dict = dict(payload or {})
        if effective_at is None or not str(effective_at).strip():
            raise ValueError("effective_at is required for worldline writes")
        if observation_or_valid_time is None or not str(observation_or_valid_time).strip():
            raise ValueError("observation_or_valid_time is required for worldline writes")
        valid_time = observation_or_valid_time
        if hasattr(valid_time, "isoformat"):
            valid_time = valid_time.isoformat()

        parents = tuple(parent_event_ids or ())

        proposal = WorldlineEventProposal(
            event_type=str(event_type),
            payload=payload_dict,
            parent_event_ids=parents,
            geometry_version=raw_geom,
            evidence_set_hash=_stable(payload or {}),
            model_version="asmae_v0.5.0",
            calibration_version="",
            authority_contract_version="authority_v1",
            authority_ref=str(authority),
            state_schema_version=STATE_SCHEMA_VERSION,
            observation_or_valid_time=str(valid_time),
        )

        return self.commit_proposal(
            plot_id=plot_id,
            proposal=proposal,
            effective_at=effective_at,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=raw_geom,
            namespace=namespace,
            fencing_guard=fencing_guard,
            fencing_generation=fencing_generation,
            require_complete_scope=require_complete_scope,
        )

    def hydrate_context(
        self,
        plot_id: str,
        context: Dict[str, Any],
        valid_time_T: Optional[Any] = None,
        knowledge_cutoff_K: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Hydrate missing live inputs or execute bitemporal historical hydration."""
        geometry_hash = str(context.get("geometry_hash", "") or "").strip()
        geometry_version = str(context.get("geometry_version", "") or "").strip() or None
        geom_filter = geometry_hash or None
        tenant_id = str(context.get("tenant_id") or "default_tenant")
        namespace = str(context.get("worldline_namespace") or "default")
        raw_farm = context.get("farm_id")
        if raw_farm is None:
            pns = context.get("plot_namespace")
            if isinstance(pns, Mapping):
                raw_farm = pns.get("farm_id")
            elif pns is not None:
                raw_farm = getattr(pns, "farm_id", None)
        farm_id = str(raw_farm or "").strip() or None

        def _archive_geom_matches(arch: Mapping[str, Any]) -> bool:
            arch_geom = str(arch.get("geometry_hash", "") or "").strip()
            if not geometry_hash:
                return arch_geom == geometry_hash
            return _canonical_geometry_key(arch_geom) == _canonical_geometry_key(geometry_hash)

        t_param = valid_time_T or context.get("observation_valid_time") or context.get("as_of")
        k_param = (
            knowledge_cutoff_K
            or context.get("knowledge_cutoff_time")
            or context.get("knowledge_cutoff_K")
            or context.get("knowledge_cutoff")
        )

        if t_param is not None and k_param is not None:
            # Dual-clock bitemporal replay mode
            t_dt = _parse_utc_iso(t_param)
            k_dt = _parse_utc_iso(k_param)

            selected_evidence_set: List[Dict[str, Any]] = []

            archive_payload = self.latest_eligible_payload(
                plot_id,
                "ARCHIVE_POSTERIOR_VALIDATED",
                t_dt,
                k_dt,
                tenant_id,
                namespace,
                fail_on_corrupt=True,
                farm_id=farm_id,
                geometry_hash=geom_filter,
                geometry_version=geometry_version,
            )
            if archive_payload is None and farm_id and namespace == "default":
                # Backward-compatible read of legacy farm-unscoped events on shared default namespace
                # (strictly filters rec_farm == "" and geometry_hash, so another farm's event can NEVER leak).
                archive_payload = self.latest_eligible_payload(
                    plot_id,
                    "ARCHIVE_POSTERIOR_VALIDATED",
                    t_dt,
                    k_dt,
                    tenant_id,
                    namespace,
                    fail_on_corrupt=True,
                    farm_id="",
                    geometry_hash=geom_filter,
                    geometry_version=geometry_version,
                )
            if archive_payload:
                archive = archive_payload.get("archive_posterior")
                if isinstance(archive, dict) and _archive_geom_matches(archive):
                    context["archive_posterior"] = archive
                    context["archive_metrics"] = archive_payload.get(
                        "historical_metrics", {}
                    )
                    context["archive_baselines"] = archive_payload.get("baseline", {})
                    context["archive_bma"] = archive_payload.get("archive_bma", {})
                    context["retrovalidation_residuals"] = archive_payload.get(
                        "retrovalidation", {}
                    )
                    context["archive_metrics_hash"] = (
                        archive_payload.get("archive_metrics_hash")
                        or _stable(archive_payload)
                    )
                    context["archive_metrics_status"] = "available"
                    context["worldline_archive_event_id"] = archive_payload.get(
                        "_worldline_event_id"
                    )
                    selected_evidence_set.append({
                        "event_id": archive_payload.get("_worldline_event_id"),
                        "event_type": "ARCHIVE_POSTERIOR_VALIDATED",
                        "committed_at": archive_payload.get("_worldline_committed_at"),
                        "observation_or_valid_time": archive_payload.get("_worldline_valid_time"),
                        "payload_hash": archive_payload.get("_worldline_payload_hash") or _stable(archive_payload),
                    })

            crop_payload = self.latest_eligible_payload(
                plot_id,
                "CROP_POSTERIOR",
                t_dt,
                k_dt,
                tenant_id,
                namespace,
                fail_on_corrupt=True,
                farm_id=farm_id,
                geometry_hash=geom_filter,
                geometry_version=geometry_version,
            )
            if crop_payload is None and farm_id and namespace == "default":
                crop_payload = self.latest_eligible_payload(
                    plot_id,
                    "CROP_POSTERIOR",
                    t_dt,
                    k_dt,
                    tenant_id,
                    namespace,
                    fail_on_corrupt=True,
                    farm_id="",
                    geometry_hash=geom_filter,
                    geometry_version=geometry_version,
                )
            if crop_payload:
                crop_posterior = crop_payload.get("crop_posterior", {})
                context["crop_posterior"] = crop_posterior
                context["crop_posterior_lineage"] = (
                    crop_payload.get("content_hash")
                    or crop_posterior.get("content_hash")
                    or _stable(crop_payload)
                )
                context["crop_lineage_id"] = crop_posterior.get("lineage_id")
                context["worldline_crop_event_id"] = crop_payload.get(
                    "_worldline_event_id"
                )
                selected_evidence_set.append({
                    "event_id": crop_payload.get("_worldline_event_id"),
                    "event_type": "CROP_POSTERIOR",
                    "committed_at": crop_payload.get("_worldline_committed_at"),
                    "observation_or_valid_time": crop_payload.get("_worldline_valid_time"),
                    "payload_hash": crop_payload.get("_worldline_payload_hash") or _stable(crop_payload),
                })

            selected_evidence_set.sort(
                key=lambda item: (str(item.get("event_type")), str(item.get("event_id")))
            )
            evidence_digest = hashlib.sha256(
                json.dumps(selected_evidence_set, sort_keys=True).encode("utf-8")
            ).hexdigest()

            head = self.load_head(plot_id, tenant_id, namespace)
            head_seq = int(head.get("sequence") or 0) if head else 0
            anchor_bound = bool(self.durable_anchor_root and self.durable_anchor_root.exists())

            replay_receipt = {
                "contract_version": "canonical_bitemporal_replay_receipt_v1",
                "replay_mode": "bitemporal_deterministic_v1",
                "tenant_id": tenant_id,
                "plot_id": plot_id,
                "geometry_hash": geometry_hash,
                "query_parameters": {
                    "observation_valid_time": t_dt.isoformat(),
                    "knowledge_cutoff_time": k_dt.isoformat(),
                },
                "selected_evidence_set": selected_evidence_set,
                "evidence_set_digest": f"sha256:{evidence_digest}",
                "journal_generation": head_seq,
                "durable_anchor_generation": head_seq if anchor_bound else 0,
                "durable_anchor_bound": anchor_bound,
                "durable_anchor_root": str(self.durable_anchor_root) if self.durable_anchor_root else "unmounted",
                "status": "replayed",
            }
            context["bitemporal_replay_receipt"] = replay_receipt
            # Immutable historical replay never binds mutable live head
            context["plot_worldline_head"] = None
            return context

        # Live forward assimilation mode
        archive_event = self.latest_payload(
            plot_id,
            "ARCHIVE_POSTERIOR_VALIDATED",
            tenant_id,
            namespace,
            farm_id=farm_id,
            geometry_hash=geom_filter,
            geometry_version=geometry_version,
        )
        if not archive_event and farm_id and namespace == "default":
            archive_event = self.latest_payload(
                plot_id,
                "ARCHIVE_POSTERIOR_VALIDATED",
                tenant_id,
                namespace,
                farm_id="",
                geometry_hash=geom_filter,
                geometry_version=geometry_version,
            )
        archive = archive_event.get("archive_posterior")
        if (
            not context.get("archive_posterior")
            and isinstance(archive, dict)
            and _archive_geom_matches(archive)
        ):
            context["archive_posterior"] = archive
            context["archive_metrics"] = archive_event.get(
                "historical_metrics", {}
            )
            context["archive_baselines"] = archive_event.get("baseline", {})
            context["archive_bma"] = archive_event.get("archive_bma", {})
            context["retrovalidation_residuals"] = archive_event.get(
                "retrovalidation", {}
            )
            context["archive_metrics_hash"] = archive_event.get(
                "archive_metrics_hash"
            ) or _stable(archive_event)
            context["archive_metrics_status"] = "available"
            context["worldline_archive_event_id"] = archive_event.get(
                "_worldline_event_id"
            )

        crop_payload = self.latest_payload(
            plot_id,
            "CROP_POSTERIOR",
            tenant_id,
            namespace,
            farm_id=farm_id,
            geometry_hash=geom_filter,
            geometry_version=geometry_version,
        )
        if not crop_payload and farm_id and namespace == "default":
            crop_payload = self.latest_payload(
                plot_id,
                "CROP_POSTERIOR",
                tenant_id,
                namespace,
                farm_id="",
                geometry_hash=geom_filter,
                geometry_version=geometry_version,
            )
        if crop_payload and not context.get("crop_posterior"):
            crop_posterior = crop_payload.get("crop_posterior", {})
            context["crop_posterior"] = crop_posterior
            context["crop_posterior_lineage"] = crop_payload.get(
                "content_hash"
            ) or crop_posterior.get(
                "content_hash"
            ) or _stable(crop_payload)
            context["crop_lineage_id"] = crop_posterior.get(
                "lineage_id"
            )
        context["plot_worldline_head"] = self.load_head(
            plot_id, tenant_id, namespace
        )
        return context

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
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
        require_complete_scope: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Commit an ASMAE execution result to canonical worldline history."""
        artifact = dict(result.get("plot_state_artifact") or {})
        if not artifact:
            return {}
        raw_geom = _resolve_raw_geometry(geometry_hash, geometry_version)
        if not raw_geom:
            raise ValueError("geometry_hash is required for worldline writes")
        event_type = (
            "CURRENT_POSTERIOR_VALIDATED"
            if bool(
                (result.get("diagnostics") or {}).get(
                    "scientific_production_usable", False
                )
            )
            else "CURRENT_POSTERIOR_DIAGNOSTIC"
        )
        artifact_time = str(artifact.get("as_of") or "").strip()
        artifact_authority = str(
            artifact.get("authority_level") or ""
        ).strip()
        if not artifact_time:
            raise ValueError("plot-state artifact as_of is required")
        if not artifact_authority:
            raise ValueError("plot-state artifact authority_level is required")
        resolved_farm_id = farm_id if farm_id is not None else (
            str(result.get("farm_id") or "").strip() or None
        )
        event = self.commit_event(
            plot_id=str(result.get("plot_id", "")),
            event_type=event_type,
            geometry_hash=raw_geom,
            effective_at=artifact_time,
            observation_or_valid_time=artifact_time,
            authority=artifact_authority,
            tenant_id=tenant_id,
            farm_id=resolved_farm_id,
            namespace=namespace,
            fencing_guard=fencing_guard,
            fencing_generation=fencing_generation,
            require_complete_scope=require_complete_scope,
            payload={
                "plot_state_artifact": artifact,
                "output_content_hash": result.get("content_hash"),
                "snapshot_ref": snapshot_ref,
                "archive_update_candidate": event_type
                == "CURRENT_POSTERIOR_VALIDATED",
            },
        )
        return event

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
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
        require_complete_scope: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Commit an archive observation acquisition requirement."""
        raw_geom = _resolve_raw_geometry(geometry_hash, geometry_version)
        if not raw_geom:
            raise ValueError("geometry_hash is required for worldline writes")
        event_time = datetime.now(timezone.utc)
        return self.commit_event(
            plot_id=plot_id,
            event_type="ARCHIVE_ACQUISITION_PLAN",
            geometry_hash=raw_geom,
            authority="DIAGNOSTIC",
            effective_at=event_time,
            observation_or_valid_time=event_time,
            tenant_id=tenant_id,
            farm_id=farm_id,
            namespace=namespace,
            fencing_guard=fencing_guard,
            fencing_generation=fencing_generation,
            require_complete_scope=require_complete_scope,
            payload={
                "status": "needs_observations",
                "reason": reason,
                "requested_sources": ["sentinel2", "sentinel1", "weather"],
                "synthetic_observations_allowed": False,
            },
        )


# ── WorldlineEventProposal ───────────────────────────────────────────────────

from dataclasses import dataclass, field as dc_field
from services.agribrain.scientific_contracts.state_schema_ref import STATE_SCHEMA_VERSION


@dataclass(frozen=True)
class WorldlineEventProposal:
    """Immutable proposal for a worldline event.

    ASMAE (or any layer) submits this. The canonical service validates,
    assigns identity, performs idempotency checking, and commits.

    The proposer NEVER assigns an event ID.
    """
    event_type: str
    payload: Mapping[str, Any]
    parent_event_ids: tuple = ()
    geometry_version: str = ""
    evidence_set_hash: str = ""
    model_version: str = ""
    calibration_version: str = ""
    authority_contract_version: str = "authority_v1"
    authority_ref: str = ""
    state_schema_version: str = STATE_SCHEMA_VERSION
    observation_or_valid_time: Optional[str] = None
    geometry_hash: str = ""

    def __post_init__(self) -> None:
        gv = str(self.geometry_version or "").strip()
        gh = str(self.geometry_hash or "").strip()
        if gv and gh:
            _canonical_geometry_key(gh, gv)
        elif gh and not gv:
            object.__setattr__(self, "geometry_version", gh)
        elif gv and not gh:
            object.__setattr__(self, "geometry_hash", gv)

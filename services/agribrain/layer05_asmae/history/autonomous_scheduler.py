"""Durable, Crash-Safe Autonomous Lifecycle Scheduler & Unattended Worker (ASMAE V4.1-C / V4.2-F).

Provides unattended, cross-process-safe scheduling, renewable fencing leases,
per-stage durable checkpointing, persistent validation consumption history, and
learning candidate lineage for ``AutonomousWorldModelLifecycle`` across 4-part
plot scopes ``(tenant_id, farm_id, plot_id, geometry_hash, namespace)``:

  - ACID SQLite WAL state store (``autonomous_scheduler_state.sqlite3``,
    ``PRAGMA journal_mode=WAL``, ``PRAGMA synchronous=FULL``)
  - Monotonic ``fencing_generation`` leases (``plot_leases``) paired with atomic
    lockfiles (``locks/<scope_hash>.lock``) supporting background heartbeat renewal,
    expiry checks on ``expires_at`` / ``heartbeat_at``, and fail-closed ``LeaseLostError``
    fencing on every stage checkpoint and final commit
  - Durable multi-stage cycle journal (``cycle_runs``) recording ``RUNNING``,
    ``COMPLETED``, ``FAILED``, and ``INTERRUPTED`` states with per-stage
    ``last_completed_stage`` checkpoints, exponential failure backoff, and crash recovery
  - Persistent held-out validation consumption (``learning_validation_consumption``)
    and candidate proposal lineage (``learning_candidate_lineage``) across restarts
  - Unattended background daemon loop (``AutonomousSchedulerWorker``)
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

from services.agribrain.world_model.canonical_worldline import _parse_utc_iso

try:
    from services.agribrain.common.plot_namespace import (
        LeaseLostError as SharedLeaseLostError,
    )
except ImportError:  # pragma: no cover - short PYTHONPATH fallback
    from common.plot_namespace import (  # type: ignore[no-redef]
        LeaseLostError as SharedLeaseLostError,
    )

SCHEDULER_CONTRACT_VERSION = "asmae_autonomous_scheduler_v4_2"
DEFAULT_DB_FILENAME = "autonomous_scheduler_state.sqlite3"
CYCLE_STATUS_VALUES = ("RUNNING", "COMPLETED", "FAILED", "INTERRUPTED")
_RELEASED_LEASE_EXPIRES_AT = "1970-01-01T00:00:00+00:00"


class AutonomousSchedulerError(RuntimeError):
    """Base error for durable autonomous scheduler failures."""


class PlotCycleLockedError(AutonomousSchedulerError):
    """Raised when a 4-part plot scope is already actively locked by another worker."""


class LeaseLostError(SharedLeaseLostError, AutonomousSchedulerError):
    """Raised when a worker's plot lease expired or was superseded by a newer fencing generation."""


class EventHistoryImmutabilityError(ValueError):
    """Raised on any attempt to mutate, overwrite, or fork persisted event hypothesis revisions."""


_EVENT_HISTORY_GENESIS_HASH = "0" * 64


def _norm_cutoff_iso(raw_val: str) -> str:
    txt = str(raw_val or "").strip()
    if not txt:
        return ""
    parsed = _parse_utc_iso(txt)
    if parsed is not None:
        return parsed.astimezone(timezone.utc).isoformat()
    return txt


def _compute_event_revision_sha256(
    *,
    scope_hash: str,
    event_key: str,
    cycle_id: str,
    as_of_cutoff: str,
    knowledge_cutoff_at: str,
    event_type: Optional[str],
    epistemic_classification: Optional[str],
    prior_top_hypothesis: Optional[str],
    revised_top_hypothesis: Optional[str],
    prior_confidence: Optional[float],
    revised_confidence: Optional[float],
    rewrites_historical_knowledge: bool,
    revision_json: str,
    prev_revision_sha256: str,
) -> str:
    body = {
        "scope_hash": str(scope_hash),
        "event_key": str(event_key),
        "cycle_id": str(cycle_id),
        "as_of_cutoff": str(as_of_cutoff),
        "knowledge_cutoff_at": str(knowledge_cutoff_at),
        "event_type": event_type,
        "epistemic_classification": epistemic_classification,
        "prior_top_hypothesis": prior_top_hypothesis,
        "revised_top_hypothesis": revised_top_hypothesis,
        "prior_confidence": float(prior_confidence) if prior_confidence is not None else None,
        "revised_confidence": float(revised_confidence) if revised_confidence is not None else None,
        "rewrites_historical_knowledge": bool(rewrites_historical_knowledge),
        "revision_json": str(revision_json),
        "prev_revision_sha256": str(prev_revision_sha256),
    }
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)


def _utc_now(now_utc: Optional[datetime] = None) -> datetime:
    if now_utc is not None:
        return now_utc.astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    last_exc: Optional[Exception] = None
    for attempt in range(12):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.01 * (attempt + 1))
    with contextlib.suppress(OSError):
        tmp.unlink(missing_ok=True)
    if last_exc is not None:
        raise last_exc


def compute_plot_scope_hash(
    tenant_id: str,
    farm_id: str,
    plot_id: str,
    geometry_hash: str,
    namespace: str = "default",
) -> str:
    """Compute deterministic collision-resistant SHA-256 hash for a 4-part plot scope + namespace."""
    t_id = str(tenant_id or "").strip()
    f_id = str(farm_id or "").strip()
    p_id = str(plot_id or "").strip()
    g_hash = str(geometry_hash or "").strip()
    ns_raw = str(namespace or "default").strip() or "default"
    ns = "default" if ns_raw.lower() == "default" else ns_raw
    if not t_id or not f_id or not p_id or not g_hash:
        raise ValueError(
            f"complete_4part_scope_required:tenant_id={t_id},farm_id={f_id},plot_id={p_id},geometry_hash={g_hash}"
        )
    key = _canonical_json([t_id, f_id, p_id, g_hash, ns])
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _open_scheduler_sqlite(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=FULL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=15000;")
    return conn


def _ensure_scheduler_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS registered_plots (
            scope_hash TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            farm_id TEXT NOT NULL,
            plot_id TEXT NOT NULL,
            geometry_hash TEXT NOT NULL,
            namespace TEXT NOT NULL DEFAULT 'default',
            cadence_seconds INTEGER NOT NULL DEFAULT 21600,
            enabled INTEGER NOT NULL DEFAULT 1,
            next_due_at TEXT,
            last_cycle_id TEXT,
            last_status TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            registered_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE INDEX IF NOT EXISTS idx_registered_plots_due
            ON registered_plots(enabled, next_due_at);

        CREATE INDEX IF NOT EXISTS idx_registered_plots_plot
            ON registered_plots(plot_id, tenant_id);

        CREATE TABLE IF NOT EXISTS cycle_runs (
            cycle_id TEXT PRIMARY KEY,
            scope_hash TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            farm_id TEXT NOT NULL,
            plot_id TEXT NOT NULL,
            geometry_hash TEXT NOT NULL,
            namespace TEXT NOT NULL DEFAULT 'default',
            status TEXT NOT NULL,
            last_completed_stage TEXT,
            started_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            finished_at TEXT,
            next_due_at TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            error_message TEXT,
            receipt_json TEXT,
            worker_pid INTEGER,
            fencing_generation INTEGER NOT NULL DEFAULT 0
        );

        CREATE INDEX IF NOT EXISTS idx_cycle_runs_scope_started
            ON cycle_runs(scope_hash, started_at DESC);

        CREATE INDEX IF NOT EXISTS idx_cycle_runs_status
            ON cycle_runs(status, updated_at);

        CREATE TABLE IF NOT EXISTS plot_leases (
            scope_hash TEXT PRIMARY KEY,
            owner_token TEXT NOT NULL,
            fencing_generation INTEGER NOT NULL,
            acquired_at TEXT NOT NULL,
            heartbeat_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            worker_pid INTEGER,
            cycle_id TEXT
        );

        CREATE TABLE IF NOT EXISTS learning_validation_consumption (
            scope_hash TEXT NOT NULL,
            observation_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            cycle_id TEXT NOT NULL,
            dataset_manifest_hash TEXT,
            consumed_at TEXT NOT NULL,
            PRIMARY KEY(scope_hash, observation_id, channel)
        );

        CREATE INDEX IF NOT EXISTS idx_learning_val_scope
            ON learning_validation_consumption(scope_hash, consumed_at DESC);

        CREATE TABLE IF NOT EXISTS learning_candidate_lineage (
            proposal_id TEXT PRIMARY KEY,
            scope_hash TEXT NOT NULL,
            cycle_id TEXT NOT NULL,
            status TEXT NOT NULL,
            execution_mode TEXT,
            dataset_manifest_hash TEXT,
            previous_parameter_hash TEXT,
            candidate_parameter_hash TEXT,
            created_at TEXT NOT NULL,
            receipt_json TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_learning_lineage_scope_created
            ON learning_candidate_lineage(scope_hash, created_at DESC);

        CREATE TABLE IF NOT EXISTS event_hypothesis_revisions (
            scope_hash TEXT NOT NULL,
            event_key TEXT NOT NULL,
            cycle_id TEXT NOT NULL,
            as_of_cutoff TEXT NOT NULL,
            event_type TEXT,
            epistemic_classification TEXT,
            prior_top_hypothesis TEXT,
            revised_top_hypothesis TEXT,
            prior_confidence REAL,
            revised_confidence REAL,
            rewrites_historical_knowledge INTEGER NOT NULL DEFAULT 0,
            recorded_at TEXT NOT NULL,
            revision_json TEXT NOT NULL,
            revision_sha256 TEXT,
            prev_revision_sha256 TEXT,
            knowledge_cutoff_at TEXT,
            PRIMARY KEY (scope_hash, event_key, cycle_id)
        );

        CREATE INDEX IF NOT EXISTS idx_event_hyp_rev_scope_recorded
            ON event_hypothesis_revisions(scope_hash, recorded_at DESC);
        """
    )

    # Safe schema migration for pre-V4.2 SQLite DB files lacking cycle_runs.fencing_generation
    cols = {
        str(r["name"])
        for r in conn.execute("PRAGMA table_info(cycle_runs);").fetchall()
    }
    if "fencing_generation" not in cols:
        conn.execute("ALTER TABLE cycle_runs ADD COLUMN fencing_generation INTEGER NOT NULL DEFAULT 0;")

    # Safe schema migration for pre-V4.4 SQLite DB files lacking immutable hash-chain / bitemporal columns
    ev_cols = {
        str(r["name"])
        for r in conn.execute("PRAGMA table_info(event_hypothesis_revisions);").fetchall()
    }
    for col_name, col_type in (
        ("revision_sha256", "TEXT"),
        ("prev_revision_sha256", "TEXT"),
        ("knowledge_cutoff_at", "TEXT"),
    ):
        if col_name not in ev_cols:
            conn.execute(f"ALTER TABLE event_hypothesis_revisions ADD COLUMN {col_name} {col_type};")


class PlotLeaseHandle:
    """Renewable, fenced plot lease handle with backward-compatible dict-like access (V41-P1-03)."""

    def __init__(
        self,
        *,
        scheduler: "AutonomousLifecycleScheduler",
        payload: Dict[str, Any],
        lock_path: Path,
        clock_anchor_utc: Optional[datetime] = None,
        clock_anchor_mono: Optional[float] = None,
    ) -> None:
        self._scheduler = scheduler
        self._lock = threading.Lock()
        self._payload: Dict[str, Any] = dict(payload)
        self._payload["lock_path"] = str(lock_path)
        self.lock_path = Path(lock_path)
        self.scope_hash: str = str(payload["scope_hash"])
        self.tenant_id: str = str(payload.get("tenant_id") or "")
        self.farm_id: str = str(payload.get("farm_id") or "")
        self.plot_id: str = str(payload.get("plot_id") or "")
        self.geometry_hash: str = str(payload.get("geometry_hash") or "")
        self.namespace: str = str(payload.get("namespace") or "default")
        self.owner_token: str = str(payload["owner_token"])
        self.fencing_generation: int = int(payload["fencing_generation"])
        self.ttl_seconds: float = float(payload["ttl_seconds"])
        self.acquired_at: str = str(payload["acquired_at"])
        self.heartbeat_at: str = str(payload["heartbeat_at"])
        self.expires_at: str = str(payload["expires_at"])
        self.stale_recovered: bool = bool(payload.get("stale_recovered", False))
        self.cycle_id: Optional[str] = payload.get("cycle_id")
        self._clock_anchor_utc: Optional[datetime] = (
            clock_anchor_utc.astimezone(timezone.utc) if clock_anchor_utc is not None else None
        )
        self._clock_anchor_mono: float = (
            float(clock_anchor_mono) if clock_anchor_mono is not None else time.monotonic()
        )

    def _effective_now(self, now_utc: Optional[datetime] = None) -> datetime:
        if now_utc is not None:
            return now_utc.astimezone(timezone.utc)
        if self._clock_anchor_utc is not None:
            elapsed = max(0.0, time.monotonic() - self._clock_anchor_mono)
            return self._clock_anchor_utc + timedelta(seconds=elapsed)
        return datetime.now(timezone.utc)

    def _update_local_state(
        self,
        *,
        heartbeat_at: Optional[str] = None,
        expires_at: Optional[str] = None,
        cycle_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if heartbeat_at is not None:
                self.heartbeat_at = heartbeat_at
                self._payload["heartbeat_at"] = heartbeat_at
            if expires_at is not None:
                self.expires_at = expires_at
                self._payload["expires_at"] = expires_at
            if cycle_id is not None:
                self.cycle_id = cycle_id
                self._payload["cycle_id"] = cycle_id
            return dict(self._payload)

    def renew_lease(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        """Extend heartbeat_at & expires_at in SQLite WAL and lockfile; raise LeaseLostError if lost."""
        return self._scheduler._renew_plot_lease(self, now_utc=now_utc)

    def assert_lease_valid(self, now_utc: Optional[datetime] = None) -> int:
        """Verify (owner_token, fencing_generation) is still active & unexpired; return fencing_generation."""
        return self._scheduler._assert_plot_lease_valid(self, now_utc=now_utc)

    def bind_cycle_id(self, cycle_id: str, *, now_utc: Optional[datetime] = None) -> None:
        """Attach the active cycle_id to the lease row and lockfile."""
        self._scheduler._bind_cycle_id_to_lease(self, cycle_id=cycle_id, now_utc=now_utc)

    # Backward-compatible dict-like accessors
    def __getitem__(self, key: str) -> Any:
        with self._lock:
            return self._payload[key]

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._payload.get(key, default)

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._payload

    def keys(self):
        with self._lock:
            return list(self._payload.keys())

    def items(self):
        with self._lock:
            return list(self._payload.items())

    def values(self):
        with self._lock:
            return list(self._payload.values())

    def __iter__(self):
        with self._lock:
            return iter(list(self._payload.keys()))

    def to_dict(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._payload)


class AutonomousLifecycleScheduler:
    """Durable SQLite-WAL + renewable fenced lease scheduler for unattended ASMAE plot lifecycles."""

    _STALE_LOCK_GUARD = threading.Lock()

    def __init__(
        self,
        state_dir: Path,
        *,
        db_filename: str = DEFAULT_DB_FILENAME,
        lock_ttl_seconds: float = 1800.0,
        base_backoff_seconds: float = 300.0,
        max_backoff_seconds: float = 86400.0,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / db_filename
        self.locks_dir = self.state_dir / "locks"
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        self.lock_ttl_seconds = max(0.05, float(lock_ttl_seconds))
        self.base_backoff_seconds = max(1.0, float(base_backoff_seconds))
        self.max_backoff_seconds = max(self.base_backoff_seconds, float(max_backoff_seconds))

        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)

    # ------------------------------------------------------------------
    # Lockfile & fenced lease management
    # ------------------------------------------------------------------
    def _lock_file_path(self, scope_hash: str) -> Path:
        return self.locks_dir / f"{scope_hash}.lock"

    @staticmethod
    def _read_lock_metadata(lock_path: Path) -> Optional[Dict[str, Any]]:
        if not lock_path.is_file():
            return None
        try:
            raw = lock_path.read_text(encoding="utf-8").strip()
            if not raw:
                return None
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    def _is_lock_stale(
        self,
        lock_path: Path,
        *,
        now_dt: datetime,
        ttl_seconds: float,
    ) -> bool:
        """Check lock staleness using expires_at / heartbeat_at first so renewed leases are NEVER stale."""
        if not lock_path.is_file():
            return False
        meta = self._read_lock_metadata(lock_path)
        if meta is not None:
            if meta.get("expires_at"):
                exp_dt = _parse_utc_iso(str(meta["expires_at"]))
                if exp_dt is not None:
                    return now_dt >= exp_dt.astimezone(timezone.utc)
            if meta.get("heartbeat_at"):
                hb_dt = _parse_utc_iso(str(meta["heartbeat_at"]))
                if hb_dt is not None:
                    eff_ttl = (
                        float(meta["ttl_seconds"])
                        if meta.get("ttl_seconds") is not None
                        else float(ttl_seconds)
                    )
                    return (now_dt - hb_dt.astimezone(timezone.utc)).total_seconds() >= eff_ttl
            if meta.get("acquired_at"):
                acq_dt = _parse_utc_iso(str(meta["acquired_at"]))
                if acq_dt is not None:
                    return (now_dt - acq_dt.astimezone(timezone.utc)).total_seconds() >= float(ttl_seconds)
        try:
            mtime_dt = datetime.fromtimestamp(lock_path.stat().st_mtime, tz=timezone.utc)
            return (now_dt - mtime_dt).total_seconds() >= float(ttl_seconds)
        except OSError:
            return False

    def _write_lockfile_atomic(self, lock_path: Path, payload: Mapping[str, Any]) -> None:
        _atomic_write_text(lock_path, _canonical_json(dict(payload)) + "\n")

    @staticmethod
    def _verify_lease_row_unlocked(
        conn: sqlite3.Connection,
        lease: PlotLeaseHandle,
        *,
        now_dt: datetime,
    ) -> int:
        row = conn.execute(
            "SELECT owner_token, fencing_generation, expires_at FROM plot_leases WHERE scope_hash = ?",
            (lease.scope_hash,),
        ).fetchone()
        if row is None:
            raise LeaseLostError(
                f"plot_lease_missing:scope_hash={lease.scope_hash[:12]}:gen={lease.fencing_generation}"
            )
        cur_owner = str(row["owner_token"] or "")
        cur_gen = int(row["fencing_generation"])
        if cur_owner != lease.owner_token or cur_gen != lease.fencing_generation:
            raise LeaseLostError(
                f"plot_lease_superseded:scope_hash={lease.scope_hash[:12]}:"
                f"expected_gen={lease.fencing_generation}:actual_gen={cur_gen}"
            )
        exp_dt = _parse_utc_iso(str(row["expires_at"] or ""))
        if exp_dt is None or exp_dt.astimezone(timezone.utc) <= now_dt:
            raise LeaseLostError(
                f"plot_lease_expired:scope_hash={lease.scope_hash[:12]}:"
                f"gen={lease.fencing_generation}:expires_at={row['expires_at']}"
            )
        return lease.fencing_generation

    def _renew_plot_lease(
        self,
        lease: PlotLeaseHandle,
        *,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        now_dt = lease._effective_now(now_utc)
        now_iso = now_dt.isoformat()
        new_expires_iso = (now_dt + timedelta(seconds=lease.ttl_seconds)).isoformat()

        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                self._verify_lease_row_unlocked(conn, lease, now_dt=now_dt)
                cur = conn.execute(
                    """
                    UPDATE plot_leases
                    SET heartbeat_at = ?, expires_at = ?
                    WHERE scope_hash = ? AND owner_token = ? AND fencing_generation = ?
                    """,
                    (now_iso, new_expires_iso, lease.scope_hash, lease.owner_token, lease.fencing_generation),
                )
                if cur.rowcount != 1:
                    raise LeaseLostError(
                        f"plot_lease_renew_failed:scope_hash={lease.scope_hash[:12]}:gen={lease.fencing_generation}"
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        updated_payload = lease._update_local_state(heartbeat_at=now_iso, expires_at=new_expires_iso)
        self._write_lockfile_atomic(lease.lock_path, updated_payload)
        return updated_payload

    def _assert_plot_lease_valid(
        self,
        lease: PlotLeaseHandle,
        *,
        now_utc: Optional[datetime] = None,
    ) -> int:
        now_dt = lease._effective_now(now_utc)
        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            return self._verify_lease_row_unlocked(conn, lease, now_dt=now_dt)

    def _bind_cycle_id_to_lease(
        self,
        lease: PlotLeaseHandle,
        *,
        cycle_id: str,
        now_utc: Optional[datetime] = None,
    ) -> None:
        now_dt = lease._effective_now(now_utc)
        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                self._verify_lease_row_unlocked(conn, lease, now_dt=now_dt)
                conn.execute(
                    """
                    UPDATE plot_leases
                    SET cycle_id = ?
                    WHERE scope_hash = ? AND owner_token = ? AND fencing_generation = ?
                    """,
                    (cycle_id, lease.scope_hash, lease.owner_token, lease.fencing_generation),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        updated_payload = lease._update_local_state(cycle_id=cycle_id)
        self._write_lockfile_atomic(lease.lock_path, updated_payload)

    @contextlib.contextmanager
    def acquire_plot_lock(
        self,
        tenant_id: str,
        farm_id: str,
        plot_id: str,
        geometry_hash: str,
        namespace: str = "default",
        *,
        lock_ttl_seconds: Optional[float] = None,
        now_utc: Optional[datetime] = None,
        ledger: Optional[Any] = None,
    ) -> Iterator[PlotLeaseHandle]:
        """Acquire a fenced, renewable SQLite-WAL + lockfile plot lease with monotonic fencing_generation."""
        scope_hash = compute_plot_scope_hash(tenant_id, farm_id, plot_id, geometry_hash, namespace)
        lock_path = self._lock_file_path(scope_hash)
        eff_ttl = max(0.0, float(lock_ttl_seconds)) if lock_ttl_seconds is not None else self.lock_ttl_seconds
        now_dt = _utc_now(now_utc)
        now_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(seconds=eff_ttl)).isoformat()
        owner_token = uuid.uuid4().hex
        anchor_mono = time.monotonic()

        stale_recovered = False
        fencing_gen = 1

        with self._STALE_LOCK_GUARD:
            with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
                _ensure_scheduler_schema(conn)
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    existing_row = conn.execute(
                        "SELECT * FROM plot_leases WHERE scope_hash = ?",
                        (scope_hash,),
                    ).fetchone()
                    prev_gen = 0
                    prev_row_owner: Optional[str] = None
                    if existing_row is not None:
                        prev_gen = int(existing_row["fencing_generation"] or 0)
                        prev_row_owner = str(existing_row["owner_token"] or "")
                        exp_raw = str(existing_row["expires_at"] or "")
                        exp_dt = _parse_utc_iso(exp_raw)
                        if exp_dt is not None and exp_dt.astimezone(timezone.utc) > now_dt:
                            raise PlotCycleLockedError(
                                f"plot_scope_locked:{plot_id}:scope_hash={scope_hash[:12]}:"
                                f"pid={existing_row['worker_pid']}:fencing_generation={prev_gen}:"
                                f"expires_at={exp_raw}"
                            )
                        if exp_raw != _RELEASED_LEASE_EXPIRES_AT and exp_dt is not None and exp_dt.astimezone(timezone.utc) <= now_dt:
                            stale_recovered = True

                    # Also reconcile with any lockfile on disk (e.g. crashed process or external lockfile)
                    if lock_path.is_file():
                        file_meta = self._read_lock_metadata(lock_path) or {}
                        file_stale = self._is_lock_stale(lock_path, now_dt=now_dt, ttl_seconds=eff_ttl)
                        if file_stale or (
                            stale_recovered
                            and prev_row_owner is not None
                            and file_meta.get("owner_token") == prev_row_owner
                        ):
                            stale_recovered = True
                            with contextlib.suppress(OSError):
                                lock_path.unlink(missing_ok=True)
                        else:
                            raise PlotCycleLockedError(
                                f"plot_scope_locked:{plot_id}:scope_hash={scope_hash[:12]}:"
                                f"pid={file_meta.get('pid')}:acquired_at={file_meta.get('acquired_at')}"
                            )

                    max_cycle_row = conn.execute(
                        "SELECT COALESCE(MAX(fencing_generation), 0) AS max_gen FROM cycle_runs WHERE scope_hash = ?",
                        (scope_hash,),
                    ).fetchone()
                    prev_cycle_gen = int(max_cycle_row["max_gen"] or 0) if max_cycle_row is not None else 0
                    fencing_gen = max(prev_gen, prev_cycle_gen) + 1
                    conn.execute(
                        """
                        INSERT INTO plot_leases (
                            scope_hash, owner_token, fencing_generation,
                            acquired_at, heartbeat_at, expires_at, worker_pid, cycle_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                        ON CONFLICT(scope_hash) DO UPDATE SET
                            owner_token = excluded.owner_token,
                            fencing_generation = excluded.fencing_generation,
                            acquired_at = excluded.acquired_at,
                            heartbeat_at = excluded.heartbeat_at,
                            expires_at = excluded.expires_at,
                            worker_pid = excluded.worker_pid,
                            cycle_id = NULL
                        """,
                        (
                            scope_hash,
                            owner_token,
                            fencing_gen,
                            now_iso,
                            now_iso,
                            expires_iso,
                            os.getpid(),
                        ),
                    )
                    lock_payload: Dict[str, Any] = {
                        "scope_hash": scope_hash,
                        "tenant_id": str(tenant_id).strip(),
                        "farm_id": str(farm_id).strip(),
                        "plot_id": str(plot_id).strip(),
                        "geometry_hash": str(geometry_hash).strip(),
                        "namespace": str(namespace or "default").strip() or "default",
                        "pid": os.getpid(),
                        "thread_id": threading.get_ident(),
                        "owner_token": owner_token,
                        "fencing_generation": fencing_gen,
                        "acquired_at": now_iso,
                        "heartbeat_at": now_iso,
                        "expires_at": expires_iso,
                        "ttl_seconds": eff_ttl,
                        "stale_recovered": stale_recovered,
                        "cycle_id": None,
                    }
                    self._write_lockfile_atomic(lock_path, lock_payload)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

        handle = PlotLeaseHandle(
            scheduler=self,
            payload=lock_payload,
            lock_path=lock_path,
            clock_anchor_utc=now_utc,
            clock_anchor_mono=anchor_mono,
        )
        try:
            if ledger is not None and hasattr(ledger, "advance_fencing_watermark"):
                wm_kwargs: Dict[str, Any] = {
                    "plot_id": str(plot_id).strip(),
                    "tenant_id": str(tenant_id).strip(),
                    "farm_id": str(farm_id).strip(),
                    "geometry_hash": str(geometry_hash).strip(),
                    "fencing_generation": fencing_gen,
                }
                if self._callable_accepts_kwarg(ledger.advance_fencing_watermark, "namespace"):
                    wm_kwargs["namespace"] = str(namespace or "default").strip() or "default"
                ledger.advance_fencing_watermark(**wm_kwargs)
            yield handle
        finally:
            with contextlib.suppress(Exception):
                with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
                    _ensure_scheduler_schema(conn)
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        conn.execute(
                            """
                            UPDATE plot_leases
                            SET expires_at = ?, cycle_id = NULL
                            WHERE scope_hash = ? AND owner_token = ? AND fencing_generation = ?
                            """,
                            (_RELEASED_LEASE_EXPIRES_AT, scope_hash, owner_token, fencing_gen),
                        )
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
            current_meta = self._read_lock_metadata(lock_path)
            if current_meta is None or (
                current_meta.get("owner_token") == owner_token
                and int(current_meta.get("fencing_generation") or fencing_gen) == fencing_gen
            ):
                with contextlib.suppress(OSError):
                    lock_path.unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # Plot registration & schedule persistence
    # ------------------------------------------------------------------
    def register_plot(
        self,
        tenant_id: str,
        farm_id: str,
        plot_id: str,
        geometry_hash: str,
        namespace: str = "default",
        cadence_seconds: int = 21600,
        enabled: bool = True,
        *,
        next_due_at: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Register or update a 4-part plot scope for autonomous scheduled execution."""
        t_id = str(tenant_id or "").strip()
        f_id = str(farm_id or "").strip()
        p_id = str(plot_id or "").strip()
        g_hash = str(geometry_hash or "").strip()
        ns_raw = str(namespace or "default").strip() or "default"
        ns = "default" if ns_raw.lower() == "default" else ns_raw
        scope_hash = compute_plot_scope_hash(t_id, f_id, p_id, g_hash, ns)
        cadence_s = max(60, int(cadence_seconds))
        now_dt = _utc_now(now_utc)
        now_iso = now_dt.isoformat()
        due_iso = str(next_due_at).strip() if next_due_at else now_iso
        meta_json = _canonical_json(dict(metadata or {}))

        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT * FROM registered_plots WHERE scope_hash = ?",
                    (scope_hash,),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO registered_plots (
                            scope_hash, tenant_id, farm_id, plot_id, geometry_hash, namespace,
                            cadence_seconds, enabled, next_due_at, registered_at, updated_at, metadata_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            scope_hash,
                            t_id,
                            f_id,
                            p_id,
                            g_hash,
                            ns,
                            cadence_s,
                            1 if enabled else 0,
                            due_iso,
                            now_iso,
                            now_iso,
                            meta_json,
                        ),
                    )
                else:
                    eff_due = str(next_due_at).strip() if next_due_at else existing["next_due_at"]
                    eff_meta = meta_json if metadata is not None else existing["metadata_json"]
                    conn.execute(
                        """
                        UPDATE registered_plots
                        SET cadence_seconds = ?, enabled = ?, next_due_at = ?, updated_at = ?, metadata_json = ?
                        WHERE scope_hash = ?
                        """,
                        (cadence_s, 1 if enabled else 0, eff_due, now_iso, eff_meta, scope_hash),
                    )
                row = conn.execute(
                    "SELECT * FROM registered_plots WHERE scope_hash = ?",
                    (scope_hash,),
                ).fetchone()
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        return self._row_to_plot_dict(row)

    @staticmethod
    def _row_to_plot_dict(row: sqlite3.Row) -> Dict[str, Any]:
        meta: Dict[str, Any] = {}
        with contextlib.suppress(Exception):
            parsed = json.loads(row["metadata_json"] or "{}")
            if isinstance(parsed, dict):
                meta = parsed
        return {
            "scope_hash": row["scope_hash"],
            "tenant_id": row["tenant_id"],
            "farm_id": row["farm_id"],
            "plot_id": row["plot_id"],
            "geometry_hash": row["geometry_hash"],
            "namespace": row["namespace"],
            "cadence_seconds": int(row["cadence_seconds"]),
            "enabled": bool(row["enabled"]),
            "next_due_at": row["next_due_at"],
            "last_cycle_id": row["last_cycle_id"],
            "last_status": row["last_status"],
            "consecutive_failures": int(row["consecutive_failures"] or 0),
            "last_error": row["last_error"],
            "registered_at": row["registered_at"],
            "updated_at": row["updated_at"],
            "metadata": meta,
        }

    @staticmethod
    def _row_to_cycle_dict(row: sqlite3.Row) -> Dict[str, Any]:
        receipt: Optional[Dict[str, Any]] = None
        if row["receipt_json"]:
            with contextlib.suppress(Exception):
                parsed = json.loads(row["receipt_json"])
                if isinstance(parsed, dict):
                    receipt = parsed
        fencing_gen = 0
        with contextlib.suppress(KeyError, IndexError, TypeError, ValueError):
            fencing_gen = int(row["fencing_generation"] or 0)
        return {
            "cycle_id": row["cycle_id"],
            "scope_hash": row["scope_hash"],
            "tenant_id": row["tenant_id"],
            "farm_id": row["farm_id"],
            "plot_id": row["plot_id"],
            "geometry_hash": row["geometry_hash"],
            "namespace": row["namespace"],
            "status": row["status"],
            "last_completed_stage": row["last_completed_stage"],
            "started_at": row["started_at"],
            "updated_at": row["updated_at"],
            "finished_at": row["finished_at"],
            "next_due_at": row["next_due_at"],
            "consecutive_failures": int(row["consecutive_failures"] or 0),
            "error_message": row["error_message"],
            "worker_pid": row["worker_pid"],
            "fencing_generation": fencing_gen,
            "receipt": receipt,
        }

    # ------------------------------------------------------------------
    # Persistent validation observation history & learning lineage (V41-P1-02)
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_validation_pairs(learning_proposal: Mapping[str, Any]) -> List[Tuple[str, str]]:
        """Extract canonical (observation_id, channel) tuples from a learning proposal receipt."""
        raw_items = (
            learning_proposal.get("validation_observation_keys")
            or learning_proposal.get("validation_observation_ids")
            or []
        )
        pairs: List[Tuple[str, str]] = []
        seen: set[Tuple[str, str]] = set()
        for item in raw_items:
            if isinstance(item, Mapping):
                obs_id = str(item.get("observation_id") or item.get("obs_id") or "").strip()
                ch = str(item.get("channel") or "*").strip().lower() or "*"
            else:
                txt = str(item or "").strip()
                if not txt:
                    continue
                if "::" in txt:
                    obs_part, ch_part = txt.split("::", 1)
                    obs_id = obs_part.strip()
                    ch = ch_part.strip().lower() or "*"
                else:
                    obs_id = txt
                    ch = "*"
            if not obs_id:
                continue
            pair = (obs_id, ch)
            if pair not in seen:
                seen.add(pair)
                pairs.append(pair)
        return pairs

    def _persist_learning_proposal_unlocked(
        self,
        conn: sqlite3.Connection,
        *,
        scope_hash: str,
        cycle_id: str,
        learning_proposal: Mapping[str, Any],
        now_iso: str,
    ) -> Dict[str, Any]:
        prop_dict = (
            learning_proposal.to_dict()
            if hasattr(learning_proposal, "to_dict")
            else dict(learning_proposal)
        )
        proposal_id = str(prop_dict.get("proposal_id") or "").strip()
        manifest_hash = str(prop_dict.get("dataset_manifest_hash") or "").strip() or None
        lineage_recorded = False
        if proposal_id:
            conn.execute(
                """
                INSERT OR REPLACE INTO learning_candidate_lineage (
                    proposal_id, scope_hash, cycle_id, status, execution_mode,
                    dataset_manifest_hash, previous_parameter_hash, candidate_parameter_hash,
                    created_at, receipt_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    proposal_id,
                    scope_hash,
                    cycle_id,
                    str(prop_dict.get("status") or "UNKNOWN"),
                    str(prop_dict.get("execution_mode") or "") or None,
                    manifest_hash,
                    str(prop_dict.get("previous_parameter_hash") or "") or None,
                    str(prop_dict.get("candidate_parameter_hash") or "") or None,
                    str(prop_dict.get("created_at") or now_iso),
                    _canonical_json(prop_dict),
                ),
            )
            lineage_recorded = True

        val_pairs = self._extract_validation_pairs(prop_dict)
        consumed_inserted = 0
        for obs_id, channel in val_pairs:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO learning_validation_consumption (
                    scope_hash, observation_id, channel, cycle_id, dataset_manifest_hash, consumed_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (scope_hash, obs_id, channel, cycle_id, manifest_hash, now_iso),
            )
            if cur.rowcount == 1:
                consumed_inserted += 1

        return {
            "proposal_id": proposal_id or None,
            "lineage_recorded": lineage_recorded,
            "validation_observations_seen": len(val_pairs),
            "validation_observations_newly_consumed": consumed_inserted,
        }

    def get_consumed_validation_obs_ids(self, scope_hash: str) -> List[str]:
        """Return persisted validation observation IDs/keys already consumed for this plot scope."""
        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            rows = conn.execute(
                """
                SELECT observation_id, channel
                FROM learning_validation_consumption
                WHERE scope_hash = ?
                ORDER BY consumed_at ASC, observation_id ASC, channel ASC
                """,
                (str(scope_hash),),
            ).fetchall()

        out: List[str] = []
        for row in rows:
            obs_id = str(row["observation_id"] or "").strip()
            ch = str(row["channel"] or "").strip()
            if not obs_id:
                continue
            if ch and ch != "*":
                out.append(f"{obs_id}::{ch}")
            else:
                out.append(obs_id)
        return out

    def record_learning_proposal_and_consumption(
        self,
        *,
        scope_hash: str,
        cycle_id: str,
        learning_proposal: Mapping[str, Any],
        lease: Optional[PlotLeaseHandle] = None,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Atomically persist learning candidate lineage & validation observation consumption (fenced if lease supplied)."""
        now_dt = lease._effective_now(now_utc) if lease is not None else _utc_now(now_utc)
        now_iso = now_dt.isoformat()
        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if lease is not None:
                    self._verify_lease_row_unlocked(conn, lease, now_dt=now_dt)
                res = self._persist_learning_proposal_unlocked(
                    conn,
                    scope_hash=str(scope_hash),
                    cycle_id=str(cycle_id),
                    learning_proposal=learning_proposal,
                    now_iso=now_iso,
                )
                conn.commit()
                return res
            except Exception:
                conn.rollback()
                raise

    def get_learning_lineage(
        self,
        scope_hash: Optional[str] = None,
        *,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Return persisted learning candidate proposal lineage rows ordered newest-first."""
        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            if scope_hash is not None and str(scope_hash).strip():
                rows = conn.execute(
                    """
                    SELECT * FROM learning_candidate_lineage
                    WHERE scope_hash = ?
                    ORDER BY created_at DESC, proposal_id DESC
                    LIMIT ?
                    """,
                    (str(scope_hash).strip(), max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM learning_candidate_lineage
                    ORDER BY created_at DESC, proposal_id DESC
                    LIMIT ?
                    """,
                    (max(1, int(limit)),),
                ).fetchall()

        results: List[Dict[str, Any]] = []
        for row in rows:
            receipt: Optional[Dict[str, Any]] = None
            with contextlib.suppress(Exception):
                parsed = json.loads(row["receipt_json"] or "{}")
                if isinstance(parsed, dict):
                    receipt = parsed
            results.append({
                "proposal_id": row["proposal_id"],
                "scope_hash": row["scope_hash"],
                "cycle_id": row["cycle_id"],
                "status": row["status"],
                "execution_mode": row["execution_mode"],
                "dataset_manifest_hash": row["dataset_manifest_hash"],
                "previous_parameter_hash": row["previous_parameter_hash"],
                "candidate_parameter_hash": row["candidate_parameter_hash"],
                "created_at": row["created_at"],
                "receipt": receipt,
            })
        return results

    # ------------------------------------------------------------------
    # Persistent event & hypothesis revision history (V4.3-G)
    # ------------------------------------------------------------------
    @staticmethod
    def _coerce_float_or_none(val: Any) -> Optional[float]:
        if val is None or isinstance(val, bool):
            return None
        try:
            f = float(val)
            return f if f == f and abs(f) != float("inf") else None
        except (TypeError, ValueError):
            return None

    def _persist_event_hypothesis_revisions_unlocked(
        self,
        conn: sqlite3.Connection,
        *,
        scope_hash: str,
        cycle_id: str,
        intervention_report: Mapping[str, Any],
        now_iso: str,
    ) -> Dict[str, Any]:
        raw_lifecycles = intervention_report.get("structured_event_lifecycles")
        if not isinstance(raw_lifecycles, list):
            raw_lifecycles = list(raw_lifecycles) if isinstance(raw_lifecycles, tuple) else []

        recorded_keys: List[str] = []
        idempotent_skipped = 0
        default_cutoff = _norm_cutoff_iso(
            str(
                intervention_report.get("effective_cutoff")
                or intervention_report.get("knowledge_cutoff_K")
                or now_iso
            ).strip()
            or now_iso
        )
        report_k_cutoff = _norm_cutoff_iso(str(intervention_report.get("knowledge_cutoff_K") or "").strip())

        for idx, lc in enumerate(raw_lifecycles):
            if not isinstance(lc, Mapping):
                continue
            lc_dict = dict(lc)
            s1 = lc_dict.get("stage_1_physical_change") if isinstance(lc_dict.get("stage_1_physical_change"), Mapping) else {}
            s2 = lc_dict.get("stage_2_competing_hypotheses") if isinstance(lc_dict.get("stage_2_competing_hypotheses"), (list, tuple)) else ()
            s5 = lc_dict.get("stage_5_hypothesis_revision") if isinstance(lc_dict.get("stage_5_hypothesis_revision"), Mapping) else {}
            s6 = lc_dict.get("stage_6_transferable_learning_signals") if isinstance(lc_dict.get("stage_6_transferable_learning_signals"), Mapping) else {}

            event_type = str(lc_dict.get("event_type") or s6.get("event_type") or "").strip() or None
            event_ts = str(s1.get("timestamp") or s6.get("timestamp") or lc_dict.get("detected_at") or "").strip()
            event_key = str(
                lc_dict.get("event_key")
                or lc_dict.get("event_id")
                or s6.get("event_id")
                or (f"{event_type or 'event'}:{event_ts}" if event_ts else f"event_{idx}")
            ).strip()
            if not event_key:
                continue

            as_of_cutoff = _norm_cutoff_iso(
                str(
                    s5.get("as_of_cutoff")
                    or s6.get("as_of_cutoff")
                    or lc_dict.get("as_of_cutoff")
                    or default_cutoff
                ).strip()
                or default_cutoff
            )
            knowledge_cutoff_at = _norm_cutoff_iso(
                str(
                    s5.get("knowledge_cutoff_at")
                    or s6.get("knowledge_cutoff_at")
                    or lc_dict.get("knowledge_cutoff_at")
                    or report_k_cutoff
                    or as_of_cutoff
                ).strip()
                or as_of_cutoff
            )

            epistemic_cls = str(
                lc_dict.get("epistemic_classification")
                or lc_dict.get("event_category")
                or s6.get("event_category")
                or ""
            ).strip() or None

            prior_top_hyp: Optional[str] = None
            prior_conf: Optional[float] = None
            prior_list = s2 if s2 else (
                s5.get("prior_hypotheses") if isinstance(s5.get("prior_hypotheses"), (list, tuple)) else ()
            )
            if prior_list and isinstance(prior_list[0], Mapping):
                prior_top_hyp = str(prior_list[0].get("hypothesis") or "").strip() or None
                prior_conf = self._coerce_float_or_none(prior_list[0].get("prior_plausibility"))
            if prior_top_hyp is None and lc_dict.get("prior_top_hypothesis"):
                prior_top_hyp = str(lc_dict.get("prior_top_hypothesis")).strip() or None
            if prior_conf is None:
                prior_conf = self._coerce_float_or_none(lc_dict.get("prior_confidence"))

            revised_top_hyp: Optional[str] = None
            revised_conf: Optional[float] = None
            rev_list = s5.get("revised_hypotheses") if isinstance(s5.get("revised_hypotheses"), (list, tuple)) else ()
            if rev_list and isinstance(rev_list[0], Mapping):
                revised_top_hyp = str(rev_list[0].get("hypothesis") or "").strip() or None
                revised_conf = self._coerce_float_or_none(rev_list[0].get("revised_plausibility"))
            if revised_top_hyp is None:
                revised_top_hyp = str(
                    s6.get("top_hypothesis") or lc_dict.get("revised_top_hypothesis") or ""
                ).strip() or None
            if revised_conf is None:
                revised_conf = self._coerce_float_or_none(
                    s6.get("revised_confidence")
                    if s6.get("revised_confidence") is not None
                    else lc_dict.get("revised_confidence")
                )

            rewrites_flag = 1 if bool(
                s5.get("rewrites_historical_knowledge", lc_dict.get("rewrites_historical_knowledge", False))
            ) else 0

            event_id_val = str(lc_dict.get("event_id") or s5.get("event_id") or s6.get("event_id") or "").strip() or None
            acq_time_val = (
                str(
                    lc_dict.get("acquisition_time")
                    or s5.get("acquisition_time")
                    or s6.get("acquisition_time")
                    or event_ts
                    or ""
                ).strip()
                or None
            )
            raw_obs_ids = (
                lc_dict.get("source_observation_ids")
                if lc_dict.get("source_observation_ids") is not None
                else (
                    s5.get("source_observation_ids")
                    if s5.get("source_observation_ids") is not None
                    else s6.get("source_observation_ids")
                )
            )
            source_obs_ids_val = (
                [str(x).strip() for x in raw_obs_ids if str(x).strip()]
                if isinstance(raw_obs_ids, (list, tuple))
                else []
            )
            spatial_support_val = (
                lc_dict.get("spatial_support")
                if lc_dict.get("spatial_support") is not None
                else (
                    lc_dict.get("spatial_support_signature")
                    if lc_dict.get("spatial_support_signature") is not None
                    else (
                        s5.get("spatial_support_signature")
                        if s5.get("spatial_support_signature") is not None
                        else s6.get("spatial_support_signature")
                    )
                )
            )
            raw_cyc_rev_idx = (
                s5.get("cycle_revision_index")
                if s5.get("cycle_revision_index") is not None
                else (
                    s6.get("cycle_revision_index")
                    if s6.get("cycle_revision_index") is not None
                    else lc_dict.get("cycle_revision_index")
                )
            )
            cycle_rev_idx_val = int(raw_cyc_rev_idx) if raw_cyc_rev_idx is not None else None
            raw_prior_cnt = (
                s5.get("prior_revision_count")
                if s5.get("prior_revision_count") is not None
                else (
                    s6.get("prior_revision_count")
                    if s6.get("prior_revision_count") is not None
                    else lc_dict.get("prior_revision_count")
                )
            )
            prior_rev_count_val = int(raw_prior_cnt) if raw_prior_cnt is not None else None

            def _build_compact_revision_json(eff_prev_sha: str) -> str:
                compact_obj: Dict[str, Any] = {
                    "event_key": event_key,
                    "event_id": event_id_val,
                    "event_type": event_type,
                    "epistemic_classification": epistemic_cls,
                    "as_of_cutoff": as_of_cutoff,
                    "knowledge_cutoff_at": knowledge_cutoff_at,
                    "acquisition_time": acq_time_val,
                    "source_observation_ids": source_obs_ids_val,
                    "spatial_support": spatial_support_val,
                    "prior_top_hypothesis": prior_top_hyp,
                    "revised_top_hypothesis": revised_top_hyp,
                    "top_hypothesis": revised_top_hyp,
                    "prior_confidence": prior_conf,
                    "revised_confidence": revised_conf,
                    "cycle_revision_index": cycle_rev_idx_val,
                    "prior_revision_count": prior_rev_count_val,
                    "previous_cycle_top_hypothesis": (
                        s5.get("previous_cycle_top_hypothesis")
                        if s5.get("previous_cycle_top_hypothesis") is not None
                        else lc_dict.get("previous_cycle_top_hypothesis")
                    ),
                    "previous_cycle_confidence": self._coerce_float_or_none(
                        s5.get("previous_cycle_confidence")
                        if s5.get("previous_cycle_confidence") is not None
                        else lc_dict.get("previous_cycle_confidence")
                    ),
                    "confidence_delta_since_prior_cycle": self._coerce_float_or_none(
                        s5.get("confidence_delta_since_prior_cycle")
                        if s5.get("confidence_delta_since_prior_cycle") is not None
                        else lc_dict.get("confidence_delta_since_prior_cycle")
                    ),
                    "prev_revision_sha256": eff_prev_sha,
                    "rewrites_historical_knowledge": bool(rewrites_flag),
                }
                return _canonical_json(compact_obj)

            existing = conn.execute(
                """
                SELECT * FROM event_hypothesis_revisions
                WHERE scope_hash = ? AND event_key = ? AND cycle_id = ?
                LIMIT 1
                """,
                (scope_hash, event_key, cycle_id),
            ).fetchone()
            if existing is not None:
                existing_prev_sha = str(existing["prev_revision_sha256"] or _EVENT_HISTORY_GENESIS_HASH)
                existing_rev_sha = str(existing["revision_sha256"] or "").strip()
                canon_revision_json = _build_compact_revision_json(existing_prev_sha)
                if existing_rev_sha:
                    candidate_sha = _compute_event_revision_sha256(
                        scope_hash=scope_hash,
                        event_key=event_key,
                        cycle_id=cycle_id,
                        as_of_cutoff=as_of_cutoff,
                        knowledge_cutoff_at=knowledge_cutoff_at,
                        event_type=event_type,
                        epistemic_classification=epistemic_cls,
                        prior_top_hypothesis=prior_top_hyp,
                        revised_top_hypothesis=revised_top_hyp,
                        prior_confidence=prior_conf,
                        revised_confidence=revised_conf,
                        rewrites_historical_knowledge=bool(rewrites_flag),
                        revision_json=canon_revision_json,
                        prev_revision_sha256=existing_prev_sha,
                    )
                    is_identical = existing_rev_sha == candidate_sha
                else:
                    is_identical = (
                        str(existing["revision_json"] or "") == canon_revision_json
                        and _norm_cutoff_iso(str(existing["as_of_cutoff"] or "")) == as_of_cutoff
                        and existing["event_type"] == event_type
                        and existing["epistemic_classification"] == epistemic_cls
                        and existing["prior_top_hypothesis"] == prior_top_hyp
                        and existing["revised_top_hypothesis"] == revised_top_hyp
                        and existing["prior_confidence"] == prior_conf
                        and existing["revised_confidence"] == revised_conf
                        and bool(existing["rewrites_historical_knowledge"]) == bool(rewrites_flag)
                    )
                if is_identical:
                    idempotent_skipped += 1
                    continue
                raise EventHistoryImmutabilityError(
                    f"immutable_event_hypothesis_revision_conflict:"
                    f"scope={scope_hash}:event_key={event_key}:cycle_id={cycle_id}"
                )

            prev_row = conn.execute(
                """
                SELECT revision_sha256 FROM event_hypothesis_revisions
                WHERE scope_hash = ? AND event_key = ?
                ORDER BY rowid DESC
                LIMIT 1
                """,
                (scope_hash, event_key),
            ).fetchone()
            prev_rev_sha = (
                str(prev_row["revision_sha256"])
                if prev_row is not None and prev_row["revision_sha256"]
                else _EVENT_HISTORY_GENESIS_HASH
            )
            canon_revision_json = _build_compact_revision_json(prev_rev_sha)
            rev_sha = _compute_event_revision_sha256(
                scope_hash=scope_hash,
                event_key=event_key,
                cycle_id=cycle_id,
                as_of_cutoff=as_of_cutoff,
                knowledge_cutoff_at=knowledge_cutoff_at,
                event_type=event_type,
                epistemic_classification=epistemic_cls,
                prior_top_hypothesis=prior_top_hyp,
                revised_top_hypothesis=revised_top_hyp,
                prior_confidence=prior_conf,
                revised_confidence=revised_conf,
                rewrites_historical_knowledge=bool(rewrites_flag),
                revision_json=canon_revision_json,
                prev_revision_sha256=prev_rev_sha,
            )

            conn.execute(
                """
                INSERT INTO event_hypothesis_revisions (
                    scope_hash, event_key, cycle_id, as_of_cutoff, event_type,
                    epistemic_classification, prior_top_hypothesis, revised_top_hypothesis,
                    prior_confidence, revised_confidence, rewrites_historical_knowledge,
                    recorded_at, revision_json, revision_sha256, prev_revision_sha256, knowledge_cutoff_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scope_hash,
                    event_key,
                    cycle_id,
                    as_of_cutoff,
                    event_type,
                    epistemic_cls,
                    prior_top_hyp,
                    revised_top_hyp,
                    prior_conf,
                    revised_conf,
                    rewrites_flag,
                    now_iso,
                    canon_revision_json,
                    rev_sha,
                    prev_rev_sha,
                    knowledge_cutoff_at,
                ),
            )
            recorded_keys.append(event_key)

        return {
            "scope_hash": scope_hash,
            "cycle_id": cycle_id,
            "revisions_recorded": len(recorded_keys),
            "idempotent_skipped": idempotent_skipped,
            "event_keys": recorded_keys,
        }

    def get_event_hypothesis_history(
        self,
        scope_hash: str,
        *,
        event_key: Optional[str] = None,
        as_of_knowledge_cutoff: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        """Return persisted append-only event/hypothesis revision history for a plot scope (V4.3-G / V43-P2-01)."""
        clean_scope = str(scope_hash).strip()
        eff_cutoff_iso: Optional[str] = None
        eff_cutoff_dt: Optional[datetime] = None
        if as_of_knowledge_cutoff is not None and str(as_of_knowledge_cutoff).strip() != "":
            eff_cutoff_iso = _norm_cutoff_iso(str(as_of_knowledge_cutoff))
            parsed_c = _parse_utc_iso(eff_cutoff_iso)
            eff_cutoff_dt = parsed_c.astimezone(timezone.utc) if parsed_c is not None else None

        where_parts = ["scope_hash = ?"]
        params: List[Any] = [clean_scope]
        if event_key is not None and str(event_key).strip():
            where_parts.append("event_key = ?")
            params.append(str(event_key).strip())
        if eff_cutoff_iso is not None:
            where_parts.append("COALESCE(NULLIF(knowledge_cutoff_at, ''), as_of_cutoff) <= ?")
            params.append(eff_cutoff_iso)

        order_sql = (
            "recorded_at ASC, as_of_cutoff ASC, cycle_id ASC"
            if (event_key is not None and str(event_key).strip())
            else "recorded_at ASC, as_of_cutoff ASC, event_key ASC, cycle_id ASC"
        )
        params.append(max(1, int(limit)))

        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            rows = conn.execute(
                f"""
                SELECT * FROM event_hypothesis_revisions
                WHERE {" AND ".join(where_parts)}
                ORDER BY {order_sql}
                LIMIT ?
                """,
                params,
            ).fetchall()

        results: List[Dict[str, Any]] = []
        for row in rows:
            row_cutoff_raw = str(row["knowledge_cutoff_at"] or row["as_of_cutoff"] or "").strip()
            if eff_cutoff_dt is not None and row_cutoff_raw:
                row_cutoff_dt = _parse_utc_iso(row_cutoff_raw)
                if row_cutoff_dt is not None and row_cutoff_dt.astimezone(timezone.utc) > eff_cutoff_dt:
                    continue
            revision_obj: Optional[Dict[str, Any]] = None
            with contextlib.suppress(Exception):
                parsed = json.loads(row["revision_json"] or "{}")
                if isinstance(parsed, dict):
                    revision_obj = parsed
            results.append({
                "scope_hash": row["scope_hash"],
                "event_key": row["event_key"],
                "cycle_id": row["cycle_id"],
                "as_of_cutoff": row["as_of_cutoff"],
                "knowledge_cutoff_at": row["knowledge_cutoff_at"] or row["as_of_cutoff"],
                "event_type": row["event_type"],
                "epistemic_classification": row["epistemic_classification"],
                "prior_top_hypothesis": row["prior_top_hypothesis"],
                "revised_top_hypothesis": row["revised_top_hypothesis"],
                "prior_confidence": row["prior_confidence"],
                "revised_confidence": row["revised_confidence"],
                "rewrites_historical_knowledge": bool(row["rewrites_historical_knowledge"]),
                "recorded_at": row["recorded_at"],
                "revision_sha256": row["revision_sha256"],
                "prev_revision_sha256": row["prev_revision_sha256"],
                "revision": revision_obj,
            })
        return results

    def verify_event_history_chain(
        self,
        scope_hash: str,
        *,
        raise_on_error: bool = False,
    ) -> Dict[str, Any]:
        """Validate prev_revision_sha256 linking and revision_sha256 integrity across persisted rows for a scope."""
        clean_scope = str(scope_hash).strip()
        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            rows = conn.execute(
                """
                SELECT rowid, * FROM event_hypothesis_revisions
                WHERE scope_hash = ?
                ORDER BY rowid ASC
                """,
                (clean_scope,),
            ).fetchall()

        errors: List[str] = []
        expected_prev_by_key: Dict[str, str] = {}
        for idx, row in enumerate(rows):
            ev_key = str(row["event_key"] or "")
            cyc_id = str(row["cycle_id"] or "")
            stored_sha = str(row["revision_sha256"] or "").strip()
            stored_prev = str(row["prev_revision_sha256"] or "").strip()
            expected_prev = expected_prev_by_key.get(ev_key, _EVENT_HISTORY_GENESIS_HASH)

            if not stored_sha or not stored_prev:
                errors.append(
                    f"missing_revision_hash:idx={idx}:event_key={ev_key}:cycle_id={cyc_id}"
                )
                continue
            if stored_prev != expected_prev:
                errors.append(
                    f"prev_revision_sha256_mismatch:idx={idx}:event_key={ev_key}:cycle_id={cyc_id}:"
                    f"stored={stored_prev}!=expected={expected_prev}"
                )
            k_cutoff = str(row["knowledge_cutoff_at"] or row["as_of_cutoff"] or "")
            expected_sha = _compute_event_revision_sha256(
                scope_hash=str(row["scope_hash"]),
                event_key=ev_key,
                cycle_id=cyc_id,
                as_of_cutoff=str(row["as_of_cutoff"]),
                knowledge_cutoff_at=k_cutoff,
                event_type=row["event_type"],
                epistemic_classification=row["epistemic_classification"],
                prior_top_hypothesis=row["prior_top_hypothesis"],
                revised_top_hypothesis=row["revised_top_hypothesis"],
                prior_confidence=row["prior_confidence"],
                revised_confidence=row["revised_confidence"],
                rewrites_historical_knowledge=bool(row["rewrites_historical_knowledge"]),
                revision_json=str(row["revision_json"] or ""),
                prev_revision_sha256=stored_prev,
            )
            if stored_sha != expected_sha:
                errors.append(
                    f"revision_sha256_mismatch:idx={idx}:event_key={ev_key}:cycle_id={cyc_id}:"
                    f"stored={stored_sha}!=expected={expected_sha}"
                )
            expected_prev_by_key[ev_key] = stored_sha

        if raise_on_error and errors:
            raise EventHistoryImmutabilityError("; ".join(errors[:5]))

        return {
            "scope_hash": clean_scope,
            "chain_valid": len(errors) == 0,
            "valid": len(errors) == 0,
            "revision_count": len(rows),
            "event_key_count": len(expected_prev_by_key),
            "head_hashes_by_event_key": expected_prev_by_key,
            "errors": errors,
        }

    def record_event_hypothesis_revisions(
        self,
        *,
        scope_hash: str,
        cycle_id: str,
        intervention_report: Mapping[str, Any],
        lease: Optional[PlotLeaseHandle] = None,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Atomically persist structured event/hypothesis revisions (fenced inside BEGIN IMMEDIATE if lease supplied)."""
        now_dt = lease._effective_now(now_utc) if lease is not None else _utc_now(now_utc)
        now_iso = now_dt.isoformat()
        if lease is not None:
            lease.assert_lease_valid(now_utc=now_dt)
        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if lease is not None:
                    self._verify_lease_row_unlocked(conn, lease, now_dt=now_dt)
                res = self._persist_event_hypothesis_revisions_unlocked(
                    conn,
                    scope_hash=str(scope_hash),
                    cycle_id=str(cycle_id),
                    intervention_report=intervention_report,
                    now_iso=now_iso,
                )
                conn.commit()
                return res
            except Exception:
                conn.rollback()
                raise

    # ------------------------------------------------------------------
    # Crash recovery for interrupted RUNNING rows
    # ------------------------------------------------------------------
    def recover_interrupted_cycles(
        self,
        *,
        now_utc: Optional[datetime] = None,
        stale_after_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Mark stale RUNNING cycle rows as INTERRUPTED and schedule immediate idempotent resume."""
        now_dt = _utc_now(now_utc)
        now_iso = now_dt.isoformat()
        eff_ttl = max(0.0, float(stale_after_seconds)) if stale_after_seconds is not None else self.lock_ttl_seconds
        recovered: List[Dict[str, Any]] = []

        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                running_rows = conn.execute(
                    "SELECT * FROM cycle_runs WHERE status = 'RUNNING' ORDER BY started_at ASC"
                ).fetchall()
                for row in running_rows:
                    scope_hash = str(row["scope_hash"])
                    lock_path = self._lock_file_path(scope_hash)
                    lock_exists = lock_path.is_file()
                    lock_stale = self._is_lock_stale(lock_path, now_dt=now_dt, ttl_seconds=eff_ttl)

                    lease_row = conn.execute(
                        "SELECT * FROM plot_leases WHERE scope_hash = ?",
                        (scope_hash,),
                    ).fetchone()
                    lease_active = False
                    if lease_row is not None:
                        exp_dt = _parse_utc_iso(str(lease_row["expires_at"] or ""))
                        if exp_dt is not None and exp_dt.astimezone(timezone.utc) > now_dt:
                            lease_active = True

                    # A renewed, unexpired lease is actively owned — NEVER interrupt it!
                    if lease_active:
                        continue

                    upd_dt = _parse_utc_iso(str(row["updated_at"] or row["started_at"] or ""))
                    row_age_s = (
                        (now_dt - upd_dt.astimezone(timezone.utc)).total_seconds()
                        if upd_dt is not None
                        else eff_ttl + 1.0
                    )
                    should_recover = (not lock_exists) or lock_stale or (
                        stale_after_seconds is not None and row_age_s >= eff_ttl
                    )
                    if not should_recover:
                        continue

                    if lock_exists and (lock_stale or (stale_after_seconds is not None and row_age_s >= eff_ttl)):
                        with contextlib.suppress(OSError):
                            lock_path.unlink(missing_ok=True)
                    if lease_row is not None:
                        conn.execute(
                            "UPDATE plot_leases SET expires_at = ?, cycle_id = NULL WHERE scope_hash = ?",
                            (_RELEASED_LEASE_EXPIRES_AT, scope_hash),
                        )

                    err_msg = "interrupted_cycle_recovered_for_idempotent_resume"
                    conn.execute(
                        """
                        UPDATE cycle_runs
                        SET status = 'INTERRUPTED',
                            updated_at = ?,
                            finished_at = ?,
                            next_due_at = ?,
                            error_message = ?
                        WHERE cycle_id = ?
                        """,
                        (now_iso, now_iso, now_iso, err_msg, row["cycle_id"]),
                    )
                    conn.execute(
                        """
                        UPDATE registered_plots
                        SET last_cycle_id = ?,
                            last_status = 'INTERRUPTED',
                            last_error = ?,
                            next_due_at = ?,
                            updated_at = ?
                        WHERE scope_hash = ?
                        """,
                        (row["cycle_id"], err_msg, now_iso, now_iso, scope_hash),
                    )
                    recovered.append({
                        "cycle_id": row["cycle_id"],
                        "scope_hash": scope_hash,
                        "tenant_id": row["tenant_id"],
                        "farm_id": row["farm_id"],
                        "plot_id": row["plot_id"],
                        "geometry_hash": row["geometry_hash"],
                        "namespace": row["namespace"],
                        "last_completed_stage": row["last_completed_stage"],
                        "recovered_at": now_iso,
                    })
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        return {
            "recovered_count": len(recovered),
            "recovered_cycles": recovered,
            "recovered_at": now_iso,
        }

    # ------------------------------------------------------------------
    # Managed cycle execution with fencing, heartbeat renewal & stage checkpoints
    # ------------------------------------------------------------------
    def _update_cycle_stage(
        self,
        cycle_id: str,
        stage: str,
        *,
        now_iso: Optional[str] = None,
        lease: Optional[PlotLeaseHandle] = None,
        now_utc: Optional[datetime] = None,
    ) -> None:
        now_dt = lease._effective_now(now_utc) if lease is not None else _utc_now(now_utc)
        eff_iso = str(now_iso) if now_iso else now_dt.isoformat()
        if lease is not None:
            lease.assert_lease_valid(now_utc=now_dt)

        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if lease is not None:
                    self._verify_lease_row_unlocked(conn, lease, now_dt=now_dt)
                    cur = conn.execute(
                        """
                        UPDATE cycle_runs
                        SET last_completed_stage = ?, updated_at = ?
                        WHERE cycle_id = ? AND fencing_generation = ?
                        """,
                        (stage, eff_iso, cycle_id, lease.fencing_generation),
                    )
                    if cur.rowcount != 1:
                        raise LeaseLostError(
                            f"cycle_stage_fencing_mismatch:cycle_id={cycle_id}:gen={lease.fencing_generation}"
                        )
                else:
                    conn.execute(
                        "UPDATE cycle_runs SET last_completed_stage = ?, updated_at = ? WHERE cycle_id = ?",
                        (stage, eff_iso, cycle_id),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    @staticmethod
    def _callable_accepts_kwarg(fn: Any, kwarg_name: str) -> bool:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        for param in sig.parameters.values():
            if param.kind == inspect.Parameter.VAR_KEYWORD:
                return True
            if param.name == kwarg_name and param.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            ):
                return True
        return False

    def run_plot_cycle_managed(
        self,
        lifecycle: Any,
        *,
        tenant_id: str,
        farm_id: str,
        plot_id: str,
        geometry_hash: str,
        namespace: str = "default",
        force: bool = False,
        now_utc: Optional[datetime] = None,
        lock_ttl_seconds: Optional[float] = None,
        raise_on_error: bool = False,
        run_cycle_kwargs: Optional[Mapping[str, Any]] = None,
        **extra_cycle_kwargs: Any,
    ) -> Dict[str, Any]:
        """Execute lifecycle.run_cycle under a renewable fenced lease with stage checkpointing & backoff."""
        t_id = str(tenant_id or "").strip()
        f_id = str(farm_id or "").strip()
        p_id = str(plot_id or "").strip()
        g_hash = str(geometry_hash or "").strip()
        ns_raw = str(namespace or "default").strip() or "default"
        ns = "default" if ns_raw.lower() == "default" else ns_raw
        scope_hash = compute_plot_scope_hash(t_id, f_id, p_id, g_hash, ns)
        now_dt = _utc_now(now_utc)
        eff_ttl = max(0.0, float(lock_ttl_seconds)) if lock_ttl_seconds is not None else self.lock_ttl_seconds

        # Ensure plot is registered in SQLite state store
        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            plot_row = conn.execute(
                "SELECT * FROM registered_plots WHERE scope_hash = ?",
                (scope_hash,),
            ).fetchone()
        if plot_row is None:
            plot_info = self.register_plot(
                t_id, f_id, p_id, g_hash, namespace=ns, now_utc=now_dt,
            )
        else:
            plot_info = self._row_to_plot_dict(plot_row)

        if not force:
            if not plot_info["enabled"]:
                return {
                    "status": "SKIPPED_DISABLED",
                    "skipped": True,
                    "scope_hash": scope_hash,
                    "plot_id": p_id,
                    "next_due_at": plot_info["next_due_at"],
                }
            due_raw = plot_info.get("next_due_at")
            if due_raw:
                due_dt = _parse_utc_iso(str(due_raw))
                if due_dt is not None and due_dt.astimezone(timezone.utc) > now_dt:
                    return {
                        "status": "SKIPPED_NOT_DUE",
                        "skipped": True,
                        "scope_hash": scope_hash,
                        "plot_id": p_id,
                        "next_due_at": due_dt.astimezone(timezone.utc).isoformat(),
                    }

        cadence_s = int(plot_info["cadence_seconds"])
        prev_failures = int(plot_info["consecutive_failures"])
        merged_kwargs: Dict[str, Any] = dict(run_cycle_kwargs or {})
        merged_kwargs.update(extra_cycle_kwargs)

        eff_ledger = (
            getattr(lifecycle, "ledger", None)
            or getattr(getattr(lifecycle, "scoring_pipeline", None), "ledger", None)
        )
        with self.acquire_plot_lock(
            t_id,
            f_id,
            p_id,
            g_hash,
            ns,
            lock_ttl_seconds=lock_ttl_seconds,
            now_utc=now_utc,
            ledger=eff_ledger,
        ) as lease:
            started_dt = _utc_now(now_utc)
            started_iso = started_dt.isoformat()
            sched_cycle_id = f"sched_{scope_hash[:10]}_{started_dt.strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6]}"
            fencing_gen = lease.fencing_generation
            lease.bind_cycle_id(sched_cycle_id, now_utc=lease._effective_now())

            with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
                _ensure_scheduler_schema(conn)
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    self._verify_lease_row_unlocked(conn, lease, now_dt=lease._effective_now())
                    conn.execute(
                        """
                        INSERT INTO cycle_runs (
                            cycle_id, scope_hash, tenant_id, farm_id, plot_id, geometry_hash, namespace,
                            status, last_completed_stage, started_at, updated_at, consecutive_failures,
                            worker_pid, fencing_generation
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'RUNNING', 'lock_acquired', ?, ?, ?, ?, ?)
                        """,
                        (
                            sched_cycle_id,
                            scope_hash,
                            t_id,
                            f_id,
                            p_id,
                            g_hash,
                            ns,
                            started_iso,
                            started_iso,
                            prev_failures,
                            os.getpid(),
                            fencing_gen,
                        ),
                    )
                    conn.execute(
                        """
                        UPDATE registered_plots
                        SET last_cycle_id = ?, last_status = 'RUNNING', updated_at = ?
                        WHERE scope_hash = ?
                        """,
                        (sched_cycle_id, started_iso, scope_hash),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

            # Inject stage_callback and persistent previously_used_validation_obs_ids when supported by signature
            user_stage_cb = merged_kwargs.get("stage_callback")
            recorded_stages: List[str] = []

            def _fenced_stage_callback(stage_name: str, stage_payload: Any = None) -> None:
                eff_now = lease._effective_now()
                self._update_cycle_stage(
                    sched_cycle_id,
                    str(stage_name),
                    now_iso=eff_now.isoformat(),
                    lease=lease,
                    now_utc=eff_now,
                )
                recorded_stages.append(str(stage_name))
                if callable(user_stage_cb):
                    try:
                        user_stage_cb(stage_name, stage_payload)
                    except TypeError:
                        user_stage_cb(stage_name)

            call_kwargs = dict(merged_kwargs)
            run_cycle_fn = getattr(lifecycle, "run_cycle")
            if self._callable_accepts_kwarg(run_cycle_fn, "stage_callback"):
                call_kwargs["stage_callback"] = _fenced_stage_callback
            else:
                call_kwargs.pop("stage_callback", None)

            if "previously_used_validation_obs_ids" not in call_kwargs and self._callable_accepts_kwarg(
                run_cycle_fn, "previously_used_validation_obs_ids"
            ):
                call_kwargs["previously_used_validation_obs_ids"] = self.get_consumed_validation_obs_ids(scope_hash)

            fencing_guard = lease.assert_lease_valid
            if "fencing_guard" not in call_kwargs and self._callable_accepts_kwarg(
                run_cycle_fn, "fencing_guard"
            ):
                call_kwargs["fencing_guard"] = fencing_guard
            if "fencing_generation" not in call_kwargs and self._callable_accepts_kwarg(
                run_cycle_fn, "fencing_generation"
            ):
                call_kwargs["fencing_generation"] = fencing_gen

            if "prior_event_history" not in call_kwargs and self._callable_accepts_kwarg(
                run_cycle_fn, "prior_event_history"
            ):
                call_kwargs["prior_event_history"] = self.get_event_hypothesis_history(scope_hash, limit=5000)

            # Background lease renewal heartbeat daemon while lifecycle.run_cycle executes
            hb_stop = threading.Event()
            hb_renewals = 0
            hb_lock = threading.Lock()
            hb_thread: Optional[threading.Thread] = None
            if eff_ttl > 0.0:
                hb_interval = max(0.05, min(eff_ttl / 3.0, 30.0))

                def _heartbeat_loop() -> None:
                    nonlocal hb_renewals
                    while not hb_stop.wait(hb_interval):
                        try:
                            lease.renew_lease()
                            with hb_lock:
                                hb_renewals += 1
                        except BaseException:
                            return

                hb_thread = threading.Thread(
                    target=_heartbeat_loop,
                    name=f"asmae-lease-hb-{scope_hash[:8]}",
                    daemon=True,
                )
                hb_thread.start()

            try:
                raw_receipt = lifecycle.run_cycle(
                    tenant_id=t_id,
                    farm_id=f_id,
                    plot_id=p_id,
                    geometry_hash=g_hash,
                    namespace=ns,
                    **call_kwargs,
                )
                receipt = raw_receipt.to_dict() if hasattr(raw_receipt, "to_dict") else dict(raw_receipt)
                commit_now_dt = lease._effective_now()
                lease.assert_lease_valid(now_utc=commit_now_dt)

                finished_dt = _utc_now(now_utc)
                finished_iso = finished_dt.isoformat()
                next_due_iso = (finished_dt + timedelta(seconds=cadence_s)).isoformat()
                stages_map = receipt.get("stages") if isinstance(receipt.get("stages"), Mapping) else {}
                last_stage = (
                    list(stages_map.keys())[-1]
                    if stages_map
                    else (recorded_stages[-1] if recorded_stages else "completed")
                )
                receipt_json = _canonical_json(receipt)

                learning_persist_meta: Optional[Dict[str, Any]] = None
                event_persist_meta: Optional[Dict[str, Any]] = None
                with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
                    _ensure_scheduler_schema(conn)
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        self._verify_lease_row_unlocked(conn, lease, now_dt=commit_now_dt)
                        cur = conn.execute(
                            """
                            UPDATE cycle_runs
                            SET status = 'COMPLETED',
                                last_completed_stage = ?,
                                updated_at = ?,
                                finished_at = ?,
                                next_due_at = ?,
                                consecutive_failures = 0,
                                error_message = NULL,
                                receipt_json = ?
                            WHERE cycle_id = ? AND fencing_generation = ?
                            """,
                            (
                                last_stage,
                                finished_iso,
                                finished_iso,
                                next_due_iso,
                                receipt_json,
                                sched_cycle_id,
                                fencing_gen,
                            ),
                        )
                        if cur.rowcount != 1:
                            raise LeaseLostError(
                                f"cycle_commit_fencing_mismatch:cycle_id={sched_cycle_id}:gen={fencing_gen}"
                            )
                        conn.execute(
                            """
                            UPDATE registered_plots
                            SET last_cycle_id = ?,
                                last_status = 'COMPLETED',
                                consecutive_failures = 0,
                                last_error = NULL,
                                next_due_at = ?,
                                updated_at = ?
                            WHERE scope_hash = ?
                            """,
                            (sched_cycle_id, next_due_iso, finished_iso, scope_hash),
                        )
                        lp_raw = receipt.get("learning_proposal")
                        if isinstance(lp_raw, Mapping) and (
                            lp_raw.get("proposal_id")
                            or lp_raw.get("validation_observation_ids")
                            or lp_raw.get("validation_observation_keys")
                        ):
                            learning_persist_meta = self._persist_learning_proposal_unlocked(
                                conn,
                                scope_hash=scope_hash,
                                cycle_id=sched_cycle_id,
                                learning_proposal=lp_raw,
                                now_iso=finished_iso,
                            )
                        ii_raw = receipt.get("intervention_intelligence")
                        if not isinstance(ii_raw, Mapping) and isinstance(stages_map, Mapping):
                            il_stage = stages_map.get("intelligence_and_learning")
                            if isinstance(il_stage, Mapping) and isinstance(
                                il_stage.get("intervention_intelligence"), Mapping
                            ):
                                ii_raw = il_stage.get("intervention_intelligence")
                        if isinstance(ii_raw, Mapping) and ii_raw.get("structured_event_lifecycles"):
                            event_persist_meta = self._persist_event_hypothesis_revisions_unlocked(
                                conn,
                                scope_hash=scope_hash,
                                cycle_id=sched_cycle_id,
                                intervention_report=ii_raw,
                                now_iso=finished_iso,
                            )
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise

                return {
                    "status": "COMPLETED",
                    "skipped": False,
                    "cycle_id": sched_cycle_id,
                    "scope_hash": scope_hash,
                    "plot_id": p_id,
                    "fencing_generation": fencing_gen,
                    "lease_renewals": hb_renewals,
                    "checkpointed_stages": list(recorded_stages),
                    "last_completed_stage": last_stage,
                    "started_at": started_iso,
                    "finished_at": finished_iso,
                    "next_due_at": next_due_iso,
                    "consecutive_failures": 0,
                    "lock_stale_recovered": bool(lease.get("stale_recovered")),
                    "learning_persistence": learning_persist_meta,
                    "event_hypothesis_persistence": event_persist_meta,
                    "receipt": receipt,
                }
            except (LeaseLostError, SharedLeaseLostError):
                # Worker lost its lease — NEVER mutate cycle_runs or registered_plots!
                raise
            except Exception as exc:
                failed_dt = _utc_now(now_utc)
                failed_iso = failed_dt.isoformat()
                new_failures = prev_failures + 1
                backoff_s = min(
                    self.max_backoff_seconds,
                    self.base_backoff_seconds * (2 ** (new_failures - 1)),
                )
                next_due_iso = (failed_dt + timedelta(seconds=backoff_s)).isoformat()
                err_msg = f"{type(exc).__name__}: {exc}"

                with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
                    _ensure_scheduler_schema(conn)
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        self._verify_lease_row_unlocked(conn, lease, now_dt=lease._effective_now())
                        conn.execute(
                            """
                            UPDATE cycle_runs
                            SET status = 'FAILED',
                                updated_at = ?,
                                finished_at = ?,
                                next_due_at = ?,
                                consecutive_failures = ?,
                                error_message = ?
                            WHERE cycle_id = ? AND fencing_generation = ?
                            """,
                            (failed_iso, failed_iso, next_due_iso, new_failures, err_msg, sched_cycle_id, fencing_gen),
                        )
                        conn.execute(
                            """
                            UPDATE registered_plots
                            SET last_cycle_id = ?,
                                last_status = 'FAILED',
                                consecutive_failures = ?,
                                last_error = ?,
                                next_due_at = ?,
                                updated_at = ?
                            WHERE scope_hash = ?
                            """,
                            (sched_cycle_id, new_failures, err_msg, next_due_iso, failed_iso, scope_hash),
                        )
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise

                if raise_on_error:
                    raise
                return {
                    "status": "FAILED",
                    "skipped": False,
                    "cycle_id": sched_cycle_id,
                    "scope_hash": scope_hash,
                    "plot_id": p_id,
                    "fencing_generation": fencing_gen,
                    "started_at": started_iso,
                    "finished_at": failed_iso,
                    "next_due_at": next_due_iso,
                    "consecutive_failures": new_failures,
                    "backoff_seconds": backoff_s,
                    "error_message": err_msg,
                }
            finally:
                hb_stop.set()
                if hb_thread is not None:
                    hb_thread.join(timeout=2.0)

    # ------------------------------------------------------------------
    # Unattended batch runner for all due & recovered plots
    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_lifecycle(lifecycle_factory: Any, plot_rec: Dict[str, Any]) -> Any:
        if not callable(lifecycle_factory):
            return lifecycle_factory
        try:
            sig = inspect.signature(lifecycle_factory)
            params = list(sig.parameters.values())
            if not params:
                return lifecycle_factory()
            return lifecycle_factory(plot_rec)
        except Exception:
            return lifecycle_factory(plot_rec)

    def run_due_plots(
        self,
        lifecycle_factory: Callable[..., Any],
        *,
        max_plots: Optional[int] = None,
        now_utc: Optional[datetime] = None,
        recover_interrupted: bool = True,
        run_cycle_kwargs_factory: Optional[Callable[[Dict[str, Any]], Mapping[str, Any]]] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run all enabled due plots (including recovered interrupted plots) unattended."""
        now_dt = _utc_now(now_utc)
        now_iso = now_dt.isoformat()

        recovery_report = (
            self.recover_interrupted_cycles(now_utc=now_dt)
            if recover_interrupted
            else {"recovered_count": 0, "recovered_cycles": [], "recovered_at": now_iso}
        )

        clean_tid = str(tenant_id or "").strip()
        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            if clean_tid:
                rows = conn.execute(
                    """
                    SELECT * FROM registered_plots
                    WHERE enabled = 1 AND tenant_id = ?
                    ORDER BY
                        CASE WHEN last_status = 'INTERRUPTED' THEN 0 ELSE 1 END ASC,
                        COALESCE(next_due_at, '') ASC,
                        registered_at ASC
                    """,
                    (clean_tid,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM registered_plots
                    WHERE enabled = 1
                    ORDER BY
                        CASE WHEN last_status = 'INTERRUPTED' THEN 0 ELSE 1 END ASC,
                        COALESCE(next_due_at, '') ASC,
                        registered_at ASC
                    """
                ).fetchall()

        due_plots: List[Dict[str, Any]] = []
        for r in rows:
            p_dict = self._row_to_plot_dict(r)
            due_raw = p_dict.get("next_due_at")
            if not due_raw:
                due_plots.append(p_dict)
            else:
                due_dt = _parse_utc_iso(str(due_raw))
                if due_dt is None or due_dt.astimezone(timezone.utc) <= now_dt:
                    due_plots.append(p_dict)

        if max_plots is not None and int(max_plots) >= 0:
            due_plots = due_plots[: int(max_plots)]

        results: List[Dict[str, Any]] = []
        completed_count = 0
        failed_count = 0
        locked_skipped_count = 0

        for plot_rec in due_plots:
            extra_kw = (
                dict(run_cycle_kwargs_factory(plot_rec) or {})
                if run_cycle_kwargs_factory is not None
                else {}
            )
            try:
                lifecycle_obj = self._resolve_lifecycle(lifecycle_factory, plot_rec)
                res = self.run_plot_cycle_managed(
                    lifecycle_obj,
                    tenant_id=plot_rec["tenant_id"],
                    farm_id=plot_rec["farm_id"],
                    plot_id=plot_rec["plot_id"],
                    geometry_hash=plot_rec["geometry_hash"],
                    namespace=plot_rec["namespace"],
                    force=True,
                    now_utc=now_utc,
                    run_cycle_kwargs=extra_kw,
                )
                if res.get("status") == "COMPLETED":
                    completed_count += 1
                elif res.get("status") == "FAILED":
                    failed_count += 1
                results.append(res)
            except (PlotCycleLockedError, LeaseLostError, SharedLeaseLostError) as exc:
                locked_skipped_count += 1
                results.append({
                    "status": "LOCKED_SKIPPED" if isinstance(exc, PlotCycleLockedError) else "LEASE_LOST",
                    "skipped": True,
                    "scope_hash": plot_rec["scope_hash"],
                    "plot_id": plot_rec["plot_id"],
                    "error_message": str(exc),
                })

        return {
            "contract_version": SCHEDULER_CONTRACT_VERSION,
            "executed_at": now_iso,
            "recovered_interrupted": recovery_report,
            "due_count": len(due_plots),
            "completed_count": completed_count,
            "failed_count": failed_count,
            "locked_skipped_count": locked_skipped_count,
            "results": results,
        }

    # ------------------------------------------------------------------
    # Scheduler observability & health status
    # ------------------------------------------------------------------
    def get_status(
        self,
        plot_id: Optional[str] = None,
        *,
        tenant_id: Optional[str] = None,
        recent_limit: int = 20,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Return scheduler health, registered plots, leases/fencing generations, lineage & recent cycles."""
        now_dt = _utc_now(now_utc)
        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
            journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()

            plot_where: List[str] = []
            plot_params: List[Any] = []
            if plot_id is not None and str(plot_id).strip():
                plot_where.append("plot_id = ?")
                plot_params.append(str(plot_id).strip())
            if tenant_id is not None and str(tenant_id).strip():
                plot_where.append("tenant_id = ?")
                plot_params.append(str(tenant_id).strip())

            where_sql = (" WHERE " + " AND ".join(plot_where)) if plot_where else ""
            plot_rows = conn.execute(
                f"SELECT * FROM registered_plots{where_sql} ORDER BY plot_id ASC, registered_at ASC",
                plot_params,
            ).fetchall()
            registered_plots = [self._row_to_plot_dict(r) for r in plot_rows]
            matched_scopes = {p["scope_hash"] for p in registered_plots}

            cycle_rows = conn.execute(
                f"SELECT * FROM cycle_runs{where_sql} ORDER BY started_at DESC LIMIT ?",
                [*plot_params, max(1, int(recent_limit))],
            ).fetchall()
            recent_cycles = [self._row_to_cycle_dict(r) for r in cycle_rows]

            status_counts: Dict[str, int] = {st: 0 for st in CYCLE_STATUS_VALUES}
            for st_row in conn.execute(
                f"SELECT status, COUNT(*) AS cnt FROM cycle_runs{where_sql} GROUP BY status",
                plot_params,
            ).fetchall():
                status_counts[str(st_row["status"])] = int(st_row["cnt"])

            lease_rows = conn.execute("SELECT * FROM plot_leases ORDER BY scope_hash ASC").fetchall()
            val_rows = conn.execute("SELECT scope_hash, COUNT(*) AS cnt FROM learning_validation_consumption GROUP BY scope_hash").fetchall()
            lin_rows = conn.execute("SELECT scope_hash, COUNT(*) AS cnt FROM learning_candidate_lineage GROUP BY scope_hash").fetchall()
            ev_rev_rows = conn.execute("SELECT scope_hash, COUNT(*) AS cnt FROM event_hypothesis_revisions GROUP BY scope_hash").fetchall()

        filter_active = bool(plot_where)
        leases_info: List[Dict[str, Any]] = []
        active_lease_count = 0
        max_fencing_generation = 0
        total_lease_fencing_generations = 0
        for lr in lease_rows:
            sh = str(lr["scope_hash"])
            if filter_active and sh not in matched_scopes:
                continue
            f_gen = int(lr["fencing_generation"] or 0)
            exp_dt = _parse_utc_iso(str(lr["expires_at"] or ""))
            is_active = bool(exp_dt is not None and exp_dt.astimezone(timezone.utc) > now_dt)
            if is_active:
                active_lease_count += 1
            if f_gen > max_fencing_generation:
                max_fencing_generation = f_gen
            total_lease_fencing_generations += f_gen
            leases_info.append({
                "scope_hash": sh,
                "owner_token": lr["owner_token"],
                "fencing_generation": f_gen,
                "acquired_at": lr["acquired_at"],
                "heartbeat_at": lr["heartbeat_at"],
                "expires_at": lr["expires_at"],
                "worker_pid": lr["worker_pid"],
                "cycle_id": lr["cycle_id"],
                "active": is_active,
            })

        consumed_val_count = sum(
            int(r["cnt"])
            for r in val_rows
            if not filter_active or str(r["scope_hash"]) in matched_scopes
        )
        lineage_count = sum(
            int(r["cnt"])
            for r in lin_rows
            if not filter_active or str(r["scope_hash"]) in matched_scopes
        )
        event_hypothesis_revision_count = sum(
            int(r["cnt"])
            for r in ev_rev_rows
            if not filter_active or str(r["scope_hash"]) in matched_scopes
        )

        active_locks: List[Dict[str, Any]] = []
        stale_locks: List[Dict[str, Any]] = []
        for lf in sorted(self.locks_dir.glob("*.lock"), key=lambda p: p.name):
            meta = self._read_lock_metadata(lf) or {"scope_hash": lf.stem}
            if plot_id is not None and str(plot_id).strip() and meta.get("plot_id") != str(plot_id).strip():
                continue
            if tenant_id is not None and str(tenant_id).strip() and meta.get("tenant_id") != str(tenant_id).strip():
                continue
            is_stale = self._is_lock_stale(lf, now_dt=now_dt, ttl_seconds=self.lock_ttl_seconds)
            entry = {**meta, "lock_path": str(lf), "stale": is_stale}
            if is_stale:
                stale_locks.append(entry)
            else:
                active_locks.append(entry)

        return {
            "contract_version": SCHEDULER_CONTRACT_VERSION,
            "checked_at": now_dt.isoformat(),
            "db_path": str(self.db_path),
            "sqlite_wal_mode": journal_mode == "wal",
            "journal_mode": journal_mode,
            "registered_plot_count": len(registered_plots),
            "enabled_plot_count": sum(1 for p in registered_plots if p["enabled"]),
            "active_lock_count": len(active_locks),
            "stale_lock_count": len(stale_locks),
            "active_locks": active_locks,
            "stale_locks": stale_locks,
            "active_lease_count": active_lease_count,
            "max_fencing_generation": max_fencing_generation,
            "total_lease_fencing_generations": total_lease_fencing_generations,
            "leases": leases_info,
            "consumed_validation_observation_count": consumed_val_count,
            "learning_lineage_count": lineage_count,
            "event_hypothesis_revision_count": event_hypothesis_revision_count,
            "cycle_status_counts": status_counts,
            "running_count": status_counts["RUNNING"],
            "completed_count": status_counts["COMPLETED"],
            "failed_count": status_counts["FAILED"],
            "interrupted_count": status_counts["INTERRUPTED"],
            "registered_plots": registered_plots,
            "recent_cycles": recent_cycles,
        }


class AutonomousSchedulerWorker:
    """Unattended background daemon worker running crash recovery and due plot lifecycles (V4.2-F)."""

    def __init__(
        self,
        scheduler: AutonomousLifecycleScheduler,
        lifecycle_factory: Callable[..., Any],
        *,
        poll_interval_seconds: float = 60.0,
        max_plots_per_tick: Optional[int] = None,
        run_cycle_kwargs_factory: Optional[Callable[[Dict[str, Any]], Mapping[str, Any]]] = None,
    ) -> None:
        self.scheduler = scheduler
        self.lifecycle_factory = lifecycle_factory
        self.poll_interval_seconds = max(0.05, float(poll_interval_seconds))
        self.max_plots_per_tick = max_plots_per_tick
        self.run_cycle_kwargs_factory = run_cycle_kwargs_factory

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._ticks_executed: int = 0
        self._last_tick_at: Optional[str] = None
        self._last_tick_result: Optional[Dict[str, Any]] = None
        self._last_error: Optional[str] = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def run_once(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        """Run crash recovery followed by due plots once and record tick telemetry."""
        tick_dt = _utc_now(now_utc)
        tick_iso = tick_dt.isoformat()
        try:
            recovery = self.scheduler.recover_interrupted_cycles(now_utc=now_utc)
            batch = self.scheduler.run_due_plots(
                self.lifecycle_factory,
                max_plots=self.max_plots_per_tick,
                now_utc=now_utc,
                recover_interrupted=False,
                run_cycle_kwargs_factory=self.run_cycle_kwargs_factory,
            )
            result = {
                **batch,
                "recovered_interrupted": recovery,
                "tick_at": tick_iso,
            }
            with self._lock:
                self._ticks_executed += 1
                self._last_tick_at = tick_iso
                self._last_tick_result = result
                self._last_error = None
            return result
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            with self._lock:
                self._ticks_executed += 1
                self._last_tick_at = tick_iso
                self._last_error = err
            raise

    def _run_loop(self) -> None:
        # Immediately execute crash recovery + due plots on startup
        with contextlib.suppress(Exception):
            self.run_once()
        while not self._stop_event.wait(self.poll_interval_seconds):
            with contextlib.suppress(Exception):
                self.run_once()

    def start(self) -> None:
        """Start the unattended daemon polling loop (idempotent)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="asmae-autonomous-scheduler-worker",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Signal the daemon loop to stop cleanly and join within timeout."""
        self._stop_event.set()
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout=max(0.1, float(timeout)))
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None

    def status(self) -> Dict[str, Any]:
        """Return live worker execution status & telemetry."""
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            return {
                "running": running,
                "poll_interval_seconds": self.poll_interval_seconds,
                "max_plots_per_tick": self.max_plots_per_tick,
                "ticks_executed": self._ticks_executed,
                "last_tick_at": self._last_tick_at,
                "last_tick_result": self._last_tick_result,
                "last_error": self._last_error,
            }


__all__ = [
    "AutonomousLifecycleScheduler",
    "AutonomousSchedulerError",
    "AutonomousSchedulerWorker",
    "CYCLE_STATUS_VALUES",
    "DEFAULT_DB_FILENAME",
    "EventHistoryImmutabilityError",
    "LeaseLostError",
    "PlotCycleLockedError",
    "PlotLeaseHandle",
    "SCHEDULER_CONTRACT_VERSION",
    "compute_plot_scope_hash",
]

"""Durable, Crash-Safe Autonomous Lifecycle Scheduler (ASMAE V4.1-C).

Provides unattended, cross-process-safe scheduling and durable cycle journaling for
``AutonomousWorldModelLifecycle`` across 4-part plot scopes
``(tenant_id, farm_id, plot_id, geometry_hash, namespace)``:

  - ACID SQLite WAL state store (``autonomous_scheduler_state.sqlite3``,
    ``PRAGMA journal_mode=WAL``, ``PRAGMA synchronous=FULL``)
  - Per-plot atomic cross-process lockfiles (``locks/<scope_hash>.lock`` created via
    ``os.O_CREAT | os.O_EXCL``) storing PID, thread ID, owner token, and UTC timestamp
    with automatic stale-lock TTL recovery
  - Durable multi-stage cycle journal (``cycle_runs``) recording ``RUNNING``,
    ``COMPLETED``, ``FAILED``, and ``INTERRUPTED`` states with ``last_completed_stage``,
    exponential failure backoff, and crash recovery for immediate idempotent resume
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional

from services.agribrain.world_model.canonical_worldline import _parse_utc_iso

SCHEDULER_CONTRACT_VERSION = "asmae_autonomous_scheduler_v4_1"
DEFAULT_DB_FILENAME = "autonomous_scheduler_state.sqlite3"
CYCLE_STATUS_VALUES = ("RUNNING", "COMPLETED", "FAILED", "INTERRUPTED")


class AutonomousSchedulerError(RuntimeError):
    """Base error for durable autonomous scheduler failures."""


class PlotCycleLockedError(AutonomousSchedulerError):
    """Raised when a 4-part plot scope is already actively locked by another worker."""


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)


def _utc_now(now_utc: Optional[datetime] = None) -> datetime:
    if now_utc is not None:
        return now_utc.astimezone(timezone.utc)
    return datetime.now(timezone.utc)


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
    ns = str(namespace or "default").strip() or "default"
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
            worker_pid INTEGER
        );

        CREATE INDEX IF NOT EXISTS idx_cycle_runs_scope_started
            ON cycle_runs(scope_hash, started_at DESC);

        CREATE INDEX IF NOT EXISTS idx_cycle_runs_status
            ON cycle_runs(status, updated_at);
        """
    )


class AutonomousLifecycleScheduler:
    """Durable SQLite-WAL + atomic lockfile scheduler for unattended ASMAE plot lifecycles."""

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
        self.lock_ttl_seconds = max(1.0, float(lock_ttl_seconds))
        self.base_backoff_seconds = max(1.0, float(base_backoff_seconds))
        self.max_backoff_seconds = max(self.base_backoff_seconds, float(max_backoff_seconds))

        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)

    # ------------------------------------------------------------------
    # Lockfile management (atomic O_CREAT | O_EXCL + stale TTL recovery)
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
        if not lock_path.is_file():
            return False
        meta = self._read_lock_metadata(lock_path)
        if meta is not None and meta.get("acquired_at"):
            acq_dt = _parse_utc_iso(str(meta["acquired_at"]))
            if acq_dt is not None:
                age_s = (now_dt - acq_dt.astimezone(timezone.utc)).total_seconds()
                return age_s >= ttl_seconds
        try:
            mtime_dt = datetime.fromtimestamp(lock_path.stat().st_mtime, tz=timezone.utc)
            return (now_dt - mtime_dt).total_seconds() >= ttl_seconds
        except OSError:
            return False

    def _try_create_lockfile(self, lock_path: Path, payload: Mapping[str, Any]) -> bool:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            fd = os.open(str(lock_path), flags, 0o600)
        except FileExistsError:
            return False
        try:
            encoded = (_canonical_json(payload) + "\n").encode("utf-8")
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        return True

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
    ) -> Iterator[Dict[str, Any]]:
        """Acquire an atomic cross-process lockfile for a 4-part plot scope with stale-lock TTL recovery."""
        scope_hash = compute_plot_scope_hash(tenant_id, farm_id, plot_id, geometry_hash, namespace)
        lock_path = self._lock_file_path(scope_hash)
        eff_ttl = max(0.0, float(lock_ttl_seconds)) if lock_ttl_seconds is not None else self.lock_ttl_seconds
        now_dt = _utc_now(now_utc)
        owner_token = uuid.uuid4().hex
        lock_payload = {
            "scope_hash": scope_hash,
            "tenant_id": str(tenant_id).strip(),
            "farm_id": str(farm_id).strip(),
            "plot_id": str(plot_id).strip(),
            "geometry_hash": str(geometry_hash).strip(),
            "namespace": str(namespace or "default").strip() or "default",
            "pid": os.getpid(),
            "thread_id": threading.get_ident(),
            "owner_token": owner_token,
            "acquired_at": now_dt.isoformat(),
            "ttl_seconds": eff_ttl,
            "stale_recovered": False,
        }

        acquired = self._try_create_lockfile(lock_path, lock_payload)
        if not acquired:
            with self._STALE_LOCK_GUARD:
                if self._is_lock_stale(lock_path, now_dt=now_dt, ttl_seconds=eff_ttl):
                    with contextlib.suppress(OSError):
                        lock_path.unlink(missing_ok=True)
                    lock_payload["stale_recovered"] = True
                    acquired = self._try_create_lockfile(lock_path, lock_payload)

        if not acquired:
            existing = self._read_lock_metadata(lock_path) or {}
            raise PlotCycleLockedError(
                f"plot_scope_locked:{plot_id}:scope_hash={scope_hash[:12]}:"
                f"pid={existing.get('pid')}:acquired_at={existing.get('acquired_at')}"
            )

        try:
            yield {
                **lock_payload,
                "lock_path": str(lock_path),
            }
        finally:
            current_meta = self._read_lock_metadata(lock_path)
            if current_meta is None or current_meta.get("owner_token") == owner_token:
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
        ns = str(namespace or "default").strip() or "default"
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
            "receipt": receipt,
        }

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
    # Managed cycle execution with durable journal + exponential backoff
    # ------------------------------------------------------------------
    def _update_cycle_stage(self, cycle_id: str, stage: str, *, now_iso: str) -> None:
        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    "UPDATE cycle_runs SET last_completed_stage = ?, updated_at = ? WHERE cycle_id = ?",
                    (stage, now_iso, cycle_id),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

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
        """Execute lifecycle.run_cycle under per-plot lock with durable WAL journaling and exponential backoff."""
        t_id = str(tenant_id or "").strip()
        f_id = str(farm_id or "").strip()
        p_id = str(plot_id or "").strip()
        g_hash = str(geometry_hash or "").strip()
        ns = str(namespace or "default").strip() or "default"
        scope_hash = compute_plot_scope_hash(t_id, f_id, p_id, g_hash, ns)
        now_dt = _utc_now(now_utc)
        now_iso = now_dt.isoformat()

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

        with self.acquire_plot_lock(
            t_id,
            f_id,
            p_id,
            g_hash,
            ns,
            lock_ttl_seconds=lock_ttl_seconds,
            now_utc=now_dt,
        ) as lock_info:
            started_dt = _utc_now(now_utc)
            started_iso = started_dt.isoformat()
            sched_cycle_id = f"sched_{scope_hash[:10]}_{started_dt.strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6]}"

            with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    conn.execute(
                        """
                        INSERT INTO cycle_runs (
                            cycle_id, scope_hash, tenant_id, farm_id, plot_id, geometry_hash, namespace,
                            status, last_completed_stage, started_at, updated_at, consecutive_failures, worker_pid
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'RUNNING', 'lock_acquired', ?, ?, ?, ?)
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

            try:
                raw_receipt = lifecycle.run_cycle(
                    tenant_id=t_id,
                    farm_id=f_id,
                    plot_id=p_id,
                    geometry_hash=g_hash,
                    namespace=ns,
                    **merged_kwargs,
                )
                receipt = raw_receipt.to_dict() if hasattr(raw_receipt, "to_dict") else dict(raw_receipt)
                finished_dt = _utc_now(now_utc)
                finished_iso = finished_dt.isoformat()
                next_due_iso = (finished_dt + timedelta(seconds=cadence_s)).isoformat()
                stages_map = receipt.get("stages") if isinstance(receipt.get("stages"), Mapping) else {}
                last_stage = (
                    list(stages_map.keys())[-1] if stages_map else "completed"
                )
                receipt_json = _canonical_json(receipt)

                with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        conn.execute(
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
                            WHERE cycle_id = ?
                            """,
                            (last_stage, finished_iso, finished_iso, next_due_iso, receipt_json, sched_cycle_id),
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
                    "last_completed_stage": last_stage,
                    "started_at": started_iso,
                    "finished_at": finished_iso,
                    "next_due_at": next_due_iso,
                    "consecutive_failures": 0,
                    "lock_stale_recovered": bool(lock_info.get("stale_recovered")),
                    "receipt": receipt,
                }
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
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        conn.execute(
                            """
                            UPDATE cycle_runs
                            SET status = 'FAILED',
                                updated_at = ?,
                                finished_at = ?,
                                next_due_at = ?,
                                consecutive_failures = ?,
                                error_message = ?
                            WHERE cycle_id = ?
                            """,
                            (failed_iso, failed_iso, next_due_iso, new_failures, err_msg, sched_cycle_id),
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
                    "started_at": started_iso,
                    "finished_at": failed_iso,
                    "next_due_at": next_due_iso,
                    "consecutive_failures": new_failures,
                    "backoff_seconds": backoff_s,
                    "error_message": err_msg,
                }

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
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
            has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
            if len(params) == 1 and not has_var_kw:
                return lifecycle_factory(plot_rec)
            if has_var_kw:
                return lifecycle_factory(plot_rec)
            if has_var_pos:
                return lifecycle_factory(plot_rec)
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
    ) -> Dict[str, Any]:
        """Run all enabled due plots (including recovered interrupted plots) unattended."""
        now_dt = _utc_now(now_utc)
        now_iso = now_dt.isoformat()

        recovery_report = (
            self.recover_interrupted_cycles(now_utc=now_dt)
            if recover_interrupted
            else {"recovered_count": 0, "recovered_cycles": [], "recovered_at": now_iso}
        )

        with contextlib.closing(_open_scheduler_sqlite(self.db_path)) as conn:
            _ensure_scheduler_schema(conn)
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
                    now_utc=now_dt,
                    run_cycle_kwargs=extra_kw,
                )
                if res.get("status") == "COMPLETED":
                    completed_count += 1
                elif res.get("status") == "FAILED":
                    failed_count += 1
                results.append(res)
            except PlotCycleLockedError as exc:
                locked_skipped_count += 1
                results.append({
                    "status": "LOCKED_SKIPPED",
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
        """Return scheduler health, registered plots, active locks, interrupted counts, and recent cycles."""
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
            "cycle_status_counts": status_counts,
            "running_count": status_counts["RUNNING"],
            "completed_count": status_counts["COMPLETED"],
            "failed_count": status_counts["FAILED"],
            "interrupted_count": status_counts["INTERRUPTED"],
            "registered_plots": registered_plots,
            "recent_cycles": recent_cycles,
        }


__all__ = [
    "AutonomousLifecycleScheduler",
    "AutonomousSchedulerError",
    "CYCLE_STATUS_VALUES",
    "DEFAULT_DB_FILENAME",
    "PlotCycleLockedError",
    "SCHEDULER_CONTRACT_VERSION",
    "compute_plot_scope_hash",
]

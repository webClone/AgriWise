"""Persistent SQLite WAL Historical Acquisition Queue & CDSE Process Band Downloader (ASMAE V4.4-B / V43-P1-01).

Provides:
  1. ``PersistentAcquisitionQueue``: durable SQLite WAL job queue over exhaustive
     CDSE catalogue manifests with priority scoring favoring earlier historical
     years (2015..2020) and larger temporal gaps, idempotent re-enqueueing,
     atomic ``BEGIN IMMEDIATE`` batch claiming, stale ``IN_PROGRESS`` recovery,
     quality rejection tracking, retryable vs terminal failure tracking, and
     cross-plot deduplication metrics.
  2. ``CDSEProcessBandDownloader``: downloads Sentinel-2 and Sentinel-1 physical
     band TIFFs via CDSE Sentinel Hub Process API (``/process/v1``), reusing the
     repo's existing OAuth2 client, pinned Evalscript v3 operators, exact
     product-binding verifier, and raw provider-response evidence capture, then
     persists into ``ContentAddressedObservationStore`` and materializes
     ``SceneProductStore``-compatible ``.SAFE`` directories.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import math
import os
import sqlite3
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import requests

# Ensure services/agribrain is importable when layer0 modules import ``eo.sentinel``
_AGRIBRAIN_ROOT = str(Path(__file__).resolve().parents[2])
if _AGRIBRAIN_ROOT not in sys.path:
    sys.path.insert(0, _AGRIBRAIN_ROOT)

from services.agribrain.eo.sentinel import SENTINEL_PROCESS_URL, get_access_token
from services.agribrain.layer0.asmae_scene_products.geometry_utils import (
    _build_affine_transform,
    extract_polygon_ring,
)
from services.agribrain.layer0.asmae_scene_products.product_binding import (
    verify_exact_product_binding,
)
from services.agribrain.layer0.asmae_scene_products.s1_real_scene_product_fetcher import (
    _build_native_s1_process_request,
)
from services.agribrain.layer0.asmae_scene_products.s2_real_scene_product_fetcher import (
    _build_native_s2_process_request,
    _request_hash,
    _stable_array_hash,
    _valid_fraction,
)
from services.agribrain.layer0.native_issuer.acquisition_evidence import (
    NativeEvidenceError,
    capture_backend_provider_response,
)
from services.agribrain.layer0.native_issuer.process_operator_contract import (
    render_native_process_operator,
)
from services.agribrain.layer05_asmae.history.physical_observation_store import (
    ContentAddressedObservationStore,
    _normalize_store_sensor,
)


STATUS_PENDING = "PENDING"
STATUS_IN_PROGRESS = "IN_PROGRESS"
STATUS_DOWNLOADED = "DOWNLOADED"
STATUS_ADMITTED = "ADMITTED"
STATUS_SKIPPED_ALREADY_LOCAL = "SKIPPED_ALREADY_LOCAL"
STATUS_REJECTED_QUALITY = "REJECTED_QUALITY"
STATUS_FAILED_RETRYABLE = "FAILED_RETRYABLE"
STATUS_FAILED_TERMINAL = "FAILED_TERMINAL"

QUEUE_STATUSES: Tuple[str, ...] = (
    STATUS_PENDING,
    STATUS_IN_PROGRESS,
    STATUS_DOWNLOADED,
    STATUS_ADMITTED,
    STATUS_SKIPPED_ALREADY_LOCAL,
    STATUS_REJECTED_QUALITY,
    STATUS_FAILED_RETRYABLE,
    STATUS_FAILED_TERMINAL,
)

_PRESERVED_TERMINAL_OR_ACTIVE_STATUSES = frozenset({
    STATUS_IN_PROGRESS,
    STATUS_DOWNLOADED,
    STATUS_ADMITTED,
    STATUS_REJECTED_QUALITY,
    STATUS_FAILED_RETRYABLE,
    STATUS_FAILED_TERMINAL,
})


class AcquisitionDownloadError(RuntimeError):
    """Base error raised by CDSEProcessBandDownloader with explicit retryability flag."""

    retryable: bool = True

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = bool(retryable)


class RetryableDownloadError(AcquisitionDownloadError):
    """Transient network, 429 rate-limit, or 5xx CDSE error."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=True)


class PermanentDownloadError(AcquisitionDownloadError):
    """Permanent configuration, credentials, or 4xx client request error."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class QualityRejectedDownloadError(AcquisitionDownloadError):
    """Downloaded product failed required band or valid-pixel QA gates."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat().replace("+00:00", "Z")


def _parse_utc_dt(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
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


def _canonical_scene_key(raw: Any) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    if txt.upper().endswith(".SAFE"):
        txt = txt[:-5]
    return txt.lower()


def _finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _normalize_queue_sensor(raw_sensor: Any = None, raw_collection: Any = None, scene_id: str = "") -> str:
    combined = f"{raw_sensor or ''} {raw_collection or ''} {scene_id or ''}".strip().lower()
    if any(tok in combined for tok in ("sentinel-2", "sentinel2", "s2a_", "s2b_", "s2c_", "s2_", "msi")) or combined.strip() == "s2":
        return "sentinel2"
    if any(tok in combined for tok in ("sentinel-1", "sentinel1", "s1a_", "s1b_", "s1c_", "s1_", "grd", "sar")) or combined.strip() == "s1":
        return "sentinel1"
    if raw_sensor:
        return str(raw_sensor).strip().lower()
    return "unknown"


def _make_job_id(plot_id: str, geometry_hash: str, provider_product_id: str) -> str:
    raw = f"{plot_id}|{geometry_hash}|{provider_product_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def _extract_bbox_from_geojson(polygon_geojson: Any) -> Optional[List[float]]:
    if not polygon_geojson:
        return None
    if (
        isinstance(polygon_geojson, (list, tuple))
        and len(polygon_geojson) >= 4
        and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in polygon_geojson[:4])
    ):
        x0, y0, x1, y1 = [float(v) for v in polygon_geojson[:4]]
        return [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]
    ring = extract_polygon_ring(polygon_geojson)
    if ring and len(ring) >= 3:
        xs = [float(pt[0]) for pt in ring]
        ys = [float(pt[1]) for pt in ring]
        return [min(xs), min(ys), max(xs), max(ys)]
    return None


class PersistentAcquisitionQueue:
    """Durable SQLite WAL queue for historical Sentinel-1/Sentinel-2 acquisition jobs."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn

    def _init_db(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS acquisition_jobs (
                    job_id TEXT PRIMARY KEY,
                    plot_id TEXT NOT NULL,
                    geometry_hash TEXT NOT NULL,
                    sensor TEXT NOT NULL,
                    provider_product_id TEXT NOT NULL,
                    scene_id TEXT NOT NULL,
                    acquisition_datetime TEXT,
                    cloud_cover REAL,
                    collection TEXT,
                    priority_score REAL NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 4,
                    last_error TEXT,
                    bytes_downloaded INTEGER NOT NULL DEFAULT 0,
                    content_sha256 TEXT,
                    manifest_sha256 TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(plot_id, geometry_hash, provider_product_id)
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_acq_jobs_claim ON acquisition_jobs (plot_id, status, priority_score DESC, acquisition_datetime ASC);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_acq_jobs_product ON acquisition_jobs (sensor, provider_product_id);"
            )
            conn.execute("COMMIT;")

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "job_id": str(row["job_id"]),
            "plot_id": str(row["plot_id"]),
            "geometry_hash": str(row["geometry_hash"]),
            "sensor": str(row["sensor"]),
            "provider_product_id": str(row["provider_product_id"]),
            "scene_id": str(row["scene_id"]),
            "acquisition_datetime": row["acquisition_datetime"],
            "cloud_cover": row["cloud_cover"],
            "collection": row["collection"],
            "priority_score": float(row["priority_score"]),
            "status": str(row["status"]),
            "attempts": int(row["attempts"]),
            "max_attempts": int(row["max_attempts"]),
            "last_error": row["last_error"],
            "bytes_downloaded": int(row["bytes_downloaded"] or 0),
            "content_sha256": row["content_sha256"],
            "manifest_sha256": row["manifest_sha256"],
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def enqueue_from_manifest(
        self,
        plot_id: str,
        geometry_hash: str,
        manifest: Mapping[str, Any],
        *,
        local_scene_ids: Iterable[str] = (),
        observation_store: Optional[ContentAddressedObservationStore] = None,
        max_s2_cloud_cover: float = 35.0,
        max_attempts: int = 4,
    ) -> Dict[str, Any]:
        """Idempotently enqueue manifest items with historical-year & gap-size priority scoring."""
        p_id = str(plot_id or "").strip()
        g_hash = str(geometry_hash or "").strip()
        raw_items = manifest.get("items", []) if isinstance(manifest, Mapping) else []
        manifest_sha = str(manifest.get("manifest_sha256") or "") if isinstance(manifest, Mapping) else ""
        local_keys = {_canonical_scene_key(x) for x in (local_scene_ids or ()) if str(x or "").strip()}
        eff_max_attempts = max(1, int(max_attempts))

        # Normalize & sort items chronologically to compute temporal gap priorities
        prepared: List[Dict[str, Any]] = []
        seen_pids: set[str] = set()
        for it in raw_items or ():
            if not isinstance(it, Mapping):
                continue
            scene_id = str(it.get("scene_id") or it.get("provider_product_id") or "").strip()
            pid = str(it.get("provider_product_id") or scene_id).strip()
            if not pid or pid in seen_pids:
                continue
            seen_pids.add(pid)
            sensor = _normalize_queue_sensor(it.get("sensor"), it.get("collection"), scene_id or pid)
            acq_raw = it.get("acquisition_datetime") or it.get("acquisition_time")
            acq_dt = _parse_utc_dt(acq_raw)
            acq_iso = acq_dt.isoformat().replace("+00:00", "Z") if acq_dt is not None else (str(acq_raw) if acq_raw else None)
            cloud = _finite_float(it.get("cloud_cover"))
            collection = str(it.get("collection") or "").strip() or (
                "sentinel-2-l2a" if sensor == "sentinel2" else ("sentinel-1-grd" if sensor == "sentinel1" else "")
            )
            prepared.append({
                "scene_id": scene_id or pid,
                "provider_product_id": pid,
                "sensor": sensor,
                "acq_dt": acq_dt,
                "acquisition_datetime": acq_iso,
                "cloud_cover": cloud,
                "collection": collection,
            })

        prepared.sort(
            key=lambda r: (
                r["acq_dt"] if r["acq_dt"] is not None else datetime.max.replace(tzinfo=timezone.utc),
                r["provider_product_id"],
            )
        )

        # Compute temporal gap and historical year priority scores
        for idx, rec in enumerate(prepared):
            acq_dt = rec["acq_dt"]
            gap_days = 0.0
            if acq_dt is not None:
                prev_dt = prepared[idx - 1]["acq_dt"] if idx > 0 else None
                next_dt = prepared[idx + 1]["acq_dt"] if idx + 1 < len(prepared) else None
                prev_gap = ((acq_dt - prev_dt).total_seconds() / 86400.0) if prev_dt is not None else 0.0
                next_gap = ((next_dt - acq_dt).total_seconds() / 86400.0) if next_dt is not None else 0.0
                gap_days = max(0.0, prev_gap, next_gap)
                yr = acq_dt.year
            else:
                yr = 2026

            if yr <= 2020:
                year_score = 1000.0 + float(2021 - yr) * 50.0
            else:
                year_score = max(0.0, 500.0 - float(yr - 2020) * 10.0)
            gap_bonus = min(500.0, gap_days * 2.0)
            cloud_penalty = -0.01 * float(rec["cloud_cover"]) if (rec["sensor"] == "sentinel2" and rec["cloud_cover"] is not None) else 0.0
            rec["priority_score"] = round(year_score + gap_bonus + cloud_penalty, 6)

        now_iso = _utc_now_iso()
        enqueued_count = 0
        inserted_count = 0
        already_present_count = 0
        skipped_already_local_count = 0
        rejected_quality_count = 0

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            for rec in prepared:
                pid = rec["provider_product_id"]
                sid = rec["scene_id"]
                sensor = rec["sensor"]
                cloud = rec["cloud_cover"]
                job_id = _make_job_id(p_id, g_hash, pid)

                is_local = (
                    _canonical_scene_key(pid) in local_keys
                    or _canonical_scene_key(sid) in local_keys
                )
                is_cloud_rejected = (
                    sensor == "sentinel2"
                    and cloud is not None
                    and cloud > float(max_s2_cloud_cover)
                )

                existing = conn.execute(
                    "SELECT job_id, status FROM acquisition_jobs WHERE plot_id = ? AND geometry_hash = ? AND provider_product_id = ?;",
                    (p_id, g_hash, pid),
                ).fetchone()

                if existing is not None:
                    already_present_count += 1
                    cur_status = str(existing["status"])
                    # Preserve active/completed/rejected/failed states; only mark PENDING -> SKIPPED_ALREADY_LOCAL if newly local
                    if cur_status == STATUS_PENDING and is_local:
                        conn.execute(
                            "UPDATE acquisition_jobs SET status = ?, updated_at = ? WHERE job_id = ?;",
                            (STATUS_SKIPPED_ALREADY_LOCAL, now_iso, str(existing["job_id"])),
                        )
                        skipped_already_local_count += 1
                    continue

                last_error: Optional[str] = None
                if is_local:
                    status = STATUS_SKIPPED_ALREADY_LOCAL
                    skipped_already_local_count += 1
                elif is_cloud_rejected:
                    status = STATUS_REJECTED_QUALITY
                    last_error = "cloud_cover_exceeds_threshold"
                    rejected_quality_count += 1
                else:
                    status = STATUS_PENDING
                    enqueued_count += 1

                # Note: observation_store presence does NOT skip materialization; it ensures
                # claim_next_batch -> downloader materializes locally with zero HTTP!
                _ = observation_store

                conn.execute(
                    """
                    INSERT INTO acquisition_jobs (
                        job_id, plot_id, geometry_hash, sensor, provider_product_id, scene_id,
                        acquisition_datetime, cloud_cover, collection, priority_score,
                        status, attempts, max_attempts, last_error, bytes_downloaded,
                        content_sha256, manifest_sha256, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 0, NULL, ?, ?, ?);
                    """,
                    (
                        job_id,
                        p_id,
                        g_hash,
                        sensor,
                        pid,
                        sid,
                        rec["acquisition_datetime"],
                        cloud,
                        rec["collection"],
                        rec["priority_score"],
                        status,
                        eff_max_attempts,
                        last_error,
                        manifest_sha or None,
                        now_iso,
                        now_iso,
                    ),
                )
                inserted_count += 1

            totals = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_plot_entries,
                    COUNT(DISTINCT sensor || ':' || provider_product_id) AS unique_products_across_queue
                FROM acquisition_jobs;
                """
            ).fetchone()
            conn.execute("COMMIT;")

        total_plot_entries = int(totals["total_plot_entries"] or 0) if totals is not None else 0
        unique_products = int(totals["unique_products_across_queue"] or 0) if totals is not None else 0
        return {
            "plot_id": p_id,
            "geometry_hash": g_hash,
            "enqueued_count": enqueued_count,
            "inserted_count": inserted_count,
            "already_present_count": already_present_count,
            "skipped_already_local_count": skipped_already_local_count,
            "rejected_quality_count": rejected_quality_count,
            "unique_products_across_queue": unique_products,
            "total_plot_entries": total_plot_entries,
            "dedup_shared_count": max(0, total_plot_entries - unique_products),
        }

    def claim_next_batch(
        self,
        plot_id: str,
        *,
        limit: int = 10,
        geometry_hash: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Atomically claim up to ``limit`` eligible PENDING/FAILED_RETRYABLE jobs as IN_PROGRESS."""
        p_id = str(plot_id or "").strip()
        eff_limit = max(0, int(limit))
        if not p_id or eff_limit == 0:
            return []

        now_iso = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            if geometry_hash is not None and str(geometry_hash).strip():
                rows = conn.execute(
                    """
                    SELECT job_id FROM acquisition_jobs
                    WHERE plot_id = ? AND geometry_hash = ?
                      AND status IN (?, ?)
                      AND attempts < max_attempts
                    ORDER BY priority_score DESC, acquisition_datetime ASC, provider_product_id ASC
                    LIMIT ?;
                    """,
                    (p_id, str(geometry_hash).strip(), STATUS_PENDING, STATUS_FAILED_RETRYABLE, eff_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT job_id FROM acquisition_jobs
                    WHERE plot_id = ?
                      AND status IN (?, ?)
                      AND attempts < max_attempts
                    ORDER BY priority_score DESC, acquisition_datetime ASC, provider_product_id ASC
                    LIMIT ?;
                    """,
                    (p_id, STATUS_PENDING, STATUS_FAILED_RETRYABLE, eff_limit),
                ).fetchall()

            job_ids = [str(r["job_id"]) for r in rows]
            if not job_ids:
                conn.execute("COMMIT;")
                return []

            placeholders = ",".join("?" for _ in job_ids)
            conn.execute(
                f"""
                UPDATE acquisition_jobs
                SET status = ?, attempts = attempts + 1, updated_at = ?
                WHERE job_id IN ({placeholders});
                """,
                [STATUS_IN_PROGRESS, now_iso, *job_ids],
            )
            claimed_rows = conn.execute(
                f"""
                SELECT * FROM acquisition_jobs
                WHERE job_id IN ({placeholders})
                ORDER BY priority_score DESC, acquisition_datetime ASC, provider_product_id ASC;
                """,
                job_ids,
            ).fetchall()
            conn.execute("COMMIT;")

        return [self._row_to_dict(r) for r in claimed_rows]

    def requeue_stale_in_progress(self, max_age_seconds: float = 1800.0) -> int:
        """Recover stale IN_PROGRESS jobs older than ``max_age_seconds`` after worker interruption."""
        cutoff_dt = _utc_now() - timedelta(seconds=max(0.0, float(max_age_seconds)))
        now_iso = _utc_now_iso()
        updated = 0
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            rows = conn.execute(
                "SELECT job_id, updated_at, attempts, max_attempts, last_error FROM acquisition_jobs WHERE status = ?;",
                (STATUS_IN_PROGRESS,),
            ).fetchall()
            for r in rows:
                upd_dt = _parse_utc_dt(r["updated_at"])
                if upd_dt is not None and upd_dt > cutoff_dt:
                    continue
                attempts = int(r["attempts"] or 0)
                max_attempts = int(r["max_attempts"] or 4)
                new_status = STATUS_FAILED_RETRYABLE if attempts < max_attempts else STATUS_FAILED_TERMINAL
                err = r["last_error"] or "stale_in_progress_requeued"
                conn.execute(
                    "UPDATE acquisition_jobs SET status = ?, last_error = ?, updated_at = ? WHERE job_id = ?;",
                    (new_status, err, now_iso, str(r["job_id"])),
                )
                updated += 1
            conn.execute("COMMIT;")
        return updated

    def mark_downloaded(
        self,
        job_id: str,
        *,
        bytes_downloaded: int = 0,
        content_sha256: Optional[str] = None,
    ) -> None:
        now_iso = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                UPDATE acquisition_jobs
                SET status = ?, bytes_downloaded = ?, content_sha256 = COALESCE(?, content_sha256),
                    last_error = NULL, updated_at = ?
                WHERE job_id = ?;
                """,
                (STATUS_DOWNLOADED, max(0, int(bytes_downloaded)), content_sha256, now_iso, str(job_id)),
            )
            conn.execute("COMMIT;")

    def mark_admitted(
        self,
        job_id: str,
        *,
        content_sha256: Optional[str] = None,
    ) -> None:
        now_iso = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                UPDATE acquisition_jobs
                SET status = ?, content_sha256 = COALESCE(?, content_sha256),
                    last_error = NULL, updated_at = ?
                WHERE job_id = ?;
                """,
                (STATUS_ADMITTED, content_sha256, now_iso, str(job_id)),
            )
            conn.execute("COMMIT;")

    def mark_rejected_quality(self, job_id: str, reason: str) -> None:
        now_iso = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                UPDATE acquisition_jobs
                SET status = ?, last_error = ?, updated_at = ?
                WHERE job_id = ?;
                """,
                (STATUS_REJECTED_QUALITY, str(reason), now_iso, str(job_id)),
            )
            conn.execute("COMMIT;")

    def mark_failed(self, job_id: str, error: str, *, retryable: bool = True) -> str:
        now_iso = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT attempts, max_attempts FROM acquisition_jobs WHERE job_id = ?;",
                (str(job_id),),
            ).fetchone()
            attempts = int(row["attempts"] or 0) if row is not None else 1
            max_attempts = int(row["max_attempts"] or 4) if row is not None else 4
            new_status = (
                STATUS_FAILED_RETRYABLE
                if (bool(retryable) and attempts < max_attempts)
                else STATUS_FAILED_TERMINAL
            )
            conn.execute(
                """
                UPDATE acquisition_jobs
                SET status = ?, last_error = ?, updated_at = ?
                WHERE job_id = ?;
                """,
                (new_status, str(error), now_iso, str(job_id)),
            )
            conn.execute("COMMIT;")
        return new_status

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM acquisition_jobs WHERE job_id = ?;",
                (str(job_id),),
            ).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def get_queue_summary(self, plot_id: Optional[str] = None) -> Dict[str, Any]:
        """Return status breakdown, by-sensor counts, by-year counts, and global deduplication metrics."""
        with contextlib.closing(self._connect()) as conn:
            if plot_id is not None and str(plot_id).strip():
                rows = conn.execute(
                    "SELECT * FROM acquisition_jobs WHERE plot_id = ?;",
                    (str(plot_id).strip(),),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM acquisition_jobs;").fetchall()

            global_totals = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_plot_entries,
                    COUNT(DISTINCT sensor || ':' || provider_product_id) AS unique_products_across_queue
                FROM acquisition_jobs;
                """
            ).fetchone()

        status_counts: Dict[str, int] = {st: 0 for st in QUEUE_STATUSES}
        by_sensor: Dict[str, Dict[str, int]] = {}
        by_year: Dict[str, Dict[str, int]] = {}
        total_bytes = 0

        for r in rows:
            st = str(r["status"])
            sens = str(r["sensor"] or "unknown")
            acq = str(r["acquisition_datetime"] or "")
            yr = acq[:4] if len(acq) >= 4 and acq[:4].isdigit() else "unknown"
            status_counts[st] = status_counts.get(st, 0) + 1
            total_bytes += int(r["bytes_downloaded"] or 0)

            s_bucket = by_sensor.setdefault(sens, {"total": 0, **{s: 0 for s in QUEUE_STATUSES}})
            s_bucket["total"] += 1
            s_bucket[st] = s_bucket.get(st, 0) + 1

            y_bucket = by_year.setdefault(yr, {"total": 0, **{s: 0 for s in QUEUE_STATUSES}})
            y_bucket["total"] += 1
            y_bucket[st] = y_bucket.get(st, 0) + 1

        total_plot_entries = int(global_totals["total_plot_entries"] or 0) if global_totals is not None else 0
        unique_products = int(global_totals["unique_products_across_queue"] or 0) if global_totals is not None else 0

        return {
            "plot_id": str(plot_id).strip() if plot_id is not None and str(plot_id).strip() else None,
            "total_jobs": len(rows),
            "status_counts": status_counts,
            "by_sensor": dict(sorted(by_sensor.items())),
            "by_year": dict(sorted(by_year.items())),
            "unique_products_across_queue": unique_products,
            "total_plot_entries": total_plot_entries,
            "dedup_shared_count": max(0, total_plot_entries - unique_products),
            "total_bytes_downloaded": total_bytes,
        }


class CDSEProcessBandDownloader:
    """Real CDSE Sentinel Hub Process API band downloader backed by ContentAddressedObservationStore."""

    def __init__(
        self,
        observation_store: ContentAddressedObservationStore,
        *,
        token_fn: Optional[Callable[[], str]] = None,
        http_post_fn: Optional[Callable[..., Any]] = None,
        timeout_seconds: float = 60.0,
        min_valid_fraction: float = 0.05,
    ) -> None:
        self.observation_store = observation_store
        self._token_fn = token_fn
        self._http_post_fn = http_post_fn
        self.timeout_seconds = max(5.0, float(timeout_seconds))
        self.min_valid_fraction = max(0.0, float(min_valid_fraction))

    def _get_token(self) -> str:
        if self._token_fn is not None:
            tok = str(self._token_fn() or "").strip()
            if not tok:
                raise PermanentDownloadError("credentials_missing:empty_oauth_token")
            return tok
        cid = os.getenv("SENTINEL_HUB_CLIENT_ID", "").strip()
        csec = os.getenv("SENTINEL_HUB_CLIENT_SECRET", "").strip()
        if not cid or not csec:
            raise PermanentDownloadError(
                "credentials_missing:SENTINEL_HUB_CLIENT_ID_and_SENTINEL_HUB_CLIENT_SECRET_required"
            )
        try:
            return str(get_access_token())
        except ValueError as exc:
            raise PermanentDownloadError(f"credentials_missing:{exc}") from exc
        except Exception as exc:
            raise RetryableDownloadError(f"cdse_oauth_token_error:{type(exc).__name__}:{exc}") from exc

    def _post_process_api(self, payload: Mapping[str, Any], token: str) -> Any:
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/tar",
        }
        try:
            if self._http_post_fn is not None:
                return self._http_post_fn(
                    SENTINEL_PROCESS_URL,
                    json=payload,
                    headers=headers,
                    timeout=self.timeout_seconds,
                )
            return requests.post(
                SENTINEL_PROCESS_URL,
                json=payload,
                headers=headers,
                timeout=self.timeout_seconds,
            )
        except AcquisitionDownloadError:
            raise
        except (requests.RequestException, TimeoutError, OSError) as exc:
            raise RetryableDownloadError(f"cdse_network_error:{type(exc).__name__}:{exc}") from exc

    def download_item(
        self,
        item: Mapping[str, Any],
        target_root: Path,
        *,
        polygon_geojson: Optional[Mapping[str, Any]] = None,
        plot_id: str = "",
        geometry_hash: str = "",
    ) -> Dict[str, Any]:
        """Download or deduplicate-materialize one S1/S2 scene into ``target_root``."""
        raw_sensor = item.get("sensor") or item.get("source") or item.get("collection") or item.get("scene_id")
        sensor = _normalize_store_sensor(raw_sensor)
        if sensor not in {"S1", "S2"}:
            raise PermanentDownloadError(f"unsupported_sensor_for_cdse_download:{raw_sensor}")

        provider_product_id = str(
            item.get("provider_product_id") or item.get("scene_id") or ""
        ).strip()
        scene_id = str(item.get("scene_id") or provider_product_id).strip()
        if not provider_product_id:
            raise PermanentDownloadError("missing_provider_product_id")

        eff_plot_id = str(plot_id or item.get("plot_id") or Path(target_root).name or "default_plot").strip()
        eff_gh = str(geometry_hash or item.get("geometry_hash") or "").strip()

        # 1. Global deduplication short-circuit: zero HTTP calls if already stored!
        if self.observation_store.has_product(sensor, provider_product_id):
            existing = self.observation_store.get_product(sensor, provider_product_id)
            mat_dir = self.observation_store.materialize_for_plot(
                plot_id=eff_plot_id,
                geometry_hash=eff_gh,
                sensor=sensor,
                provider_product_id=provider_product_id,
                target_scene_store_dir=Path(target_root),
            )
            return {
                "scene_id": scene_id,
                "provider_product_id": provider_product_id,
                "sensor": sensor,
                "deduplicated_hit": True,
                "http_request_performed": False,
                "materialized_dir": str(mat_dir),
                "byte_size": int(existing["byte_size"]) if existing else 0,
                "content_sha256": existing["content_sha256"] if existing else None,
            }

        # 2. Fail-closed disk & quota pre-check before touching network
        self.observation_store.check_quota(0)

        # 3. Validate acquisition datetime and polygon/bbox geometry
        acq_raw = item.get("acquisition_datetime") or item.get("acquisition_time")
        acq_dt = _parse_utc_dt(acq_raw)
        if acq_dt is None:
            raise PermanentDownloadError(f"invalid_or_missing_acquisition_datetime:{acq_raw}")
        acq_iso = acq_dt.isoformat().replace("+00:00", "Z")

        raw_bbox = _extract_bbox_from_geojson(polygon_geojson) or _extract_bbox_from_geojson(item.get("bbox"))
        if raw_bbox is None:
            raise PermanentDownloadError("missing_polygon_geojson_or_bbox_for_cdse_process_request")
        pad_x = max((raw_bbox[2] - raw_bbox[0]) * 0.05, 0.0002)
        pad_y = max((raw_bbox[3] - raw_bbox[1]) * 0.05, 0.0002)
        bbox = [
            raw_bbox[0] - pad_x,
            raw_bbox[1] - pad_y,
            raw_bbox[2] + pad_x,
            raw_bbox[3] + pad_y,
        ]
        lon_span = bbox[2] - bbox[0]
        lat_span = bbox[3] - bbox[1]
        W = max(8, min(512, int(round(lon_span / 0.0001))))
        H = max(8, min(512, int(round(lat_span / 0.0001))))
        transform = _build_affine_transform(bbox, W, H)
        ring = extract_polygon_ring(polygon_geojson)

        # 4. Acquire OAuth2 token & build pinned Process API request.
        #    Sentinel-2 granule sensing times can trail datatake-start STAC timestamps by 10-25 min,
        #    so use +-60 min while Evalscript preProcessScenes + verify_exact_product_binding pin the exact product.
        token = self._get_token()
        win_minutes = 60 if sensor == "S2" else 15
        request_start = (acq_dt - timedelta(minutes=win_minutes)).isoformat().replace("+00:00", "Z")
        request_end = (acq_dt + timedelta(minutes=win_minutes)).isoformat().replace("+00:00", "Z")
        evalscript = render_native_process_operator(sensor, provider_product_id)

        if sensor == "S2":
            process_payload = _build_native_s2_process_request(
                bbox=bbox,
                width=W,
                height=H,
                start_utc=request_start,
                end_utc=request_end,
                evalscript=evalscript,
            )
        else:
            process_payload = _build_native_s1_process_request(
                bbox=bbox,
                width=W,
                height=H,
                start_utc=request_start,
                end_utc=request_end,
                evalscript=evalscript,
            )
        process_request_hash = _request_hash(process_payload)

        # 5. Execute CDSE Process API request
        p_resp = self._post_process_api(process_payload, token)
        status_code = int(getattr(p_resp, "status_code", 0) or 0)
        if status_code == 429 or 500 <= status_code < 600:
            raise RetryableDownloadError(f"cdse_transient_http_{status_code}")
        if status_code != 200:
            raise PermanentDownloadError(f"cdse_permanent_http_{status_code}")

        try:
            process_acquisition = capture_backend_provider_response(
                response=p_resp,
                endpoint=SENTINEL_PROCESS_URL,
                request_parameters=process_payload,
                sensor=sensor,
                provider_product_id=provider_product_id,
            )
        except NativeEvidenceError as exc:
            raise PermanentDownloadError(f"native_evidence_capture_failed:{exc}") from exc

        raw_bytes = getattr(p_resp, "content", b"")
        if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
            raise RetryableDownloadError("empty_cdse_process_response")
        provider_response_hash = hashlib.sha256(bytes(raw_bytes)).hexdigest()

        # 6. Decode TAR payload (band TIFFs + userdata.json)
        try:
            import tifffile
        except ImportError as exc:
            raise PermanentDownloadError("tifffile_required_for_cdse_tar_decoding") from exc

        bands_data: Dict[str, np.ndarray] = {}
        process_userdata: Dict[str, Any] = {}
        try:
            with tarfile.open(fileobj=io.BytesIO(raw_bytes)) as tar:
                for member in tar.getmembers():
                    if not member.isfile():
                        continue
                    lower_name = member.name.lower()
                    f_extracted = tar.extractfile(member)
                    if f_extracted is None:
                        continue
                    payload_bytes = f_extracted.read()
                    if lower_name.endswith((".tif", ".tiff")):
                        band_key = member.name.rsplit("/", 1)[-1].split(".")[0].upper()
                        with tifffile.TiffFile(io.BytesIO(payload_bytes)) as tif:
                            bands_data[band_key] = np.asarray(tif.asarray())
                    elif lower_name.endswith(".json"):
                        try:
                            parsed_json = json.loads(payload_bytes.decode("utf-8"))
                            if isinstance(parsed_json, dict):
                                process_userdata = parsed_json
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            process_userdata = {}
        except (tarfile.TarError, OSError, ValueError) as exc:
            raise RetryableDownloadError(f"corrupt_cdse_tar_response:{exc}") from exc

        # 7. Validate required bands & finite values
        if sensor == "S2":
            if "B04" not in bands_data or "B08" not in bands_data:
                raise QualityRejectedDownloadError("missing_B04_B08")
            if "SCL" not in bands_data and "DATAMASK" not in bands_data:
                raise QualityRejectedDownloadError("missing_SCL_dataMask")
        else:
            if "VV" not in bands_data:
                raise QualityRejectedDownloadError("missing_VV_band")

        for b_name, arr in bands_data.items():
            if arr.size == 0 or not np.any(np.isfinite(arr)) or np.any(np.isinf(arr)):
                raise QualityRejectedDownloadError(f"invalid_band_array:{b_name}")

        # 8. Exact product binding & QA valid fraction
        binding = verify_exact_product_binding(provider_product_id, process_userdata, sensor)
        exact_binding = bool(binding["is_exact"])

        if sensor == "S2":
            content_bands = {
                name: np.asarray(bands_data[name])
                for name in ("B04", "B08", "B11", "SCL", "DATAMASK")
                if name in bands_data
            }
            content_hash = _stable_array_hash(content_bands)
            valid_fraction = float(_valid_fraction(content_bands, bbox, ring))
            if "SCL" in bands_data:
                scl_arr = np.rint(np.asarray(bands_data["SCL"], dtype=np.float64)).astype(np.int32)
                b04_arr = np.asarray(bands_data["B04"], dtype=np.float64)
                base_valid = np.isfinite(b04_arr)
                if "DATAMASK" in bands_data:
                    base_valid &= np.asarray(bands_data["DATAMASK"]) > 0
                denom_mask = base_valid & (~np.isin(scl_arr, [-9999, 0]))
                cloud_mask = np.isin(scl_arr, [3, 8, 9, 10])
                cloud_score = float(np.mean(cloud_mask[denom_mask])) if np.any(denom_mask) else 1.0
            else:
                raw_cc = _finite_float(item.get("cloud_cover"))
                if raw_cc is None:
                    cloud_score = 0.0
                else:
                    cloud_score = raw_cc / 100.0 if raw_cc > 1.0 else raw_cc
            cloud_score = round(max(0.0, min(1.0, cloud_score)), 6)
            band_units = {
                **{
                    name: "reflectance"
                    for name in ("B02", "B03", "B04", "B05", "B06", "B07", "B08", "B8A", "B11", "B12")
                    if name in bands_data
                },
                **({"SCL": "classification"} if "SCL" in bands_data else {}),
                **({"DATAMASK": "binary_mask"} if "DATAMASK" in bands_data else {}),
            }
            source_name = "sentinel2"
            product_level = "L2A"
        else:
            content_bands = {
                name: np.asarray(bands_data[name])
                for name in ("VV", "VH", "DATAMASK")
                if name in bands_data
            }
            content_hash = _stable_array_hash(content_bands)
            vv_arr = np.asarray(bands_data["VV"])
            valid_mask = np.isfinite(vv_arr)
            if "DATAMASK" in bands_data:
                valid_mask &= np.asarray(bands_data["DATAMASK"]) > 0
            valid_fraction = float(np.count_nonzero(valid_mask) / valid_mask.size) if valid_mask.size else 0.0
            cloud_score = 0.0
            band_units = {
                **{name: "linear_power" for name in ("VV", "VH") if name in bands_data},
                **({"DATAMASK": "binary_mask"} if "DATAMASK" in bands_data else {}),
            }
            source_name = "sentinel1"
            product_level = "GRD"

        valid_fraction = round(max(0.0, min(1.0, valid_fraction)), 6)
        quality_score = round(max(0.0, min(1.0, (1.0 - cloud_score) * valid_fraction)), 6)
        if valid_fraction <= 0.0 or valid_fraction < self.min_valid_fraction:
            raise QualityRejectedDownloadError(
                f"qa_valid_fraction_below_threshold:{valid_fraction}<{self.min_valid_fraction}"
            )

        metadata = {
            "scene_id": scene_id,
            "sensor": sensor,
            "source": source_name,
            "product_level": product_level,
            "acquisition_datetime": acq_iso,
            "crs": "EPSG:4326",
            "transform": [float(v) for v in transform],
            "width": int(W),
            "height": int(H),
            "bbox": [float(v) for v in bbox],
            "provider_product_id": provider_product_id,
            "catalog_item_id": provider_product_id,
            "provider_tile_id": binding.get("provider_tile_id"),
            "provider_orbit_id": binding.get("provider_orbit_id"),
            "provider_orbit_pass": binding.get("provider_orbit_pass"),
            "provider_relative_orbit": binding.get("provider_relative_orbit"),
            "provider_absolute_orbit": binding.get("provider_absolute_orbit"),
            "source_reality": "real_raster",
            "production_usable": exact_binding,
            "diagnostic_only": not exact_binding,
            "real_provider_product": exact_binding,
            "product_binding": binding["product_binding"],
            "binding_proof": binding["proof"],
            "catalog_selection_id": provider_product_id,
            "content_hash": content_hash,
            "process_request_hash": process_request_hash,
            "provider_response_hash": provider_response_hash,
            "native_process_acquisition_id": (
                process_acquisition.acquisition_id if process_acquisition else None
            ),
            "native_evidence_status": "CAPTURED_UNQUALIFIED" if process_acquisition else "UNATTESTED",
            "cloud_score": cloud_score,
            "valid_pixel_fraction": valid_fraction,
            "quality_score": quality_score,
            "quality": {
                "cloud_cover": cloud_score,
                "valid_fraction": valid_fraction,
            },
            "band_units": band_units,
        }

        # 9. Persist into global ContentAddressedObservationStore & materialize for plot
        put_res = self.observation_store.put_product(
            sensor=sensor,
            provider_product_id=provider_product_id,
            bands=bands_data,
            metadata=metadata,
            acquisition_datetime=acq_iso,
            crs="EPSG:4326",
            transform=transform,
            bbox=bbox,
            qa_valid_fraction=valid_fraction,
            provider_response_sha256=provider_response_hash,
            exact_product_binding=exact_binding,
            content_sha256=content_hash,
        )
        mat_dir = self.observation_store.materialize_for_plot(
            plot_id=eff_plot_id,
            geometry_hash=eff_gh,
            sensor=sensor,
            provider_product_id=provider_product_id,
            target_scene_store_dir=Path(target_root),
        )

        return {
            "scene_id": scene_id,
            "provider_product_id": provider_product_id,
            "sensor": sensor,
            "deduplicated_hit": bool(put_res["deduplicated_hit"]),
            "http_request_performed": True,
            "materialized_dir": str(mat_dir),
            "byte_size": int(put_res["byte_size"]),
            "content_sha256": put_res["content_sha256"],
            "exact_product_binding": exact_binding,
            "qa_valid_fraction": valid_fraction,
        }


__all__ = [
    "STATUS_PENDING",
    "STATUS_IN_PROGRESS",
    "STATUS_DOWNLOADED",
    "STATUS_ADMITTED",
    "STATUS_SKIPPED_ALREADY_LOCAL",
    "STATUS_REJECTED_QUALITY",
    "STATUS_FAILED_RETRYABLE",
    "STATUS_FAILED_TERMINAL",
    "QUEUE_STATUSES",
    "AcquisitionDownloadError",
    "RetryableDownloadError",
    "PermanentDownloadError",
    "QualityRejectedDownloadError",
    "PersistentAcquisitionQueue",
    "CDSEProcessBandDownloader",
]

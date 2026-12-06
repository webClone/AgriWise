"""Persistent SQLite WAL Historical Acquisition Queue & CDSE Process Band Downloader (ASMAE V4.5-A / V4.5-C).

Provides:
  1. ``PersistentAcquisitionQueue``: durable SQLite WAL job queue with full
     4-part + namespace scoping (``tenant_id``, ``farm_id``, ``plot_id``,
     ``geometry_hash``, ``namespace``, ``scope_hash``), extraction identity
     fields (``extraction_id``, ``extraction_request_hash``,
     ``provider_request_hash``, ``materialized_dir``), renewable worker leases
     (``owner_token``, ``fencing_generation``, ``lease_expires_at``), CAS
     state transitions raising ``LeaseLostError`` on mismatch, lease-expiry
     recovery in ``requeue_stale_in_progress``, and post-download crash
     recovery via ``recover_downloaded_unadmitted_jobs()``.
  2. ``CDSEProcessBandDownloader``: downloads Sentinel-2 and Sentinel-1 physical
     band TIFFs via CDSE Sentinel Hub Process API (``/process/v1``), keyed and
     deduplicated strictly by deterministic physical extraction parameters
     (``extraction_id`` / ``extraction_request_hash``) rather than
     ``(sensor, provider_product_id)`` alone.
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

from services.agribrain.common.plot_namespace import (
    LeaseLostError,
    compute_domain_scope_hash,
    is_placeholder_identifier,
)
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
    OPERATOR_POLICY,
    render_native_process_operator,
)
from services.agribrain.layer05_asmae.history.physical_observation_store import (
    ContentAddressedObservationStore,
    ContentIntegrityError,
    _normalize_store_sensor,
    compute_extraction_id_from_hash,
    compute_extraction_request_hash,
    compute_parcel_observation_id,
)


STATUS_PENDING = "PENDING"
STATUS_IN_PROGRESS = "IN_PROGRESS"
STATUS_DOWNLOADED = "DOWNLOADED"
STATUS_VERIFIED = "VERIFIED"
STATUS_MATERIALIZED = "MATERIALIZED"
STATUS_QUALIFIED = "QUALIFIED"
STATUS_ADMITTED = "ADMITTED"
STATUS_SKIPPED_ALREADY_LOCAL = "SKIPPED_ALREADY_LOCAL"
STATUS_REJECTED_QUALITY = "REJECTED_QUALITY"
STATUS_FAILED_RETRYABLE = "FAILED_RETRYABLE"
STATUS_FAILED_TERMINAL = "FAILED_TERMINAL"

QUEUE_STATUSES: Tuple[str, ...] = (
    STATUS_PENDING,
    STATUS_IN_PROGRESS,
    STATUS_DOWNLOADED,
    STATUS_VERIFIED,
    STATUS_MATERIALIZED,
    STATUS_QUALIFIED,
    STATUS_ADMITTED,
    STATUS_SKIPPED_ALREADY_LOCAL,
    STATUS_REJECTED_QUALITY,
    STATUS_FAILED_RETRYABLE,
    STATUS_FAILED_TERMINAL,
)

_PRESERVED_TERMINAL_OR_ACTIVE_STATUSES = frozenset({
    STATUS_IN_PROGRESS,
    STATUS_DOWNLOADED,
    STATUS_VERIFIED,
    STATUS_MATERIALIZED,
    STATUS_QUALIFIED,
    STATUS_ADMITTED,
    STATUS_REJECTED_QUALITY,
    STATUS_FAILED_RETRYABLE,
    STATUS_FAILED_TERMINAL,
})

_POST_DOWNLOAD_UNADMITTED_STATUSES: Tuple[str, ...] = (
    STATUS_DOWNLOADED,
    STATUS_VERIFIED,
    STATUS_MATERIALIZED,
    STATUS_QUALIFIED,
)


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


def _compute_queue_scope_hash(
    tenant_id: str,
    farm_id: str,
    plot_id: str,
    geometry_hash: str,
    namespace: str = "default",
) -> str:
    t_id = str(tenant_id or "").strip()
    f_id = str(farm_id or "").strip()
    p_id = str(plot_id or "").strip()
    g_hash = str(geometry_hash or "").strip()
    ns = str(namespace or "default").strip() or "default"
    if (
        not is_placeholder_identifier(t_id)
        and not is_placeholder_identifier(f_id)
        and not is_placeholder_identifier(p_id)
        and not is_placeholder_identifier(g_hash)
    ):
        return compute_domain_scope_hash(t_id, f_id, p_id, g_hash, ns)
    canonical_key = json.dumps(
        [t_id, f_id, p_id, g_hash, ns],
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical_key.encode("utf-8")).hexdigest()


def _make_job_id(
    plot_id: str,
    geometry_hash: str,
    provider_product_id: str,
    *,
    scope_hash: str = "",
    tenant_id: str = "",
    farm_id: str = "",
    namespace: str = "default",
    extraction_id: Optional[str] = None,
) -> str:
    t_id = str(tenant_id or "").strip()
    f_id = str(farm_id or "").strip()
    ns = str(namespace or "default").strip() or "default"
    ext_id = str(extraction_id or "").strip()
    if not t_id and not f_id and ns == "default" and not ext_id and not scope_hash:
        raw = f"{plot_id}|{geometry_hash}|{provider_product_id}".encode("utf-8")
    elif not t_id and not f_id and ns == "default" and not ext_id:
        # Preserve legacy deterministic job_id for unscoped callers while still computing scope_hash
        raw = f"{plot_id}|{geometry_hash}|{provider_product_id}".encode("utf-8")
    else:
        eff_scope = scope_hash or _compute_queue_scope_hash(t_id, f_id, plot_id, geometry_hash, ns)
        raw = f"{eff_scope}|{provider_product_id}|{ext_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def _validate_owner_token_arg(owner_token: Any) -> str:
    if owner_token is None or isinstance(owner_token, (bool, dict, list, tuple, set)):
        raise LeaseLostError(f"invalid_owner_token:{owner_token!r}")
    tok = str(owner_token).strip()
    if not tok or tok.lower() in {"missing", "none", "null", "unknown"}:
        raise LeaseLostError(f"invalid_or_empty_owner_token:{owner_token!r}")
    return tok


def _validate_generation_arg(fencing_generation: Any) -> int:
    if fencing_generation is None or isinstance(fencing_generation, (bool, float)):
        raise LeaseLostError(f"invalid_fencing_generation:{fencing_generation!r}")
    try:
        gen = int(fencing_generation)
    except (TypeError, ValueError) as exc:
        raise LeaseLostError(f"invalid_fencing_generation:{fencing_generation!r}") from exc
    if gen < 0:
        raise LeaseLostError(f"invalid_negative_fencing_generation:{gen}")
    return gen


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

    _MIGRATION_COLUMNS: Tuple[Tuple[str, str], ...] = (
        ("tenant_id", "TEXT NOT NULL DEFAULT ''"),
        ("farm_id", "TEXT NOT NULL DEFAULT ''"),
        ("namespace", "TEXT NOT NULL DEFAULT 'default'"),
        ("scope_hash", "TEXT NOT NULL DEFAULT ''"),
        ("owner_token", "TEXT"),
        ("fencing_generation", "INTEGER NOT NULL DEFAULT 0"),
        ("lease_expires_at", "TEXT"),
        ("extraction_id", "TEXT"),
        ("extraction_request_hash", "TEXT"),
        ("provider_request_hash", "TEXT"),
        ("materialized_dir", "TEXT"),
    )

    def __init__(
        self,
        db_path: Path | str,
        *,
        default_tenant_id: str = "",
        default_farm_id: str = "",
        default_namespace: str = "default",
        default_geometry_hash: str = "",
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.default_tenant_id = str(default_tenant_id or "").strip()
        self.default_farm_id = str(default_farm_id or "").strip()
        self.default_namespace = str(default_namespace or "default").strip() or "default"
        self.default_geometry_hash = str(default_geometry_hash or "").strip()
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
                    tenant_id TEXT NOT NULL DEFAULT '',
                    farm_id TEXT NOT NULL DEFAULT '',
                    plot_id TEXT NOT NULL,
                    geometry_hash TEXT NOT NULL,
                    namespace TEXT NOT NULL DEFAULT 'default',
                    scope_hash TEXT NOT NULL DEFAULT '',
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
                    owner_token TEXT,
                    fencing_generation INTEGER NOT NULL DEFAULT 0,
                    lease_expires_at TEXT,
                    extraction_id TEXT,
                    extraction_request_hash TEXT,
                    provider_request_hash TEXT,
                    materialized_dir TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(scope_hash, provider_product_id, extraction_id)
                );
                """
            )
            existing_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(acquisition_jobs);").fetchall()
            }
            for col_name, col_def in self._MIGRATION_COLUMNS:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE acquisition_jobs ADD COLUMN {col_name} {col_def};")

            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_acq_jobs_claim ON acquisition_jobs (plot_id, status, priority_score DESC, acquisition_datetime ASC);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_acq_jobs_product ON acquisition_jobs (sensor, provider_product_id);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_acq_jobs_scope_claim ON acquisition_jobs (scope_hash, status, priority_score DESC, acquisition_datetime ASC);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_acq_jobs_lease ON acquisition_jobs (status, lease_expires_at);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_acq_jobs_tenant_plot ON acquisition_jobs (tenant_id, farm_id, plot_id, status);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_acq_jobs_extraction ON acquisition_jobs (extraction_id);"
            )
            conn.execute("COMMIT;")

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        keys = set(row.keys())
        return {
            "job_id": str(row["job_id"]),
            "tenant_id": str(row["tenant_id"] or "") if "tenant_id" in keys else "",
            "farm_id": str(row["farm_id"] or "") if "farm_id" in keys else "",
            "plot_id": str(row["plot_id"]),
            "geometry_hash": str(row["geometry_hash"]),
            "namespace": str(row["namespace"] or "default") if "namespace" in keys else "default",
            "scope_hash": str(row["scope_hash"] or "") if "scope_hash" in keys else "",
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
            "owner_token": row["owner_token"] if "owner_token" in keys else None,
            "fencing_generation": int(row["fencing_generation"] or 0) if "fencing_generation" in keys else 0,
            "lease_expires_at": row["lease_expires_at"] if "lease_expires_at" in keys else None,
            "extraction_id": row["extraction_id"] if "extraction_id" in keys else None,
            "extraction_request_hash": row["extraction_request_hash"] if "extraction_request_hash" in keys else None,
            "provider_request_hash": row["provider_request_hash"] if "provider_request_hash" in keys else None,
            "materialized_dir": row["materialized_dir"] if "materialized_dir" in keys else None,
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def _resolve_scope(
        self,
        plot_id: str,
        geometry_hash: Optional[str] = None,
        *,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        namespace: Optional[str] = None,
        scope_hash: Optional[str] = None,
    ) -> Tuple[str, str, str, str, str, str]:
        t_id = str(tenant_id if tenant_id is not None else self.default_tenant_id).strip()
        f_id = str(farm_id if farm_id is not None else self.default_farm_id).strip()
        p_id = str(plot_id or "").strip()
        g_hash = str(geometry_hash if geometry_hash is not None else self.default_geometry_hash).strip()
        ns = str(namespace if namespace is not None else self.default_namespace).strip() or "default"
        eff_scope = str(scope_hash or "").strip()
        if not eff_scope and (p_id or t_id or f_id or g_hash):
            eff_scope = _compute_queue_scope_hash(t_id, f_id, p_id, g_hash, ns)
        return t_id, f_id, p_id, g_hash, ns, eff_scope

    def enqueue_from_manifest(
        self,
        plot_id: str,
        geometry_hash: str,
        manifest: Mapping[str, Any],
        *,
        local_scene_ids: Iterable[str] = (),
        observation_store: Optional[ContentAddressedObservationStore] = None,
        max_s2_cloud_cover: float = 95.0,
        max_attempts: int = 4,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        namespace: Optional[str] = None,
        scope_hash: Optional[str] = None,
        extraction_id: Optional[str] = None,
        extraction_request_hash: Optional[str] = None,
        provider_request_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Idempotently enqueue manifest items with historical-year & gap-size priority scoring."""
        t_id, f_id, p_id, g_hash, ns, eff_scope = self._resolve_scope(
            plot_id,
            geometry_hash,
            tenant_id=tenant_id,
            farm_id=farm_id,
            namespace=namespace,
            scope_hash=scope_hash,
        )
        raw_items = manifest.get("items", []) if isinstance(manifest, Mapping) else []
        manifest_sha = str(manifest.get("manifest_sha256") or "") if isinstance(manifest, Mapping) else ""
        local_keys = {_canonical_scene_key(x) for x in (local_scene_ids or ()) if str(x or "").strip()}
        eff_max_attempts = max(1, int(max_attempts))

        prepared: List[Dict[str, Any]] = []
        seen_keys: set[Tuple[str, str]] = set()
        for it in raw_items or ():
            if not isinstance(it, Mapping):
                continue
            scene_id = str(it.get("scene_id") or it.get("provider_product_id") or "").strip()
            pid = str(it.get("provider_product_id") or scene_id).strip()
            item_ext_id = str(it.get("extraction_id") or extraction_id or "").strip() or None
            item_req_hash = str(it.get("extraction_request_hash") or extraction_request_hash or "").strip() or None
            item_prov_hash = str(it.get("provider_request_hash") or provider_request_hash or "").strip() or None
            dedup_k = (pid, item_ext_id or "")
            if not pid or dedup_k in seen_keys:
                continue
            seen_keys.add(dedup_k)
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
                "extraction_id": item_ext_id,
                "extraction_request_hash": item_req_hash,
                "provider_request_hash": item_prov_hash,
            })

        prepared.sort(
            key=lambda r: (
                r["acq_dt"] if r["acq_dt"] is not None else datetime.max.replace(tzinfo=timezone.utc),
                r["provider_product_id"],
            )
        )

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
            cloud_penalty = -0.5 * float(rec["cloud_cover"]) if (rec["sensor"] == "sentinel2" and rec["cloud_cover"] is not None) else 0.0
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
                ext_id = rec["extraction_id"]
                job_id = _make_job_id(
                    p_id,
                    g_hash,
                    pid,
                    scope_hash=eff_scope,
                    tenant_id=t_id,
                    farm_id=f_id,
                    namespace=ns,
                    extraction_id=ext_id,
                )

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
                    """
                    SELECT job_id, status FROM acquisition_jobs
                    WHERE (
                        scope_hash = ?
                        OR (scope_hash = '' AND tenant_id = '' AND farm_id = '' AND plot_id = ? AND geometry_hash = ?)
                    )
                    AND provider_product_id = ?
                    AND COALESCE(extraction_id, '') = ?;
                    """,
                    (eff_scope, p_id, g_hash, pid, ext_id or ""),
                ).fetchone()

                if existing is not None:
                    already_present_count += 1
                    cur_status = str(existing["status"])
                    if cur_status == STATUS_PENDING and is_local:
                        conn.execute(
                            "UPDATE acquisition_jobs SET status = ?, updated_at = ? WHERE job_id = ?;",
                            (STATUS_SKIPPED_ALREADY_LOCAL, now_iso, str(existing["job_id"])),
                        )
                        skipped_already_local_count += 1
                    continue

                if ext_id:
                    unextracted = conn.execute(
                        """
                        SELECT job_id, status FROM acquisition_jobs
                        WHERE (
                            scope_hash = ?
                            OR (scope_hash = '' AND tenant_id = '' AND farm_id = '' AND plot_id = ? AND geometry_hash = ?)
                        )
                        AND provider_product_id = ?
                        AND COALESCE(extraction_id, '') = ''
                        AND status IN (?, ?)
                        ORDER BY created_at ASC
                        LIMIT 1;
                        """,
                        (eff_scope, p_id, g_hash, pid, STATUS_PENDING, STATUS_FAILED_RETRYABLE),
                    ).fetchone()
                    if unextracted is not None:
                        already_present_count += 1
                        cur_status = str(unextracted["status"])
                        next_status = cur_status
                        last_err_update: Optional[str] = None
                        if cur_status == STATUS_PENDING and is_local:
                            next_status = STATUS_SKIPPED_ALREADY_LOCAL
                            skipped_already_local_count += 1
                        elif cur_status == STATUS_PENDING and is_cloud_rejected:
                            next_status = STATUS_REJECTED_QUALITY
                            last_err_update = "cloud_cover_exceeds_threshold"
                            rejected_quality_count += 1
                        conn.execute(
                            """
                            UPDATE acquisition_jobs
                            SET extraction_id = ?,
                                extraction_request_hash = COALESCE(?, extraction_request_hash),
                                provider_request_hash = COALESCE(?, provider_request_hash),
                                manifest_sha256 = COALESCE(?, manifest_sha256),
                                status = ?,
                                last_error = COALESCE(?, last_error),
                                updated_at = ?
                            WHERE job_id = ?;
                            """,
                            (
                                ext_id,
                                rec["extraction_request_hash"],
                                rec["provider_request_hash"],
                                manifest_sha or None,
                                next_status,
                                last_err_update,
                                now_iso,
                                str(unextracted["job_id"]),
                            ),
                        )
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

                _ = observation_store

                conn.execute(
                    """
                    INSERT INTO acquisition_jobs (
                        job_id, tenant_id, farm_id, plot_id, geometry_hash, namespace, scope_hash,
                        sensor, provider_product_id, scene_id,
                        acquisition_datetime, cloud_cover, collection, priority_score,
                        status, attempts, max_attempts, last_error, bytes_downloaded,
                        content_sha256, manifest_sha256,
                        owner_token, fencing_generation, lease_expires_at,
                        extraction_id, extraction_request_hash, provider_request_hash, materialized_dir,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 0, NULL, ?, NULL, 0, NULL, ?, ?, ?, NULL, ?, ?);
                    """,
                    (
                        job_id,
                        t_id,
                        f_id,
                        p_id,
                        g_hash,
                        ns,
                        eff_scope,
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
                        ext_id,
                        rec["extraction_request_hash"],
                        rec["provider_request_hash"],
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
            "tenant_id": t_id,
            "farm_id": f_id,
            "plot_id": p_id,
            "geometry_hash": g_hash,
            "namespace": ns,
            "scope_hash": eff_scope,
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
        plot_id: str = "",
        *,
        limit: int = 10,
        geometry_hash: Optional[str] = None,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        namespace: Optional[str] = None,
        scope_hash: Optional[str] = None,
        owner_token: Optional[str] = None,
        fencing_generation: Optional[int] = None,
        lease_ttl_seconds: float = 300.0,
    ) -> List[Dict[str, Any]]:
        """Atomically claim up to ``limit`` eligible PENDING/FAILED_RETRYABLE jobs as IN_PROGRESS with lease & fencing."""
        p_id = str(plot_id or "").strip()
        eff_scope = str(scope_hash or "").strip()
        eff_limit = max(0, int(limit))
        if (not p_id and not eff_scope) or eff_limit == 0:
            return []

        eff_owner: Optional[str] = None
        if owner_token is not None:
            eff_owner = _validate_owner_token_arg(owner_token)
        eff_gen: Optional[int] = None
        if fencing_generation is not None:
            eff_gen = _validate_generation_arg(fencing_generation)

        eff_tenant = str(tenant_id if tenant_id is not None else self.default_tenant_id).strip()
        eff_farm = str(farm_id if farm_id is not None else self.default_farm_id).strip()
        eff_ns = str(namespace if namespace is not None else "").strip()
        eff_gh = str(geometry_hash if geometry_hash is not None else "").strip()

        clauses: List[str] = ["status IN (?, ?)", "attempts < max_attempts"]
        params: List[Any] = [STATUS_PENDING, STATUS_FAILED_RETRYABLE]
        if eff_scope:
            clauses.append("scope_hash = ?")
            params.append(eff_scope)
        else:
            if p_id:
                clauses.append("plot_id = ?")
                params.append(p_id)
            if eff_gh:
                clauses.append("geometry_hash = ?")
                params.append(eff_gh)
            if eff_tenant:
                clauses.append("tenant_id = ?")
                params.append(eff_tenant)
            if eff_farm:
                clauses.append("farm_id = ?")
                params.append(eff_farm)
            if eff_ns:
                clauses.append("namespace = ?")
                params.append(eff_ns)

        where_sql = " AND ".join(clauses)
        now_dt = _utc_now()
        now_iso = now_dt.isoformat().replace("+00:00", "Z")
        lease_exp_iso = (now_dt + timedelta(seconds=max(0.0, float(lease_ttl_seconds)))).isoformat().replace("+00:00", "Z")

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            rows = conn.execute(
                f"""
                SELECT job_id, fencing_generation FROM acquisition_jobs
                WHERE {where_sql}
                ORDER BY priority_score DESC, acquisition_datetime ASC, provider_product_id ASC
                LIMIT ?;
                """,
                [*params, eff_limit],
            ).fetchall()

            job_ids = [str(r["job_id"]) for r in rows]
            if not job_ids:
                conn.execute("COMMIT;")
                return []

            if eff_gen is not None:
                for r in rows:
                    cur_gen = int(r["fencing_generation"] or 0)
                    if eff_gen <= cur_gen:
                        conn.execute("ROLLBACK;")
                        raise LeaseLostError(
                            f"stale_or_regressive_fencing_generation:{eff_gen}<={cur_gen}"
                        )

            for r in rows:
                j_id = str(r["job_id"])
                cur_gen = int(r["fencing_generation"] or 0)
                if eff_owner is not None:
                    next_gen = eff_gen if eff_gen is not None else (cur_gen + 1)
                    conn.execute(
                        """
                        UPDATE acquisition_jobs
                        SET status = ?, attempts = attempts + 1,
                            owner_token = ?, fencing_generation = ?, lease_expires_at = ?,
                            updated_at = ?
                        WHERE job_id = ? AND status IN (?, ?);
                        """,
                        (
                            STATUS_IN_PROGRESS,
                            eff_owner,
                            next_gen,
                            lease_exp_iso,
                            now_iso,
                            j_id,
                            STATUS_PENDING,
                            STATUS_FAILED_RETRYABLE,
                        ),
                    )
                elif eff_gen is not None:
                    conn.execute(
                        """
                        UPDATE acquisition_jobs
                        SET status = ?, attempts = attempts + 1,
                            fencing_generation = ?, lease_expires_at = ?,
                            updated_at = ?
                        WHERE job_id = ? AND status IN (?, ?);
                        """,
                        (
                            STATUS_IN_PROGRESS,
                            eff_gen,
                            lease_exp_iso,
                            now_iso,
                            j_id,
                            STATUS_PENDING,
                            STATUS_FAILED_RETRYABLE,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE acquisition_jobs
                        SET status = ?, attempts = attempts + 1,
                            lease_expires_at = ?, updated_at = ?
                        WHERE job_id = ? AND status IN (?, ?);
                        """,
                        (
                            STATUS_IN_PROGRESS,
                            lease_exp_iso,
                            now_iso,
                            j_id,
                            STATUS_PENDING,
                            STATUS_FAILED_RETRYABLE,
                        ),
                    )

            placeholders = ",".join("?" for _ in job_ids)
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

    def renew_job_lease(
        self,
        job_id: str,
        owner_token: str,
        fencing_generation: int,
        lease_ttl_seconds: float = 300.0,
    ) -> Dict[str, Any]:
        """Renew lease_expires_at via strict CAS on (job_id, IN_PROGRESS, owner_token, fencing_generation)."""
        tok = _validate_owner_token_arg(owner_token)
        gen = _validate_generation_arg(fencing_generation)
        now_dt = _utc_now()
        now_iso = now_dt.isoformat().replace("+00:00", "Z")
        new_exp_iso = (now_dt + timedelta(seconds=max(0.0, float(lease_ttl_seconds)))).isoformat().replace("+00:00", "Z")

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT * FROM acquisition_jobs WHERE job_id = ?;",
                (str(job_id),),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                raise LeaseLostError(f"job_not_found:{job_id}")
            if str(row["status"]) != STATUS_IN_PROGRESS:
                conn.execute("ROLLBACK;")
                raise LeaseLostError(
                    f"job_not_in_progress:job_id={job_id},status={row['status']}"
                )
            if str(row["owner_token"] or "") != tok or int(row["fencing_generation"] or 0) != gen:
                conn.execute("ROLLBACK;")
                raise LeaseLostError(
                    f"job_lease_owner_or_generation_mismatch:job_id={job_id}"
                )
            exp_dt = _parse_utc_dt(row["lease_expires_at"])
            if exp_dt is not None and exp_dt <= now_dt:
                conn.execute("ROLLBACK;")
                raise LeaseLostError(
                    f"job_lease_expired:job_id={job_id},lease_expires_at={row['lease_expires_at']}"
                )
            cur = conn.execute(
                """
                UPDATE acquisition_jobs
                SET lease_expires_at = ?, updated_at = ?
                WHERE job_id = ? AND status = ? AND owner_token = ? AND fencing_generation = ?;
                """,
                (new_exp_iso, now_iso, str(job_id), STATUS_IN_PROGRESS, tok, gen),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK;")
                raise LeaseLostError(f"job_lease_cas_failed:{job_id}")
            updated = conn.execute(
                "SELECT * FROM acquisition_jobs WHERE job_id = ?;",
                (str(job_id),),
            ).fetchone()
            conn.execute("COMMIT;")
        return self._row_to_dict(updated)

    def requeue_stale_in_progress(self, max_age_seconds: Optional[float] = None) -> int:
        """Recover stale IN_PROGRESS jobs whose ``lease_expires_at <= now`` (or legacy fallback age)."""
        now_dt = _utc_now()
        now_iso = now_dt.isoformat().replace("+00:00", "Z")
        force_age_zero = max_age_seconds is not None and float(max_age_seconds) <= 0.0
        eff_max_age = 1800.0 if max_age_seconds is None else max(0.0, float(max_age_seconds))
        cutoff_dt = now_dt - timedelta(seconds=eff_max_age)
        updated = 0
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            rows = conn.execute(
                """
                SELECT job_id, updated_at, lease_expires_at, attempts, max_attempts, last_error
                FROM acquisition_jobs
                WHERE status = ?;
                """,
                (STATUS_IN_PROGRESS,),
            ).fetchall()
            for r in rows:
                exp_dt = _parse_utc_dt(r["lease_expires_at"])
                upd_dt = _parse_utc_dt(r["updated_at"])
                is_stale = False
                if exp_dt is not None:
                    if exp_dt <= now_dt:
                        is_stale = True
                    elif force_age_zero and (upd_dt is None or upd_dt <= cutoff_dt):
                        is_stale = True
                else:
                    if upd_dt is None or upd_dt <= cutoff_dt:
                        is_stale = True

                if not is_stale:
                    continue

                attempts = int(r["attempts"] or 0)
                max_attempts = int(r["max_attempts"] or 4)
                new_status = STATUS_FAILED_RETRYABLE if attempts < max_attempts else STATUS_FAILED_TERMINAL
                err = r["last_error"] or "stale_in_progress_lease_expired"
                conn.execute(
                    """
                    UPDATE acquisition_jobs
                    SET status = ?, last_error = ?, owner_token = NULL, lease_expires_at = NULL, updated_at = ?
                    WHERE job_id = ? AND status = ?;
                    """,
                    (new_status, err, now_iso, str(r["job_id"]), STATUS_IN_PROGRESS),
                )
                updated += 1
            conn.execute("COMMIT;")
        return updated

    def _transition_job_cas(
        self,
        job_id: str,
        *,
        new_status: Optional[str],
        allowed_from_statuses: Tuple[str, ...],
        owner_token: Optional[str] = None,
        fencing_generation: Optional[int] = None,
        set_clauses: Sequence[Tuple[str, Any]] = (),
        clear_lease: bool = False,
        clear_owner: bool = False,
        dynamic_status_fn: Optional[Callable[[sqlite3.Row], str]] = None,
    ) -> str:
        now_dt = _utc_now()
        now_iso = now_dt.isoformat().replace("+00:00", "Z")
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT * FROM acquisition_jobs WHERE job_id = ?;",
                (str(job_id),),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                raise LeaseLostError(f"job_not_found:{job_id}")

            cur_status = str(row["status"])
            row_owner = row["owner_token"]
            row_gen = int(row["fencing_generation"] or 0)
            has_owner = row_owner is not None and str(row_owner).strip() != ""
            has_gen = row_gen > 0
            is_fenced = has_owner or has_gen

            if is_fenced:
                if has_owner:
                    if owner_token is None or str(owner_token).strip() != str(row_owner).strip():
                        conn.execute("ROLLBACK;")
                        raise LeaseLostError(
                            f"job_owner_token_mismatch:job_id={job_id}"
                        )
                elif owner_token is not None:
                    conn.execute("ROLLBACK;")
                    raise LeaseLostError(f"job_has_no_owner_token:job_id={job_id}")

                if fencing_generation is None:
                    conn.execute("ROLLBACK;")
                    raise LeaseLostError(
                        f"fencing_generation_required_for_leased_job:job_id={job_id}"
                    )
                cand_gen = _validate_generation_arg(fencing_generation)
                if cand_gen != row_gen:
                    conn.execute("ROLLBACK;")
                    raise LeaseLostError(
                        f"job_fencing_generation_mismatch:job_id={job_id},expected={row_gen},actual={cand_gen}"
                    )
                if cur_status == STATUS_IN_PROGRESS and row["lease_expires_at"]:
                    exp_dt = _parse_utc_dt(row["lease_expires_at"])
                    if exp_dt is not None and exp_dt <= now_dt:
                        conn.execute("ROLLBACK;")
                        raise LeaseLostError(
                            f"job_lease_expired:job_id={job_id},lease_expires_at={row['lease_expires_at']}"
                        )
            else:
                if owner_token is not None or fencing_generation is not None:
                    conn.execute("ROLLBACK;")
                    raise LeaseLostError(
                        f"unfenced_job_rejects_owner_or_generation_claim:job_id={job_id}"
                    )

            if cur_status not in allowed_from_statuses:
                conn.execute("ROLLBACK;")
                raise LeaseLostError(
                    f"invalid_job_status_for_transition:job_id={job_id},status={cur_status},allowed={allowed_from_statuses}"
                )

            target_ext_id: Optional[str] = None
            for col_expr, val in set_clauses:
                col_name = col_expr.split("=", 1)[0].strip().lower()
                if col_name == "extraction_id":
                    eff_ext = (
                        val
                        if ("coalesce" not in col_expr.lower() or val is not None)
                        else row["extraction_id"]
                    )
                    if eff_ext is not None:
                        target_ext_id = str(eff_ext)

            if target_ext_id is not None:
                colliding_rows = conn.execute(
                    """
                    SELECT job_id, status, attempts, owner_token
                    FROM acquisition_jobs
                    WHERE scope_hash = ?
                      AND provider_product_id = ?
                      AND extraction_id = ?
                      AND job_id != ?;
                    """,
                    (
                        str(row["scope_hash"] or ""),
                        str(row["provider_product_id"]),
                        target_ext_id,
                        str(job_id),
                    ),
                ).fetchall()
                for col_row in colliding_rows:
                    col_id = str(col_row["job_id"])
                    col_status = str(col_row["status"])
                    col_attempts = int(col_row["attempts"] or 0)
                    col_owner = col_row["owner_token"]
                    is_unstarted_dup = (
                        col_status in (STATUS_PENDING, STATUS_SKIPPED_ALREADY_LOCAL)
                        and col_attempts == 0
                        and (col_owner is None or str(col_owner).strip() == "")
                    )
                    if is_unstarted_dup:
                        del_cur = conn.execute(
                            """
                            DELETE FROM acquisition_jobs
                            WHERE job_id = ? AND status IN (?, ?) AND COALESCE(owner_token, '') = '';
                            """,
                            (col_id, STATUS_PENDING, STATUS_SKIPPED_ALREADY_LOCAL),
                        )
                        if del_cur.rowcount != 1:
                            conn.execute("ROLLBACK;")
                            raise LeaseLostError(
                                f"extraction_id_collision_cleanup_failed:job_id={job_id},colliding_job_id={col_id}"
                            )
                    else:
                        conn.execute("ROLLBACK;")
                        raise LeaseLostError(
                            f"extraction_id_collision:job_id={job_id},colliding_job_id={col_id},colliding_status={col_status},extraction_id={target_ext_id}"
                        )

            eff_new_status = dynamic_status_fn(row) if dynamic_status_fn is not None else str(new_status)
            assignments: List[str] = ["status = ?", "updated_at = ?"]
            assign_params: List[Any] = [eff_new_status, now_iso]
            for col_expr, val in set_clauses:
                assignments.append(col_expr)
                assign_params.append(val)
            if clear_lease:
                assignments.append("lease_expires_at = NULL")
            if clear_owner:
                assignments.append("owner_token = NULL")

            if is_fenced:
                if has_owner:
                    where_sql = "job_id = ? AND status = ? AND owner_token = ? AND fencing_generation = ?"
                    where_params: List[Any] = [str(job_id), cur_status, str(row_owner), row_gen]
                else:
                    where_sql = "job_id = ? AND status = ? AND owner_token IS NULL AND fencing_generation = ?"
                    where_params = [str(job_id), cur_status, row_gen]
            else:
                where_sql = "job_id = ? AND status = ?"
                where_params = [str(job_id), cur_status]

            try:
                cur = conn.execute(
                    f"UPDATE acquisition_jobs SET {', '.join(assignments)} WHERE {where_sql};",
                    [*assign_params, *where_params],
                )
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK;")
                raise LeaseLostError(f"job_cas_integrity_conflict:job_id={job_id}:{exc}") from exc
            if cur.rowcount != 1:
                conn.execute("ROLLBACK;")
                raise LeaseLostError(f"job_cas_transition_conflict:job_id={job_id}")
            conn.execute("COMMIT;")
        return eff_new_status

    def mark_downloaded(
        self,
        job_id: str,
        *,
        bytes_downloaded: int = 0,
        content_sha256: Optional[str] = None,
        extraction_id: Optional[str] = None,
        extraction_request_hash: Optional[str] = None,
        provider_request_hash: Optional[str] = None,
        materialized_dir: Optional[str] = None,
        owner_token: Optional[str] = None,
        fencing_generation: Optional[int] = None,
    ) -> None:
        self._transition_job_cas(
            job_id,
            new_status=STATUS_DOWNLOADED,
            allowed_from_statuses=(STATUS_IN_PROGRESS,),
            owner_token=owner_token,
            fencing_generation=fencing_generation,
            set_clauses=(
                ("bytes_downloaded = ?", max(0, int(bytes_downloaded))),
                ("content_sha256 = COALESCE(?, content_sha256)", content_sha256),
                ("extraction_id = COALESCE(?, extraction_id)", extraction_id),
                ("extraction_request_hash = COALESCE(?, extraction_request_hash)", extraction_request_hash),
                ("provider_request_hash = COALESCE(?, provider_request_hash)", provider_request_hash),
                ("materialized_dir = COALESCE(?, materialized_dir)", materialized_dir),
                ("last_error = ?", None),
            ),
        )

    def set_materialized_dir(
        self,
        job_id: str,
        materialized_dir: str,
        *,
        owner_token: Optional[str] = None,
        fencing_generation: Optional[int] = None,
    ) -> None:
        """Record materialized_dir on an already-CAS-downloaded job without altering DOWNLOADED status."""
        self._transition_job_cas(
            job_id,
            new_status=None,
            dynamic_status_fn=lambda r: str(r["status"]),
            allowed_from_statuses=(STATUS_DOWNLOADED, STATUS_VERIFIED, STATUS_MATERIALIZED),
            owner_token=owner_token,
            fencing_generation=fencing_generation,
            set_clauses=(("materialized_dir = ?", str(materialized_dir)),),
        )

    def mark_verified(
        self,
        job_id: str,
        *,
        content_sha256: Optional[str] = None,
        extraction_id: Optional[str] = None,
        extraction_request_hash: Optional[str] = None,
        owner_token: Optional[str] = None,
        fencing_generation: Optional[int] = None,
    ) -> None:
        self._transition_job_cas(
            job_id,
            new_status=STATUS_VERIFIED,
            allowed_from_statuses=(STATUS_IN_PROGRESS, STATUS_DOWNLOADED),
            owner_token=owner_token,
            fencing_generation=fencing_generation,
            set_clauses=(
                ("content_sha256 = COALESCE(?, content_sha256)", content_sha256),
                ("extraction_id = COALESCE(?, extraction_id)", extraction_id),
                ("extraction_request_hash = COALESCE(?, extraction_request_hash)", extraction_request_hash),
                ("last_error = ?", None),
            ),
        )

    def mark_materialized(
        self,
        job_id: str,
        *,
        materialized_dir: str,
        content_sha256: Optional[str] = None,
        extraction_id: Optional[str] = None,
        owner_token: Optional[str] = None,
        fencing_generation: Optional[int] = None,
    ) -> None:
        self._transition_job_cas(
            job_id,
            new_status=STATUS_MATERIALIZED,
            allowed_from_statuses=(STATUS_IN_PROGRESS, STATUS_DOWNLOADED, STATUS_VERIFIED),
            owner_token=owner_token,
            fencing_generation=fencing_generation,
            set_clauses=(
                ("materialized_dir = ?", str(materialized_dir)),
                ("content_sha256 = COALESCE(?, content_sha256)", content_sha256),
                ("extraction_id = COALESCE(?, extraction_id)", extraction_id),
                ("last_error = ?", None),
            ),
        )

    def mark_qualified(
        self,
        job_id: str,
        *,
        content_sha256: Optional[str] = None,
        owner_token: Optional[str] = None,
        fencing_generation: Optional[int] = None,
    ) -> None:
        self._transition_job_cas(
            job_id,
            new_status=STATUS_QUALIFIED,
            allowed_from_statuses=(STATUS_IN_PROGRESS, STATUS_DOWNLOADED, STATUS_VERIFIED, STATUS_MATERIALIZED),
            owner_token=owner_token,
            fencing_generation=fencing_generation,
            set_clauses=(
                ("content_sha256 = COALESCE(?, content_sha256)", content_sha256),
                ("last_error = ?", None),
            ),
        )

    def mark_admitted(
        self,
        job_id: str,
        *,
        content_sha256: Optional[str] = None,
        materialized_dir: Optional[str] = None,
        owner_token: Optional[str] = None,
        fencing_generation: Optional[int] = None,
    ) -> None:
        self._transition_job_cas(
            job_id,
            new_status=STATUS_ADMITTED,
            allowed_from_statuses=(
                STATUS_IN_PROGRESS,
                STATUS_DOWNLOADED,
                STATUS_VERIFIED,
                STATUS_MATERIALIZED,
                STATUS_QUALIFIED,
            ),
            owner_token=owner_token,
            fencing_generation=fencing_generation,
            set_clauses=(
                ("content_sha256 = COALESCE(?, content_sha256)", content_sha256),
                ("materialized_dir = COALESCE(?, materialized_dir)", materialized_dir),
                ("last_error = ?", None),
            ),
            clear_lease=True,
        )

    def mark_rejected_quality(
        self,
        job_id: str,
        reason: str,
        *,
        owner_token: Optional[str] = None,
        fencing_generation: Optional[int] = None,
    ) -> None:
        self._transition_job_cas(
            job_id,
            new_status=STATUS_REJECTED_QUALITY,
            allowed_from_statuses=(
                STATUS_IN_PROGRESS,
                STATUS_DOWNLOADED,
                STATUS_VERIFIED,
                STATUS_MATERIALIZED,
            ),
            owner_token=owner_token,
            fencing_generation=fencing_generation,
            set_clauses=(("last_error = ?", str(reason)),),
            clear_lease=True,
            clear_owner=True,
        )

    def mark_failed(
        self,
        job_id: str,
        error: str,
        *,
        retryable: bool = True,
        owner_token: Optional[str] = None,
        fencing_generation: Optional[int] = None,
    ) -> str:
        def _next_fail_status(row: sqlite3.Row) -> str:
            attempts = int(row["attempts"] or 0)
            max_attempts = int(row["max_attempts"] or 4)
            return (
                STATUS_FAILED_RETRYABLE
                if (bool(retryable) and attempts < max_attempts)
                else STATUS_FAILED_TERMINAL
            )

        return self._transition_job_cas(
            job_id,
            new_status=None,
            allowed_from_statuses=(
                STATUS_IN_PROGRESS,
                STATUS_DOWNLOADED,
                STATUS_VERIFIED,
                STATUS_MATERIALIZED,
            ),
            owner_token=owner_token,
            fencing_generation=fencing_generation,
            set_clauses=(("last_error = ?", str(error)),),
            clear_lease=True,
            clear_owner=True,
            dynamic_status_fn=_next_fail_status,
        )

    def recover_downloaded_unadmitted_jobs(
        self,
        *,
        plot_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        scope_hash: Optional[str] = None,
        observation_store: Optional[ContentAddressedObservationStore] = None,
        requeue_missing: bool = True,
        owner_token: Optional[str] = None,
        fencing_generation: Optional[int] = None,
        lease_ttl_seconds: float = 300.0,
    ) -> Dict[str, Any]:
        """Recover jobs stuck between DOWNLOADED and ADMITTED after a worker crash."""
        eff_owner = _validate_owner_token_arg(owner_token) if owner_token is not None else None
        eff_gen = _validate_generation_arg(fencing_generation) if fencing_generation is not None else None

        clauses: List[str] = [
            f"status IN ({','.join('?' for _ in _POST_DOWNLOAD_UNADMITTED_STATUSES)})"
        ]
        params: List[Any] = list(_POST_DOWNLOAD_UNADMITTED_STATUSES)
        if scope_hash is not None and str(scope_hash).strip():
            clauses.append("scope_hash = ?")
            params.append(str(scope_hash).strip())
        if tenant_id is not None and str(tenant_id).strip():
            clauses.append("tenant_id = ?")
            params.append(str(tenant_id).strip())
        if farm_id is not None and str(farm_id).strip():
            clauses.append("farm_id = ?")
            params.append(str(farm_id).strip())
        if plot_id is not None and str(plot_id).strip():
            clauses.append("plot_id = ?")
            params.append(str(plot_id).strip())

        now_dt = _utc_now()
        now_iso = now_dt.isoformat().replace("+00:00", "Z")
        exp_iso = (now_dt + timedelta(seconds=max(0.0, float(lease_ttl_seconds)))).isoformat().replace("+00:00", "Z")

        recoverable_jobs: List[Dict[str, Any]] = []
        requeued_count = 0
        terminal_count = 0

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            rows = conn.execute(
                f"""
                SELECT * FROM acquisition_jobs
                WHERE {' AND '.join(clauses)}
                ORDER BY priority_score DESC, acquisition_datetime ASC;
                """,
                params,
            ).fetchall()

            for r in rows:
                j_id = str(r["job_id"])
                cur_owner = str(r["owner_token"] or "").strip()
                cur_gen = int(r["fencing_generation"] or 0)
                raw_lease_exp = r["lease_expires_at"]
                lease_exp_str = str(raw_lease_exp or "").strip()
                exp_dt = _parse_utc_dt(raw_lease_exp)
                lease_unexpired = (
                    (exp_dt > now_dt)
                    if exp_dt is not None
                    else (bool(lease_exp_str) and lease_exp_str > now_iso)
                )
                if cur_owner and lease_unexpired and (eff_owner is None or cur_owner != eff_owner):
                    continue

                if eff_gen is not None and eff_gen <= cur_gen:
                    conn.execute("ROLLBACK;")
                    raise LeaseLostError(
                        f"stale_or_regressive_fencing_generation:{eff_gen}<={cur_gen}"
                    )

                blob_valid = True
                validation_err = ""
                if observation_store is not None:
                    ext_id = r["extraction_id"]
                    eff_ext_id = str(ext_id).strip() if ext_id is not None and str(ext_id).strip() else None
                    ext_req_hash = r["extraction_request_hash"] if "extraction_request_hash" in r.keys() else None
                    eff_ext_req_hash = (
                        str(ext_req_hash).strip()
                        if (eff_ext_id is None and ext_req_hash is not None and str(ext_req_hash).strip())
                        else None
                    )
                    prod = observation_store.get_product(
                        str(r["sensor"]),
                        str(r["provider_product_id"]),
                        extraction_id=eff_ext_id,
                        extraction_request_hash=eff_ext_req_hash,
                    )
                    if prod is None:
                        blob_valid = False
                        validation_err = "crash_recovery_missing_observation_product"
                    else:
                        try:
                            checksums = observation_store._verify_blob_dir(Path(prod["blob_dir"]))
                            if r["content_sha256"] and str(r["content_sha256"]).strip().lower() != str(prod["content_sha256"]).lower():
                                raise ContentIntegrityError("crash_recovery_content_sha256_mismatch")
                            if r["materialized_dir"] and Path(str(r["materialized_dir"])).exists():
                                observation_store._validate_existing_materialized_dir(
                                    Path(str(r["materialized_dir"])), checksums, prod
                                )
                        except Exception as exc:
                            blob_valid = False
                            validation_err = f"crash_recovery_invalid_blob:{type(exc).__name__}:{exc}"

                if not blob_valid and requeue_missing:
                    attempts = int(r["attempts"] or 0)
                    max_attempts = int(r["max_attempts"] or 4)
                    next_st = STATUS_FAILED_RETRYABLE if attempts < max_attempts else STATUS_FAILED_TERMINAL
                    conn.execute(
                        """
                        UPDATE acquisition_jobs
                        SET status = ?, last_error = ?, owner_token = NULL, lease_expires_at = NULL, updated_at = ?
                        WHERE job_id = ?;
                        """,
                        (next_st, validation_err, now_iso, j_id),
                    )
                    if next_st == STATUS_FAILED_TERMINAL:
                        terminal_count += 1
                    else:
                        requeued_count += 1
                    continue

                if eff_owner is not None:
                    next_gen = eff_gen if eff_gen is not None else (cur_gen + 1)
                    conn.execute(
                        """
                        UPDATE acquisition_jobs
                        SET owner_token = ?, fencing_generation = ?, lease_expires_at = ?, updated_at = ?
                        WHERE job_id = ?;
                        """,
                        (eff_owner, next_gen, exp_iso, now_iso, j_id),
                    )
                    refreshed = conn.execute(
                        "SELECT * FROM acquisition_jobs WHERE job_id = ?;",
                        (j_id,),
                    ).fetchone()
                    recoverable_jobs.append(self._row_to_dict(refreshed))
                elif eff_gen is not None:
                    conn.execute(
                        """
                        UPDATE acquisition_jobs
                        SET fencing_generation = ?, lease_expires_at = ?, updated_at = ?
                        WHERE job_id = ?;
                        """,
                        (eff_gen, exp_iso, now_iso, j_id),
                    )
                    refreshed = conn.execute(
                        "SELECT * FROM acquisition_jobs WHERE job_id = ?;",
                        (j_id,),
                    ).fetchone()
                    recoverable_jobs.append(self._row_to_dict(refreshed))
                else:
                    recoverable_jobs.append(self._row_to_dict(r))

            conn.execute("COMMIT;")

        return {
            "total_unadmitted_found": len(rows),
            "recoverable_count": len(recoverable_jobs),
            "requeued_count": requeued_count,
            "terminal_count": terminal_count,
            "jobs": recoverable_jobs,
        }

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM acquisition_jobs WHERE job_id = ?;",
                (str(job_id),),
            ).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def get_queue_summary(
        self,
        plot_id: Optional[str] = None,
        *,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        namespace: Optional[str] = None,
        scope_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return status breakdown, by-sensor counts, by-year counts, and deduplication metrics."""
        clauses: List[str] = []
        params: List[Any] = []
        if scope_hash is not None and str(scope_hash).strip():
            clauses.append("scope_hash = ?")
            params.append(str(scope_hash).strip())
        else:
            if tenant_id is not None and str(tenant_id).strip():
                clauses.append("tenant_id = ?")
                params.append(str(tenant_id).strip())
            if farm_id is not None and str(farm_id).strip():
                clauses.append("farm_id = ?")
                params.append(str(farm_id).strip())
            if plot_id is not None and str(plot_id).strip():
                clauses.append("plot_id = ?")
                params.append(str(plot_id).strip())
            if geometry_hash is not None and str(geometry_hash).strip():
                clauses.append("geometry_hash = ?")
                params.append(str(geometry_hash).strip())
            if namespace is not None and str(namespace).strip():
                clauses.append("namespace = ?")
                params.append(str(namespace).strip())

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        # Scope global_totals by tenant_id/farm_id when provided so tenants never see cross-tenant counts
        tenant_clauses: List[str] = []
        tenant_params: List[Any] = []
        if tenant_id is not None and str(tenant_id).strip():
            tenant_clauses.append("tenant_id = ?")
            tenant_params.append(str(tenant_id).strip())
        if farm_id is not None and str(farm_id).strip():
            tenant_clauses.append("farm_id = ?")
            tenant_params.append(str(farm_id).strip())
        tenant_where = ("WHERE " + " AND ".join(tenant_clauses)) if tenant_clauses else ""

        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM acquisition_jobs {where_sql};",
                params,
            ).fetchall()

            global_totals = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_plot_entries,
                    COUNT(DISTINCT sensor || ':' || provider_product_id) AS unique_products_across_queue
                FROM acquisition_jobs {tenant_where};
                """,
                tenant_params,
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
            "tenant_id": str(tenant_id).strip() if tenant_id is not None and str(tenant_id).strip() else None,
            "farm_id": str(farm_id).strip() if farm_id is not None and str(farm_id).strip() else None,
            "plot_id": str(plot_id).strip() if plot_id is not None and str(plot_id).strip() else None,
            "geometry_hash": str(geometry_hash).strip() if geometry_hash is not None and str(geometry_hash).strip() else None,
            "scope_hash": str(scope_hash).strip() if scope_hash is not None and str(scope_hash).strip() else None,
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

    _DEFAULT_S2_BANDS: Tuple[str, ...] = (
        "B02", "B03", "B04", "B05", "B06", "B07", "B08", "B8A", "B11", "B12", "SCL", "DATAMASK",
    )
    _DEFAULT_S1_BANDS: Tuple[str, ...] = ("VV", "VH", "DATAMASK")

    def __init__(
        self,
        observation_store: ContentAddressedObservationStore,
        *,
        token_fn: Optional[Callable[[], str]] = None,
        http_post_fn: Optional[Callable[..., Any]] = None,
        timeout_seconds: float = 60.0,
        min_valid_fraction: float = 0.05,
        operator_version: str = OPERATOR_POLICY,
        resampling_method: str = "nearest",
    ) -> None:
        self.observation_store = observation_store
        self._token_fn = token_fn
        self._http_post_fn = http_post_fn
        self.timeout_seconds = max(5.0, float(timeout_seconds))
        self.min_valid_fraction = max(0.0, float(min_valid_fraction))
        self.operator_version = str(operator_version or OPERATOR_POLICY).strip()
        self.resampling_method = str(resampling_method or "nearest").strip().lower()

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

    @classmethod
    def _default_band_units(cls, sensor: str, band_names: Sequence[str]) -> Dict[str, str]:
        units: Dict[str, str] = {}
        for b in band_names:
            bu = str(b).strip().upper()
            if bu == "DATAMASK":
                units[bu] = "binary_mask"
            elif bu == "SCL":
                units[bu] = "classification"
            elif sensor == "S2":
                units[bu] = "reflectance"
            else:
                units[bu] = "linear_power"
        return units

    def materialize_downloaded_item(
        self,
        dl_out: Mapping[str, Any],
        target_root: Path,
    ) -> Path:
        """Materialize a previously put_product()-persisted item ONLY after CAS admission succeeds."""
        mat_args = dl_out.get("materialization_args")
        if not isinstance(mat_args, Mapping):
            raise ValueError("missing_materialization_args")
        return self.observation_store.materialize_for_plot(
            plot_id=str(mat_args["plot_id"]),
            geometry_hash=str(mat_args["geometry_hash"]),
            sensor=str(mat_args["sensor"]),
            provider_product_id=str(mat_args["provider_product_id"]),
            target_scene_store_dir=Path(target_root),
            tenant_id=str(mat_args.get("tenant_id") or ""),
            farm_id=str(mat_args.get("farm_id") or ""),
            extraction_id=str(mat_args["extraction_id"]),
            extraction_request_hash=str(mat_args["extraction_request_hash"]),
            acquisition_datetime=str(mat_args["acquisition_datetime"]),
            crs=str(mat_args["crs"]),
            affine_transform=list(mat_args["affine_transform"]),
            width=int(mat_args["width"]),
            height=int(mat_args["height"]),
            bbox=list(mat_args["bbox"]),
            pixel_resolution_m=float(mat_args["pixel_resolution_m"]),
            resampling_method=str(mat_args["resampling_method"]),
            operator_version=str(mat_args["operator_version"]),
            qa_policy=mat_args.get("qa_policy"),
        )

    def download_item(
        self,
        item: Mapping[str, Any],
        target_root: Path,
        *,
        polygon_geojson: Optional[Mapping[str, Any]] = None,
        plot_id: str = "",
        geometry_hash: str = "",
        tenant_id: str = "",
        farm_id: str = "",
        crs: Optional[str] = None,
        pixel_resolution_m: Optional[float] = None,
        resampling_method: Optional[str] = None,
        operator_version: Optional[str] = None,
        qa_policy: Optional[Any] = None,
        defer_materialization: bool = False,
    ) -> Dict[str, Any]:
        """Download or extraction-qualified deduplicate-materialize one S1/S2 scene into ``target_root``."""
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
        eff_tenant = str(tenant_id or item.get("tenant_id") or "").strip()
        eff_farm = str(farm_id or item.get("farm_id") or "").strip()

        # 1. Validate acquisition datetime and compute full physical extraction parameters BEFORE cache lookup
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

        raw_res = pixel_resolution_m if pixel_resolution_m is not None else item.get("pixel_resolution_m")
        eff_pixel_res_m = float(raw_res) if raw_res is not None else 10.0
        deg_step = 0.0001 * (eff_pixel_res_m / 10.0)
        lon_span = bbox[2] - bbox[0]
        lat_span = bbox[3] - bbox[1]
        W = max(8, min(512, int(round(lon_span / deg_step))))
        H = max(8, min(512, int(round(lat_span / deg_step))))
        transform = _build_affine_transform(bbox, W, H)
        ring = extract_polygon_ring(polygon_geojson)

        eff_crs = str(crs or item.get("crs") or "EPSG:4326").strip().upper()
        eff_resampling = str(resampling_method or item.get("resampling_method") or self.resampling_method).strip().lower()
        eff_op_version = str(operator_version or item.get("operator_version") or self.operator_version).strip()
        eff_qa_policy = qa_policy if qa_policy is not None else item.get("qa_policy")
        if eff_qa_policy is None:
            eff_qa_policy = {"min_valid_fraction": self.min_valid_fraction}

        default_bands = self._DEFAULT_S2_BANDS if sensor == "S2" else self._DEFAULT_S1_BANDS
        requested_bands = (
            tuple(str(b).strip().upper() for b in item["bands"])
            if isinstance(item.get("bands"), (list, tuple)) and item["bands"]
            else default_bands
        )
        requested_band_units = self._default_band_units(sensor, requested_bands)

        extraction_request_hash = compute_extraction_request_hash(
            sensor=sensor,
            provider_product_id=provider_product_id,
            acquisition_datetime=acq_iso,
            crs=eff_crs,
            affine_transform=transform,
            width=W,
            height=H,
            bbox=bbox,
            pixel_resolution_m=eff_pixel_res_m,
            bands=requested_bands,
            band_units=requested_band_units,
            resampling_method=eff_resampling,
            operator_version=eff_op_version,
            qa_policy=eff_qa_policy,
        )
        extraction_id = compute_extraction_id_from_hash(extraction_request_hash)

        # Build Process API payload deterministically so provider_request_hash is always known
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

        # 2. Extraction-qualified deduplication short-circuit: NEVER reuse by (sensor, provider_product_id) alone!
        existing = self.observation_store.get_product(
            sensor,
            provider_product_id,
            extraction_id=extraction_id,
            extraction_request_hash=extraction_request_hash,
            acquisition_datetime=acq_iso,
            crs=eff_crs,
            affine_transform=transform,
            width=W,
            height=H,
            bbox=bbox,
            pixel_resolution_m=eff_pixel_res_m,
            band_units=requested_band_units,
            resampling_method=eff_resampling,
            operator_version=eff_op_version,
            qa_policy=eff_qa_policy,
            require_exact_extraction=True,
        )
        mat_args = {
            "plot_id": eff_plot_id,
            "geometry_hash": eff_gh,
            "sensor": sensor,
            "provider_product_id": provider_product_id,
            "tenant_id": eff_tenant,
            "farm_id": eff_farm,
            "extraction_id": extraction_id,
            "extraction_request_hash": extraction_request_hash,
            "acquisition_datetime": acq_iso,
            "crs": eff_crs,
            "affine_transform": transform,
            "width": W,
            "height": H,
            "bbox": bbox,
            "pixel_resolution_m": eff_pixel_res_m,
            "resampling_method": eff_resampling,
            "operator_version": eff_op_version,
            "qa_policy": eff_qa_policy,
        }
        if existing is not None:
            mat_dir = None if defer_materialization else self.observation_store.materialize_for_plot(
                target_scene_store_dir=Path(target_root),
                **mat_args,
            )
            parcel_obs_id = compute_parcel_observation_id(
                tenant_id=eff_tenant,
                farm_id=eff_farm,
                plot_id=eff_plot_id,
                geometry_hash=eff_gh,
                extraction_id=extraction_id,
                content_sha256=str(existing["content_sha256"]),
            )
            return {
                "scene_id": scene_id,
                "provider_product_id": provider_product_id,
                "sensor": sensor,
                "extraction_id": extraction_id,
                "extraction_request_hash": extraction_request_hash,
                "provider_request_hash": process_request_hash,
                "parcel_observation_id": parcel_obs_id,
                "deduplicated_hit": True,
                "http_request_performed": False,
                "materialized_dir": str(mat_dir) if mat_dir is not None else None,
                "materialization_args": mat_args if defer_materialization else None,
                "byte_size": int(existing["byte_size"]),
                "content_sha256": existing["content_sha256"],
            }

        # 3. Fail-closed disk & quota pre-check before touching network
        self.observation_store.check_quota(0)

        # 4. Acquire OAuth2 token & execute CDSE Process API request
        token = self._get_token()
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

        # 5. Decode TAR payload (band TIFFs + userdata.json)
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

        # 6. Validate required bands & finite values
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

        # 7. Exact product binding & QA valid fraction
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
            "crs": eff_crs,
            "transform": [float(v) for v in transform],
            "width": int(W),
            "height": int(H),
            "bbox": [float(v) for v in bbox],
            "pixel_resolution_m": eff_pixel_res_m,
            "resampling_method": eff_resampling,
            "operator_version": eff_op_version,
            "qa_policy": eff_qa_policy,
            "extraction_id": extraction_id,
            "extraction_request_hash": extraction_request_hash,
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

        # 8. Persist into extraction-keyed ContentAddressedObservationStore (and defer plot projection if requested)
        put_res = self.observation_store.put_product(
            sensor=sensor,
            provider_product_id=provider_product_id,
            bands=bands_data,
            metadata=metadata,
            acquisition_datetime=acq_iso,
            crs=eff_crs,
            transform=transform,
            width=W,
            height=H,
            bbox=bbox,
            pixel_resolution_m=eff_pixel_res_m,
            band_units=requested_band_units,
            resampling_method=eff_resampling,
            operator_version=eff_op_version,
            qa_policy=eff_qa_policy,
            qa_valid_fraction=valid_fraction,
            provider_response_sha256=provider_response_hash,
            exact_product_binding=exact_binding,
            content_sha256=content_hash,
            extraction_id=extraction_id,
            extraction_request_hash=extraction_request_hash,
            requested_bands=requested_bands,
        )
        mat_dir = None if defer_materialization else self.observation_store.materialize_for_plot(
            target_scene_store_dir=Path(target_root),
            **mat_args,
        )
        parcel_obs_id = compute_parcel_observation_id(
            tenant_id=eff_tenant,
            farm_id=eff_farm,
            plot_id=eff_plot_id,
            geometry_hash=eff_gh,
            extraction_id=extraction_id,
            content_sha256=str(put_res["content_sha256"]),
        )

        return {
            "scene_id": scene_id,
            "provider_product_id": provider_product_id,
            "sensor": sensor,
            "extraction_id": extraction_id,
            "extraction_request_hash": extraction_request_hash,
            "provider_request_hash": process_request_hash,
            "parcel_observation_id": parcel_obs_id,
            "deduplicated_hit": bool(put_res["deduplicated_hit"]),
            "http_request_performed": True,
            "materialized_dir": str(mat_dir) if mat_dir is not None else None,
            "materialization_args": mat_args if defer_materialization else None,
            "byte_size": int(put_res["byte_size"]),
            "content_sha256": put_res["content_sha256"],
            "exact_product_binding": exact_binding,
            "qa_valid_fraction": valid_fraction,
        }


__all__ = [
    "STATUS_PENDING",
    "STATUS_IN_PROGRESS",
    "STATUS_DOWNLOADED",
    "STATUS_VERIFIED",
    "STATUS_MATERIALIZED",
    "STATUS_QUALIFIED",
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

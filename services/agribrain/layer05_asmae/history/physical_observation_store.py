"""Content-Addressed Deduplicated Physical Observation Store (ASMAE V4.4-C).

Stores downloaded Sentinel-1 / Sentinel-2 raster bands once globally by
``(sensor, provider_product_id)`` and content SHA-256 under::

    <root_dir>/
      observation_store.sqlite3            (SQLite WAL index + plot projections)
      blobs/<sensor>/<sha[:2]>/<sha>/
        <band>.npz                         (compressed npz with key 'data')
        metadata.json
        checksums.json                     ({filename: sha256})

Multiple plots with overlapping satellite footprints (e.g. ``old`` and ``cmara``)
share the same verified physical blob without re-downloading or duplicating bytes
on disk, while projecting immutable ``<safe_product_dir>.SAFE/`` directories
into each plot's ``SceneProductStore`` via hardlinks (with copy fallback).

Enforces fail-closed storage quota (``max_storage_bytes``) and minimum free
host disk space (``min_free_disk_gb``) before committing new blobs.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np


class StorageQuotaExceededError(RuntimeError):
    """Raised fail-closed when observation store quota or free disk space is violated."""


class ContentIntegrityError(ValueError):
    """Raised fail-closed when stored or materialized observation content fails checksum checks."""


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        indent=2,
        sort_keys=True,
        default=str,
        ensure_ascii=True,
    ).encode("utf-8") + b"\n"


def _normalize_store_sensor(sensor: Any) -> str:
    raw = str(sensor or "").strip().lower()
    if any(tok in raw for tok in ("sentinel-2", "sentinel2", "s2")):
        return "S2"
    if any(tok in raw for tok in ("sentinel-1", "sentinel1", "s1")):
        return "S1"
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(sensor or "").strip()).upper()
    return cleaned or "UNKNOWN"


def _safe_product_dir_name(provider_product_id: str) -> str:
    raw = str(provider_product_id or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._")
    if not cleaned:
        raise ContentIntegrityError("empty_provider_product_id")
    if cleaned.upper().endswith(".SAFE"):
        return cleaned[:-5] + ".SAFE"
    return f"{cleaned}.SAFE"


def _normalize_band_filename(band_name: str) -> str:
    name = str(band_name or "").strip()
    if name.lower().endswith(".npz"):
        name = name[:-4]
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    if not cleaned:
        raise ContentIntegrityError("empty_band_name")
    return f"{cleaned}.npz"


def _compute_bands_content_sha256(bands: Mapping[str, np.ndarray]) -> str:
    if not bands:
        raise ContentIntegrityError("cannot_hash_empty_band_map")
    digest = hashlib.sha256()
    for name in sorted(bands):
        arr = np.ascontiguousarray(np.asarray(bands[name]))
        if arr.size == 0:
            raise ContentIntegrityError(f"empty_band_array:{name}")
        digest.update(str(name).upper().encode("utf-8"))
        digest.update(str(arr.dtype).encode("ascii"))
        digest.update(np.asarray(arr.shape, dtype=np.int64).tobytes())
        digest.update(arr.tobytes())
    return digest.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp.{os.getpid()}.{time.time_ns()}")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    last_exc: Optional[Exception] = None
    for attempt in range(12):
        try:
            os.replace(tmp, dest)
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.01 * (attempt + 1))
    with contextlib.suppress(OSError):
        tmp.unlink(missing_ok=True)
    if last_exc is not None:
        raise last_exc


class ContentAddressedObservationStore:
    """Global content-addressed physical satellite observation store with SQLite WAL index."""

    def __init__(
        self,
        root_dir: Path | str,
        *,
        max_storage_bytes: int = 1_500_000_000,
        min_free_disk_gb: float = 1.5,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.blobs_dir = self.root_dir / "blobs"
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root_dir / "observation_store.sqlite3"
        self.max_storage_bytes = max(0, int(max_storage_bytes))
        self.min_free_disk_gb = max(0.0, float(min_free_disk_gb))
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
                CREATE TABLE IF NOT EXISTS products (
                    sensor TEXT NOT NULL,
                    provider_product_id TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    byte_size INTEGER NOT NULL,
                    acquisition_datetime TEXT,
                    crs TEXT,
                    transform_json TEXT,
                    bbox_json TEXT,
                    bands_json TEXT,
                    qa_valid_fraction REAL,
                    provider_response_sha256 TEXT,
                    exact_product_binding INTEGER NOT NULL DEFAULT 0,
                    metadata_json TEXT,
                    stored_at TEXT NOT NULL,
                    blob_relpath TEXT NOT NULL,
                    PRIMARY KEY (sensor, provider_product_id)
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS plot_projections (
                    plot_id TEXT NOT NULL,
                    geometry_hash TEXT NOT NULL,
                    sensor TEXT NOT NULL,
                    provider_product_id TEXT NOT NULL,
                    materialized_dir TEXT NOT NULL,
                    linked_at TEXT NOT NULL,
                    PRIMARY KEY (plot_id, geometry_hash, sensor, provider_product_id)
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_products_sha ON products (sensor, content_sha256);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_proj_product ON plot_projections (sensor, provider_product_id);"
            )
            conn.execute("COMMIT;")

    def _current_total_bytes(self, conn: Optional[sqlite3.Connection] = None) -> int:
        if conn is not None:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(byte_size), 0) AS total_bytes
                FROM (
                    SELECT blob_relpath, MAX(byte_size) AS byte_size
                    FROM products
                    GROUP BY blob_relpath
                );
                """
            ).fetchone()
            return int(row["total_bytes"] or 0) if row is not None else 0
        with contextlib.closing(self._connect()) as owned:
            return self._current_total_bytes(owned)

    def check_quota(self, incoming_bytes: int) -> None:
        """Fail closed if adding ``incoming_bytes`` exceeds max_storage_bytes or free disk floor."""
        inc = max(0, int(incoming_bytes))
        current_bytes = self._current_total_bytes()
        if (current_bytes + inc) > self.max_storage_bytes:
            raise StorageQuotaExceededError(
                f"observation_store_quota_exceeded:current={current_bytes},incoming={inc},max={self.max_storage_bytes}"
            )
        min_free_bytes = int(self.min_free_disk_gb * (1024 ** 3))
        free_bytes = int(shutil.disk_usage(self.root_dir).free)
        if free_bytes < min_free_bytes:
            raise StorageQuotaExceededError(
                f"insufficient_free_disk_space:free={free_bytes},min_required={min_free_bytes}"
            )

    def _verify_blob_dir(self, blob_dir: Path) -> Dict[str, str]:
        if not blob_dir.is_dir():
            raise ContentIntegrityError(f"missing_blob_directory:{blob_dir}")
        checksums_path = blob_dir / "checksums.json"
        if not checksums_path.is_file():
            raise ContentIntegrityError(f"missing_checksums_json:{blob_dir}")
        try:
            checksums = json.loads(checksums_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ContentIntegrityError(f"corrupt_checksums_json:{blob_dir}:{exc}") from exc
        if not isinstance(checksums, dict) or not checksums:
            raise ContentIntegrityError(f"invalid_checksums_manifest:{blob_dir}")
        if "metadata.json" not in checksums:
            raise ContentIntegrityError(f"checksums_missing_metadata_entry:{blob_dir}")
        if not any(str(k).lower().endswith(".npz") for k in checksums):
            raise ContentIntegrityError(f"checksums_missing_npz_entries:{blob_dir}")

        for rel_name, expected_sha in checksums.items():
            target = blob_dir / str(rel_name)
            if not target.is_file() or target.is_symlink():
                raise ContentIntegrityError(f"missing_or_symlink_blob_file:{target}")
            actual_sha = _sha256_bytes(target.read_bytes())
            if actual_sha != str(expected_sha).strip().lower():
                raise ContentIntegrityError(
                    f"blob_checksum_mismatch:{target}:expected={expected_sha},actual={actual_sha}"
                )
        return {str(k): str(v) for k, v in checksums.items()}

    def _row_to_product(self, row: sqlite3.Row) -> Dict[str, Any]:
        blob_rel = str(row["blob_relpath"])
        return {
            "sensor": str(row["sensor"]),
            "provider_product_id": str(row["provider_product_id"]),
            "content_sha256": str(row["content_sha256"]),
            "byte_size": int(row["byte_size"]),
            "acquisition_datetime": row["acquisition_datetime"],
            "crs": row["crs"],
            "transform": json.loads(row["transform_json"]) if row["transform_json"] else None,
            "bbox": json.loads(row["bbox_json"]) if row["bbox_json"] else None,
            "bands": json.loads(row["bands_json"]) if row["bands_json"] else [],
            "qa_valid_fraction": row["qa_valid_fraction"],
            "provider_response_sha256": row["provider_response_sha256"],
            "exact_product_binding": bool(row["exact_product_binding"]),
            "metadata": json.loads(row["metadata_json"]) if row["metadata_json"] else {},
            "stored_at": str(row["stored_at"]),
            "blob_relpath": blob_rel,
            "blob_dir": str(self.root_dir / blob_rel),
        }

    def has_product(self, sensor: str, provider_product_id: str) -> bool:
        """Return True iff the product is indexed and its blob directory exists on disk."""
        norm_sensor = _normalize_store_sensor(sensor)
        pid = str(provider_product_id or "").strip()
        if not pid:
            return False
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT blob_relpath FROM products WHERE sensor = ? AND provider_product_id = ?;",
                (norm_sensor, pid),
            ).fetchone()
        if row is None:
            return False
        blob_dir = self.root_dir / str(row["blob_relpath"])
        return blob_dir.is_dir() and (blob_dir / "checksums.json").is_file()

    def get_product(self, sensor: str, provider_product_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve product metadata & blob location, or None if absent."""
        norm_sensor = _normalize_store_sensor(sensor)
        pid = str(provider_product_id or "").strip()
        if not pid:
            return None
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM products WHERE sensor = ? AND provider_product_id = ?;",
                (norm_sensor, pid),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_product(row)

    def put_product(
        self,
        sensor: str,
        provider_product_id: str,
        bands: Mapping[str, np.ndarray],
        metadata: Mapping[str, Any],
        *,
        acquisition_datetime: Optional[str] = None,
        crs: Optional[str] = None,
        transform: Optional[Sequence[float]] = None,
        bbox: Optional[Sequence[float]] = None,
        qa_valid_fraction: Optional[float] = None,
        provider_response_sha256: Optional[str] = None,
        exact_product_binding: Optional[bool] = None,
        content_sha256: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Store a verified satellite product once globally, deduplicating identical products."""
        norm_sensor = _normalize_store_sensor(sensor)
        pid = str(provider_product_id or "").strip()
        if not pid:
            raise ContentIntegrityError("provider_product_id_required")

        # 1. Global deduplication hit check (verify existing blob integrity first)
        existing = self.get_product(norm_sensor, pid)
        if existing is not None:
            blob_dir = Path(existing["blob_dir"])
            self._verify_blob_dir(blob_dir)
            return {
                "deduplicated_hit": True,
                "content_sha256": existing["content_sha256"],
                "byte_size": existing["byte_size"],
                "blob_dir": str(blob_dir),
            }

        # 2. Fail early if host free disk space is already below minimum before buffering
        self.check_quota(0)

        # 3. Validate and serialize bands + metadata in memory to measure exact byte size
        if not isinstance(bands, Mapping) or not bands:
            raise ContentIntegrityError("bands_mapping_required")

        normalized_arrays: Dict[str, np.ndarray] = {}
        serialized_files: Dict[str, bytes] = {}
        band_names: List[str] = []

        for raw_name, raw_arr in sorted(bands.items(), key=lambda kv: str(kv[0])):
            arr = np.asarray(raw_arr)
            if arr.dtype == object:
                raise ContentIntegrityError(f"object_dtype_forbidden:{raw_name}")
            if arr.size == 0 or not np.any(np.isfinite(arr)):
                raise ContentIntegrityError(f"empty_or_all_nan_band:{raw_name}")
            if np.any(np.isinf(arr)):
                raise ContentIntegrityError(f"infinite_values_in_band:{raw_name}")
            fname = _normalize_band_filename(str(raw_name))
            stem = fname[:-4]
            normalized_arrays[stem] = arr
            band_names.append(stem)

            buf = io.BytesIO()
            np.savez_compressed(buf, data=arr)
            serialized_files[fname] = buf.getvalue()

        computed_sha = _compute_bands_content_sha256(normalized_arrays)
        eff_sha = str(content_sha256 or "").strip().lower()
        if eff_sha.startswith("sha256:"):
            eff_sha = eff_sha[7:]
        if eff_sha:
            if not _SHA256_RE.fullmatch(eff_sha):
                raise ContentIntegrityError(f"invalid_content_sha256:{content_sha256}")
        else:
            eff_sha = computed_sha

        meta_dict = dict(metadata or {})
        meta_dict.setdefault("sensor", norm_sensor)
        meta_dict.setdefault("provider_product_id", pid)
        meta_dict.setdefault("content_hash", eff_sha)
        meta_bytes = _canonical_json_bytes(meta_dict)
        serialized_files["metadata.json"] = meta_bytes

        checksums = {fname: _sha256_bytes(payload) for fname, payload in sorted(serialized_files.items())}
        checksums_bytes = _canonical_json_bytes(checksums)
        serialized_files["checksums.json"] = checksums_bytes

        total_byte_size = sum(len(payload) for payload in serialized_files.values())

        blob_relpath = f"blobs/{norm_sensor}/{eff_sha[:2]}/{eff_sha}"
        blob_dir = self.root_dir / blob_relpath

        # Check if identical content-addressed blob already exists on disk (cross-product content dedup)
        blob_already_valid = False
        if blob_dir.is_dir() and (blob_dir / "checksums.json").is_file():
            self._verify_blob_dir(blob_dir)
            blob_already_valid = True
        else:
            self.check_quota(total_byte_size)
            staging_dir = self.blobs_dir / norm_sensor / eff_sha[:2] / f".tmp.{eff_sha}.{os.getpid()}.{time.time_ns()}"
            staging_dir.mkdir(parents=True, exist_ok=True)
            try:
                for fname, payload in serialized_files.items():
                    _atomic_write_bytes(staging_dir / fname, payload)
                blob_dir.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.replace(staging_dir, blob_dir)
                except OSError:
                    if blob_dir.is_dir():
                        self._verify_blob_dir(blob_dir)
                        shutil.rmtree(staging_dir, ignore_errors=True)
                    else:
                        raise
            except Exception:
                shutil.rmtree(staging_dir, ignore_errors=True)
                raise

        eff_acq = acquisition_datetime or meta_dict.get("acquisition_datetime") or meta_dict.get("acquisition_time")
        eff_crs = crs or meta_dict.get("crs")
        eff_transform = list(transform) if transform is not None else meta_dict.get("transform")
        eff_bbox = list(bbox) if bbox is not None else meta_dict.get("bbox")
        eff_qa = qa_valid_fraction
        if eff_qa is None:
            q_obj = meta_dict.get("quality") if isinstance(meta_dict.get("quality"), Mapping) else {}
            eff_qa = meta_dict.get("valid_pixel_fraction")
            if eff_qa is None and isinstance(q_obj, Mapping):
                eff_qa = q_obj.get("valid_fraction")
        eff_resp_sha = provider_response_sha256 or meta_dict.get("provider_response_hash")
        if exact_product_binding is None:
            eff_exact = bool(meta_dict.get("real_provider_product") or meta_dict.get("production_usable"))
        else:
            eff_exact = bool(exact_product_binding)

        stored_at = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT content_sha256, byte_size, blob_relpath FROM products WHERE sensor = ? AND provider_product_id = ?;",
                (norm_sensor, pid),
            ).fetchone()
            if row is not None:
                conn.execute("COMMIT;")
                existing_dir = self.root_dir / str(row["blob_relpath"])
                self._verify_blob_dir(existing_dir)
                return {
                    "deduplicated_hit": True,
                    "content_sha256": str(row["content_sha256"]),
                    "byte_size": int(row["byte_size"]),
                    "blob_dir": str(existing_dir),
                }
            if not blob_already_valid:
                # Re-check quota inside write lock against concurrent writers
                cur_bytes = self._current_total_bytes(conn)
                if (cur_bytes + total_byte_size) > self.max_storage_bytes:
                    conn.execute("ROLLBACK;")
                    raise StorageQuotaExceededError(
                        f"observation_store_quota_exceeded:current={cur_bytes},incoming={total_byte_size},max={self.max_storage_bytes}"
                    )
            conn.execute(
                """
                INSERT INTO products (
                    sensor, provider_product_id, content_sha256, byte_size,
                    acquisition_datetime, crs, transform_json, bbox_json,
                    bands_json, qa_valid_fraction, provider_response_sha256,
                    exact_product_binding, metadata_json, stored_at, blob_relpath
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    norm_sensor,
                    pid,
                    eff_sha,
                    int(total_byte_size),
                    str(eff_acq) if eff_acq is not None else None,
                    str(eff_crs) if eff_crs is not None else None,
                    json.dumps(eff_transform) if eff_transform is not None else None,
                    json.dumps(eff_bbox) if eff_bbox is not None else None,
                    json.dumps(sorted(band_names)),
                    float(eff_qa) if eff_qa is not None else None,
                    str(eff_resp_sha) if eff_resp_sha is not None else None,
                    1 if eff_exact else 0,
                    json.dumps(meta_dict, sort_keys=True, default=str),
                    stored_at,
                    blob_relpath,
                ),
            )
            conn.execute("COMMIT;")

        return {
            "deduplicated_hit": False,
            "content_sha256": eff_sha,
            "byte_size": int(total_byte_size),
            "blob_dir": str(blob_dir),
        }

    def materialize_for_plot(
        self,
        plot_id: str,
        geometry_hash: str,
        sensor: str,
        provider_product_id: str,
        target_scene_store_dir: Path | str,
    ) -> Path:
        """Verify blob checksums and materialize ``<safe_product_dir>.SAFE/`` for a plot via hardlinks (copy fallback)."""
        norm_sensor = _normalize_store_sensor(sensor)
        pid = str(provider_product_id or "").strip()
        p_id = str(plot_id or "").strip()
        g_hash = str(geometry_hash or "").strip()
        if not p_id or not pid:
            raise ContentIntegrityError("plot_id_and_provider_product_id_required")

        product = self.get_product(norm_sensor, pid)
        if product is None:
            raise FileNotFoundError(f"observation_product_not_found:{norm_sensor}:{pid}")

        blob_dir = Path(product["blob_dir"])
        checksums = self._verify_blob_dir(blob_dir)

        target_root = Path(target_scene_store_dir)
        target_root.mkdir(parents=True, exist_ok=True)
        safe_dir_name = _safe_product_dir_name(pid)
        dest_dir = target_root / safe_dir_name

        # Never mutate or touch existing <id>.SAFE dirs if already present
        if not dest_dir.exists():
            tmp_dir = target_root / f".{safe_dir_name}.tmp.{os.getpid()}.{time.time_ns()}"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            try:
                for fname in sorted(checksums):
                    src_file = blob_dir / fname
                    dst_file = tmp_dir / fname
                    if fname.lower().endswith(".npz"):
                        try:
                            os.link(src_file, dst_file)
                        except OSError:
                            shutil.copy2(src_file, dst_file)
                    elif fname == "metadata.json":
                        shutil.copy2(src_file, dst_file)
                try:
                    os.replace(tmp_dir, dest_dir)
                except OSError:
                    if dest_dir.exists():
                        shutil.rmtree(tmp_dir, ignore_errors=True)
                    else:
                        raise
            except Exception:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise

        linked_at = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT OR IGNORE INTO plot_projections (
                    plot_id, geometry_hash, sensor, provider_product_id,
                    materialized_dir, linked_at
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                (p_id, g_hash, norm_sensor, pid, str(dest_dir), linked_at),
            )
            conn.execute("COMMIT;")

        return dest_dir

    def summary(self) -> Dict[str, Any]:
        """Return deduplication, quota, projection, and disk-space telemetry."""
        with contextlib.closing(self._connect()) as conn:
            prod_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM products;"
            ).fetchone()
            blob_row = conn.execute(
                """
                SELECT COUNT(*) AS blob_cnt, COALESCE(SUM(byte_size), 0) AS total_bytes
                FROM (
                    SELECT blob_relpath, MAX(byte_size) AS byte_size
                    FROM products
                    GROUP BY blob_relpath
                );
                """
            ).fetchone()
            proj_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM plot_projections;"
            ).fetchone()
            sensor_rows = conn.execute(
                "SELECT sensor, COUNT(*) AS cnt FROM products GROUP BY sensor ORDER BY sensor;"
            ).fetchall()

        unique_products = int(prod_row["cnt"] or 0) if prod_row is not None else 0
        unique_blobs = int(blob_row["blob_cnt"] or 0) if blob_row is not None else 0
        total_bytes = int(blob_row["total_bytes"] or 0) if blob_row is not None else 0
        projections_count = int(proj_row["cnt"] or 0) if proj_row is not None else 0
        dedup_ratio = (
            round(projections_count / unique_products, 4)
            if unique_products > 0 and projections_count > 0
            else (1.0 if unique_products > 0 else 0.0)
        )
        free_disk_bytes = int(shutil.disk_usage(self.root_dir).free)
        return {
            "root_dir": str(self.root_dir),
            "unique_stored_products": unique_products,
            "unique_blobs": unique_blobs,
            "total_bytes": total_bytes,
            "max_storage_bytes": self.max_storage_bytes,
            "min_free_disk_gb": self.min_free_disk_gb,
            "plot_projections_count": projections_count,
            "deduplication_ratio": dedup_ratio,
            "free_disk_bytes": free_disk_bytes,
            "by_sensor": {str(r["sensor"]): int(r["cnt"]) for r in sensor_rows},
        }


__all__ = [
    "StorageQuotaExceededError",
    "ContentIntegrityError",
    "ContentAddressedObservationStore",
]

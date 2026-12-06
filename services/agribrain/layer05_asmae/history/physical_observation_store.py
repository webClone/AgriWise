"""Content-Addressed Deduplicated Physical Observation Store (ASMAE V4.5-A / V44-P1-01).

Stores downloaded Sentinel-1 / Sentinel-2 raster bands under three canonical
identities:

1. ``provider_product_id`` — raw provider scene/product identifier.
2. ``extraction_id`` / ``extraction_request_hash`` — deterministic identity bound
   to ``(sensor, provider_product_id, acquisition_datetime, crs,
   affine_transform, width, height, bbox, pixel_resolution_m, bands, band_units,
   resampling_method, operator_version, qa_policy)``.
3. ``parcel_observation_id`` — geometry-qualified parcel projection identity
   bound to ``(tenant_id, farm_id, plot_id, geometry_hash, extraction_id,
   content_sha256)``.

Never deduplicates or reuses cached raster products globally by
``(sensor, provider_product_id)`` alone; physical extraction compatibility is
verified in ``put_product``, ``get_product``, ``materialize_for_plot``, and
``CDSEProcessBandDownloader.download_item``.

Enforces concurrent SQLite WAL storage reservations, fail-closed storage quota
(``max_storage_bytes``), minimum free host disk space (``min_free_disk_gb``),
immutable source blob isolation (read-only ``0o444`` or copy-isolation before
linking), and strict revalidation on existing materialized ``.SAFE`` dirs.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np


class StorageQuotaExceededError(RuntimeError):
    """Raised fail-closed when observation store quota or free disk space is violated."""


class ContentIntegrityError(ValueError):
    """Raised fail-closed when stored or materialized observation content fails checksum or extraction checks."""


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        indent=2,
        sort_keys=True,
        default=str,
        ensure_ascii=True,
    ).encode("utf-8") + b"\n"


def _canonical_json_compact(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=True,
    )


def _normalize_store_sensor(sensor: Any) -> str:
    raw = str(sensor or "").strip().lower()
    if any(tok in raw for tok in ("sentinel-2", "sentinel2", "s2")):
        return "S2"
    if any(tok in raw for tok in ("sentinel-1", "sentinel1", "s1")):
        return "S1"
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(sensor or "").strip()).upper()
    return cleaned or "UNKNOWN"


def _normalize_acq_iso(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw.astimezone(timezone.utc) if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")
    txt = str(raw).strip()
    if not txt:
        return None
    norm = txt
    if len(norm) == 10 and norm[4] == "-" and norm[7] == "-":
        norm = f"{norm}T00:00:00+00:00"
    elif norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(norm)
        dt = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")
    except ValueError:
        return txt


def _normalize_crs(crs: Any) -> Optional[str]:
    if crs is None:
        return None
    txt = str(crs).strip()
    return txt.upper() if txt else None


def _normalize_float_seq(vals: Any) -> Optional[List[float]]:
    if vals is None:
        return None
    if isinstance(vals, np.ndarray):
        if vals.ndim != 1:
            raise ContentIntegrityError("non_finite_extraction_parameter")
        seq: Iterable[Any] = vals.tolist()
    elif isinstance(vals, (str, bytes)) or not isinstance(vals, Sequence):
        raise ContentIntegrityError("non_finite_extraction_parameter")
    else:
        seq = vals
    out: List[float] = []
    for v in seq:
        if isinstance(v, bool):
            raise ContentIntegrityError("non_finite_extraction_parameter")
        try:
            f = float(v)
        except (TypeError, ValueError) as exc:
            raise ContentIntegrityError("non_finite_extraction_parameter") from exc
        if not math.isfinite(f):
            raise ContentIntegrityError("non_finite_extraction_parameter")
        r = round(f, 12)
        out.append(0.0 if r == 0.0 else r)
    return out


def _strip_sha256_prefix(raw: Any) -> str:
    txt = str(raw or "").strip().lower()
    if txt.startswith("sha256:"):
        txt = txt[7:].strip()
    return txt


def _normalize_resolution_m(val: Any) -> Any:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float, np.number)):
        f = float(val)
        if not math.isfinite(f):
            raise ContentIntegrityError("non_finite_extraction_parameter")
        r = round(f, 12)
        return 0.0 if r == 0.0 else r
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            f = float(s)
        except ValueError:
            return None
        if not math.isfinite(f):
            raise ContentIntegrityError("non_finite_extraction_parameter")
        r = round(f, 12)
        return 0.0 if r == 0.0 else r
    if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
        seq = _normalize_float_seq(val)
        return seq
    return None


def _normalize_band_stem_upper(band_name: Any) -> str:
    name = str(band_name or "").strip()
    if name.lower().endswith(".npz"):
        name = name[:-4]
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    return cleaned.upper() if cleaned else ""


def _normalize_bands_list(bands: Any) -> List[str]:
    if bands is None:
        return []
    if isinstance(bands, Mapping):
        items = bands.keys()
    elif isinstance(bands, (str, bytes)):
        items = [bands]
    elif isinstance(bands, Iterable):
        items = bands
    else:
        return []
    stems = {_normalize_band_stem_upper(b) for b in items}
    stems.discard("")
    return sorted(stems)


def _normalize_band_units(band_units: Any) -> Dict[str, str]:
    if not isinstance(band_units, Mapping):
        return {}
    out: Dict[str, str] = {}
    for k, v in band_units.items():
        key = _normalize_band_stem_upper(k)
        if not key:
            continue
        val = str(v or "").strip()
        if val:
            out[key] = val
    return dict(sorted(out.items()))


def _normalize_resampling(val: Any) -> Optional[str]:
    if val is None:
        return None
    txt = str(val).strip().lower()
    return txt or None


def _normalize_operator_version(val: Any) -> Optional[str]:
    if val is None:
        return None
    txt = str(val).strip()
    return txt or None


def _normalize_qa_policy(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, Mapping):
        return json.loads(_canonical_json_compact(dict(val)))
    if isinstance(val, (list, tuple)):
        return json.loads(_canonical_json_compact(list(val)))
    if isinstance(val, (str, int, float, bool)):
        return val
    return str(val)


def _float_seq_close(a: Optional[Sequence[float]], b: Optional[Sequence[float]], tol: float = 1e-7) -> bool:
    if a is None or b is None:
        return False
    if len(a) != len(b):
        return False
    return all(abs(float(x) - float(y)) <= tol for x, y in zip(a, b))


def _resolution_close(a: Any, b: Any, tol: float = 1e-7) -> bool:
    na = _normalize_resolution_m(a)
    nb = _normalize_resolution_m(b)
    if na is None or nb is None:
        return False
    if isinstance(na, (int, float)) and isinstance(nb, (int, float)):
        return abs(float(na) - float(nb)) <= tol
    if isinstance(na, list) and isinstance(nb, list):
        return _float_seq_close(na, nb, tol=tol)
    return False


def compute_extraction_request_hash(
    *,
    sensor: Any,
    provider_product_id: Any,
    acquisition_datetime: Any = None,
    crs: Any = None,
    affine_transform: Any = None,
    transform: Any = None,
    width: Any = None,
    height: Any = None,
    bbox: Any = None,
    pixel_resolution_m: Any = None,
    bands: Any = None,
    band_units: Any = None,
    resampling_method: Any = None,
    operator_version: Any = None,
    qa_policy: Any = None,
) -> str:
    """Compute canonical SHA-256 hash of all physical raster extraction parameters."""
    norm_sensor = _normalize_store_sensor(sensor)
    pid = str(provider_product_id or "").strip()
    eff_tf = affine_transform if affine_transform is not None else transform
    eff_w = int(width) if width is not None and not isinstance(width, bool) else None
    eff_h = int(height) if height is not None and not isinstance(height, bool) else None
    payload = {
        "sensor": norm_sensor,
        "provider_product_id": pid,
        "acquisition_datetime": _normalize_acq_iso(acquisition_datetime),
        "crs": _normalize_crs(crs),
        "affine_transform": _normalize_float_seq(eff_tf),
        "width": eff_w,
        "height": eff_h,
        "bbox": _normalize_float_seq(bbox),
        "pixel_resolution_m": _normalize_resolution_m(pixel_resolution_m),
        "bands": _normalize_bands_list(bands),
        "band_units": _normalize_band_units(band_units),
        "resampling_method": _normalize_resampling(resampling_method),
        "operator_version": _normalize_operator_version(operator_version),
        "qa_policy": _normalize_qa_policy(qa_policy),
    }
    return hashlib.sha256(_canonical_json_compact(payload).encode("utf-8")).hexdigest()


def compute_extraction_id_from_hash(extraction_request_hash: str) -> str:
    """Derive deterministic ``extraction_id`` from a 64-hex ``extraction_request_hash``."""
    h = str(extraction_request_hash or "").strip().lower()
    if h.startswith("sha256:"):
        h = h[7:]
    if not _SHA256_RE.fullmatch(h):
        raise ContentIntegrityError(f"invalid_extraction_request_hash:{extraction_request_hash}")
    return f"ext_{h[:32]}"


def compute_extraction_id(
    *,
    sensor: Any,
    provider_product_id: Any,
    acquisition_datetime: Any = None,
    crs: Any = None,
    affine_transform: Any = None,
    transform: Any = None,
    width: Any = None,
    height: Any = None,
    bbox: Any = None,
    pixel_resolution_m: Any = None,
    bands: Any = None,
    band_units: Any = None,
    resampling_method: Any = None,
    operator_version: Any = None,
    qa_policy: Any = None,
    extraction_request_hash: Optional[str] = None,
) -> str:
    """Compute canonical deterministic ``extraction_id`` for a physical raster extraction."""
    if extraction_request_hash is not None:
        return compute_extraction_id_from_hash(extraction_request_hash)
    req_hash = compute_extraction_request_hash(
        sensor=sensor,
        provider_product_id=provider_product_id,
        acquisition_datetime=acquisition_datetime,
        crs=crs,
        affine_transform=affine_transform,
        transform=transform,
        width=width,
        height=height,
        bbox=bbox,
        pixel_resolution_m=pixel_resolution_m,
        bands=bands,
        band_units=band_units,
        resampling_method=resampling_method,
        operator_version=operator_version,
        qa_policy=qa_policy,
    )
    return compute_extraction_id_from_hash(req_hash)


def compute_parcel_observation_id(
    *,
    tenant_id: str = "",
    farm_id: str = "",
    plot_id: str,
    geometry_hash: str,
    extraction_id: str,
    content_sha256: str,
) -> str:
    """Compute geometry-qualified ``parcel_observation_id`` for a materialized parcel projection."""
    p_id = str(plot_id or "").strip()
    ext_id = str(extraction_id or "").strip()
    c_sha = str(content_sha256 or "").strip().lower()
    if c_sha.startswith("sha256:"):
        c_sha = c_sha[7:]
    if not p_id or not ext_id or not c_sha:
        raise ContentIntegrityError("plot_id_extraction_id_and_content_sha256_required")
    payload = {
        "tenant_id": str(tenant_id or "").strip(),
        "farm_id": str(farm_id or "").strip(),
        "plot_id": p_id,
        "geometry_hash": str(geometry_hash or "").strip(),
        "extraction_id": ext_id,
        "content_sha256": c_sha,
    }
    digest = hashlib.sha256(_canonical_json_compact(payload).encode("utf-8")).hexdigest()
    return f"pobs_{digest[:32]}"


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


def _is_file_read_only(path: Path) -> bool:
    try:
        mode = path.stat().st_mode
    except OSError:
        return False
    return (mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)) == 0


def _rmtree_force(path: Path) -> None:
    if not path.exists():
        return

    def _on_err(func: Any, p: str, _exc_info: Any) -> None:
        with contextlib.suppress(OSError):
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
        with contextlib.suppress(OSError):
            func(p)

    shutil.rmtree(path, onerror=_on_err)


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
    """Extraction-qualified content-addressed physical satellite observation store."""

    def __init__(
        self,
        root_dir: Path | str,
        *,
        max_storage_bytes: int = 1_500_000_000,
        min_free_disk_gb: float = 1.5,
        read_only_blobs: bool = False,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.blobs_dir = self.root_dir / "blobs"
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root_dir / "observation_store.sqlite3"
        self.max_storage_bytes = max(0, int(max_storage_bytes))
        self.min_free_disk_gb = max(0.0, float(min_free_disk_gb))
        self.read_only_blobs = bool(read_only_blobs)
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
            prod_exists = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='products';"
                ).fetchone()
                is not None
            )
            if not prod_exists:
                self._create_products_table(conn, "products")
            else:
                cols = {
                    str(r["name"]): r
                    for r in conn.execute("PRAGMA table_info(products);").fetchall()
                }
                pk_cols = [
                    str(r["name"])
                    for r in sorted(
                        conn.execute("PRAGMA table_info(products);").fetchall(),
                        key=lambda x: int(x["pk"]),
                    )
                    if int(r["pk"]) > 0
                ]
                if "extraction_id" not in cols or pk_cols != ["extraction_id"]:
                    self._migrate_products_table(conn)

            proj_exists = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plot_projections';"
                ).fetchone()
                is not None
            )
            if not proj_exists:
                self._create_plot_projections_table(conn, "plot_projections")
            else:
                pcols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(plot_projections);").fetchall()
                }
                if not {"tenant_id", "farm_id", "extraction_id", "parcel_observation_id", "content_sha256"}.issubset(pcols):
                    self._migrate_plot_projections_table(conn)

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS storage_reservations (
                    reservation_id TEXT PRIMARY KEY,
                    extraction_id TEXT NOT NULL,
                    reserved_bytes INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_products_sha ON products (sensor, content_sha256);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_products_sensor_pid ON products (sensor, provider_product_id);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_products_req_hash ON products (extraction_request_hash);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_proj_product ON plot_projections (sensor, provider_product_id);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_proj_extraction ON plot_projections (extraction_id);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_proj_scope ON plot_projections (tenant_id, farm_id, plot_id, geometry_hash);"
            )
            conn.execute("COMMIT;")

    @staticmethod
    def _create_products_table(conn: sqlite3.Connection, table_name: str) -> None:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {table_name} (
                extraction_id TEXT PRIMARY KEY,
                extraction_request_hash TEXT NOT NULL,
                sensor TEXT NOT NULL,
                provider_product_id TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                byte_size INTEGER NOT NULL,
                acquisition_datetime TEXT,
                crs TEXT,
                transform_json TEXT,
                width INTEGER,
                height INTEGER,
                bbox_json TEXT,
                pixel_resolution_m REAL,
                bands_json TEXT,
                band_units_json TEXT,
                resampling_method TEXT,
                operator_version TEXT,
                qa_policy_json TEXT,
                qa_valid_fraction REAL,
                provider_response_sha256 TEXT,
                exact_product_binding INTEGER NOT NULL DEFAULT 0,
                metadata_json TEXT,
                stored_at TEXT NOT NULL,
                blob_relpath TEXT NOT NULL
            );
            """
        )

    @staticmethod
    def _create_plot_projections_table(conn: sqlite3.Connection, table_name: str) -> None:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {table_name} (
                tenant_id TEXT NOT NULL DEFAULT '',
                farm_id TEXT NOT NULL DEFAULT '',
                plot_id TEXT NOT NULL,
                geometry_hash TEXT NOT NULL,
                sensor TEXT NOT NULL,
                provider_product_id TEXT NOT NULL,
                extraction_id TEXT NOT NULL DEFAULT '',
                parcel_observation_id TEXT NOT NULL DEFAULT '',
                content_sha256 TEXT NOT NULL DEFAULT '',
                materialized_dir TEXT NOT NULL,
                linked_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, farm_id, plot_id, geometry_hash, sensor, provider_product_id, extraction_id)
            );
            """
        )

    def _migrate_products_table(self, conn: sqlite3.Connection) -> None:
        conn.execute("DROP TABLE IF EXISTS products_v45_tmp;")
        self._create_products_table(conn, "products_v45_tmp")
        old_rows = conn.execute("SELECT * FROM products;").fetchall()
        for r in old_rows:
            rd = dict(r)
            meta: Dict[str, Any] = {}
            if rd.get("metadata_json"):
                with contextlib.suppress(Exception):
                    parsed = json.loads(rd["metadata_json"])
                    if isinstance(parsed, dict):
                        meta = parsed
            transform_val = None
            if rd.get("transform_json"):
                with contextlib.suppress(Exception):
                    transform_val = json.loads(rd["transform_json"])
            if transform_val is None:
                transform_val = meta.get("transform") or meta.get("affine_transform")

            bbox_val = None
            if rd.get("bbox_json"):
                with contextlib.suppress(Exception):
                    bbox_val = json.loads(rd["bbox_json"])
            if bbox_val is None:
                bbox_val = meta.get("bbox")

            bands_val: List[str] = []
            if rd.get("bands_json"):
                with contextlib.suppress(Exception):
                    bands_val = _normalize_bands_list(json.loads(rd["bands_json"]))
            width_val = rd.get("width") if rd.get("width") is not None else meta.get("width")
            height_val = rd.get("height") if rd.get("height") is not None else meta.get("height")
            res_val = rd.get("pixel_resolution_m") if rd.get("pixel_resolution_m") is not None else meta.get("pixel_resolution_m")
            band_units_val = meta.get("band_units")
            resampling_val = rd.get("resampling_method") if rd.get("resampling_method") is not None else meta.get("resampling_method")
            op_ver_val = rd.get("operator_version") if rd.get("operator_version") is not None else meta.get("operator_version")
            qa_policy_val = meta.get("qa_policy")

            req_hash = rd.get("extraction_request_hash") or compute_extraction_request_hash(
                sensor=rd["sensor"],
                provider_product_id=rd["provider_product_id"],
                acquisition_datetime=rd.get("acquisition_datetime") or meta.get("acquisition_datetime"),
                crs=rd.get("crs") or meta.get("crs"),
                affine_transform=transform_val,
                width=width_val,
                height=height_val,
                bbox=bbox_val,
                pixel_resolution_m=res_val,
                bands=bands_val,
                band_units=band_units_val,
                resampling_method=resampling_val,
                operator_version=op_ver_val,
                qa_policy=qa_policy_val,
            )
            ext_id = rd.get("extraction_id") or compute_extraction_id_from_hash(req_hash)
            norm_res = _normalize_resolution_m(res_val)
            res_scalar = float(norm_res[0]) if isinstance(norm_res, list) and norm_res else (float(norm_res) if isinstance(norm_res, (int, float)) else None)

            conn.execute(
                """
                INSERT OR REPLACE INTO products_v45_tmp (
                    extraction_id, extraction_request_hash, sensor, provider_product_id,
                    content_sha256, byte_size, acquisition_datetime, crs, transform_json,
                    width, height, bbox_json, pixel_resolution_m, bands_json,
                    band_units_json, resampling_method, operator_version, qa_policy_json,
                    qa_valid_fraction, provider_response_sha256, exact_product_binding,
                    metadata_json, stored_at, blob_relpath
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    ext_id,
                    req_hash,
                    str(rd["sensor"]),
                    str(rd["provider_product_id"]),
                    str(rd["content_sha256"]),
                    int(rd["byte_size"]),
                    rd.get("acquisition_datetime"),
                    rd.get("crs"),
                    rd.get("transform_json") or (_canonical_json_compact(transform_val) if transform_val is not None else None),
                    int(width_val) if width_val is not None else None,
                    int(height_val) if height_val is not None else None,
                    rd.get("bbox_json") or (_canonical_json_compact(bbox_val) if bbox_val is not None else None),
                    res_scalar,
                    rd.get("bands_json") or json.dumps(bands_val),
                    _canonical_json_compact(_normalize_band_units(band_units_val)) if band_units_val else None,
                    _normalize_resampling(resampling_val),
                    _normalize_operator_version(op_ver_val),
                    _canonical_json_compact(_normalize_qa_policy(qa_policy_val)) if qa_policy_val is not None else None,
                    rd.get("qa_valid_fraction"),
                    rd.get("provider_response_sha256"),
                    int(rd.get("exact_product_binding") or 0),
                    rd.get("metadata_json"),
                    str(rd["stored_at"]),
                    str(rd["blob_relpath"]),
                ),
            )
        conn.execute("DROP TABLE products;")
        conn.execute("ALTER TABLE products_v45_tmp RENAME TO products;")

    def _migrate_plot_projections_table(self, conn: sqlite3.Connection) -> None:
        conn.execute("DROP TABLE IF EXISTS plot_projections_v45_tmp;")
        self._create_plot_projections_table(conn, "plot_projections_v45_tmp")
        old_rows = conn.execute("SELECT * FROM plot_projections;").fetchall()
        for r in old_rows:
            rd = dict(r)
            sensor = str(rd["sensor"])
            pid = str(rd["provider_product_id"])
            ext_id = str(rd.get("extraction_id") or "").strip()
            c_sha = str(rd.get("content_sha256") or "").strip()
            if not ext_id or not c_sha:
                prow = conn.execute(
                    "SELECT extraction_id, content_sha256 FROM products WHERE sensor = ? AND provider_product_id = ? LIMIT 1;",
                    (sensor, pid),
                ).fetchone()
                if prow is not None:
                    ext_id = ext_id or str(prow["extraction_id"])
                    c_sha = c_sha or str(prow["content_sha256"])
            t_id = str(rd.get("tenant_id") or "").strip()
            f_id = str(rd.get("farm_id") or "").strip()
            p_id = str(rd["plot_id"])
            g_hash = str(rd["geometry_hash"])
            pobs_id = str(rd.get("parcel_observation_id") or "").strip()
            if not pobs_id and ext_id and c_sha:
                pobs_id = compute_parcel_observation_id(
                    tenant_id=t_id,
                    farm_id=f_id,
                    plot_id=p_id,
                    geometry_hash=g_hash,
                    extraction_id=ext_id,
                    content_sha256=c_sha,
                )
            conn.execute(
                """
                INSERT OR REPLACE INTO plot_projections_v45_tmp (
                    tenant_id, farm_id, plot_id, geometry_hash, sensor, provider_product_id,
                    extraction_id, parcel_observation_id, content_sha256, materialized_dir, linked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    t_id,
                    f_id,
                    p_id,
                    g_hash,
                    sensor,
                    pid,
                    ext_id,
                    pobs_id,
                    c_sha,
                    str(rd["materialized_dir"]),
                    str(rd["linked_at"]),
                ),
            )
        conn.execute("DROP TABLE plot_projections;")
        conn.execute("ALTER TABLE plot_projections_v45_tmp RENAME TO plot_projections;")

    def _prune_expired_reservations(self, conn: sqlite3.Connection) -> None:
        now_iso = _utc_now_iso()
        conn.execute("DELETE FROM storage_reservations WHERE expires_at <= ?;", (now_iso,))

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

    def _current_reserved_bytes(self, conn: sqlite3.Connection) -> int:
        now_iso = _utc_now_iso()
        row = conn.execute(
            "SELECT COALESCE(SUM(reserved_bytes), 0) AS total_reserved FROM storage_reservations WHERE expires_at > ?;",
            (now_iso,),
        ).fetchone()
        return int(row["total_reserved"] or 0) if row is not None else 0

    def _check_disk_floor(self) -> None:
        min_free_bytes = int(self.min_free_disk_gb * (1024 ** 3))
        free_bytes = int(shutil.disk_usage(self.root_dir).free)
        if free_bytes < min_free_bytes:
            raise StorageQuotaExceededError(
                f"insufficient_free_disk_space:free={free_bytes},min_required={min_free_bytes}"
            )

    def check_quota(self, incoming_bytes: int) -> None:
        """Fail closed if adding ``incoming_bytes`` exceeds max_storage_bytes or free disk floor."""
        inc = max(0, int(incoming_bytes))
        with contextlib.closing(self._connect()) as conn:
            now_iso = _utc_now_iso()
            current_bytes = self._current_total_bytes(conn)
            res_row = conn.execute(
                "SELECT COALESCE(SUM(reserved_bytes), 0) AS r FROM storage_reservations WHERE expires_at > ?;",
                (now_iso,),
            ).fetchone()
            reserved_bytes = int(res_row["r"] or 0) if res_row is not None else 0
        if (current_bytes + reserved_bytes + inc) > self.max_storage_bytes:
            raise StorageQuotaExceededError(
                f"observation_store_quota_exceeded:current={current_bytes},reserved={reserved_bytes},incoming={inc},max={self.max_storage_bytes}"
            )
        self._check_disk_floor()

    def reserve_storage(
        self,
        extraction_id: str,
        incoming_bytes: int,
        *,
        ttl_seconds: float = 120.0,
    ) -> str:
        """Atomically reserve storage quota in SQLite WAL before writing a new blob."""
        inc = max(0, int(incoming_bytes))
        ext_id = str(extraction_id or "").strip()
        if not ext_id:
            raise ContentIntegrityError("extraction_id_required_for_storage_reservation")
        self._check_disk_floor()
        reservation_id = f"res_{uuid.uuid4().hex[:24]}"
        now_dt = _utc_now()
        now_iso = now_dt.isoformat().replace("+00:00", "Z")
        exp_iso = (now_dt + timedelta(seconds=max(1.0, float(ttl_seconds)))).isoformat().replace("+00:00", "Z")
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            self._prune_expired_reservations(conn)
            cur_bytes = self._current_total_bytes(conn)
            reserved_bytes = self._current_reserved_bytes(conn)
            if (cur_bytes + reserved_bytes + inc) > self.max_storage_bytes:
                conn.execute("ROLLBACK;")
                raise StorageQuotaExceededError(
                    f"observation_store_quota_exceeded:current={cur_bytes},reserved={reserved_bytes},incoming={inc},max={self.max_storage_bytes}"
                )
            conn.execute(
                """
                INSERT INTO storage_reservations (
                    reservation_id, extraction_id, reserved_bytes, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?);
                """,
                (reservation_id, ext_id, inc, now_iso, exp_iso),
            )
            conn.execute("COMMIT;")
        return reservation_id

    def release_storage_reservation(self, reservation_id: str) -> None:
        if not reservation_id:
            return
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM storage_reservations WHERE reservation_id = ?;", (str(reservation_id),))
            conn.execute("COMMIT;")

    def _verify_blob_dir(self, blob_dir: Path) -> Dict[str, str]:
        if not blob_dir.is_dir():
            raise ContentIntegrityError(f"missing_blob_directory:{blob_dir}")
        checksums_path = blob_dir / "checksums.json"
        if not checksums_path.is_file() or checksums_path.is_symlink():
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

    def _verify_blob_band_digests(
        self,
        blob_dir: Path,
        incoming_band_hashes: Mapping[str, str],
        extraction_id: str,
    ) -> Dict[str, str]:
        existing_checksums = self._verify_blob_dir(blob_dir)
        existing_band_hashes = {
            str(k): str(v).strip().lower()
            for k, v in existing_checksums.items()
            if str(k).lower().endswith(".npz")
        }
        expected_band_hashes = {
            str(k): str(v).strip().lower()
            for k, v in incoming_band_hashes.items()
        }
        if existing_band_hashes != expected_band_hashes:
            raise ContentIntegrityError(
                f"conflicting_band_digests_for_extraction:{extraction_id}"
            )
        return existing_checksums

    @staticmethod
    def _validate_metadata_content_hash(meta_dict: Mapping[str, Any], eff_sha: str) -> None:
        raw_meta_hash = meta_dict.get("content_hash")
        if raw_meta_hash is None or not str(raw_meta_hash).strip():
            return
        norm_meta_hash = _strip_sha256_prefix(raw_meta_hash)
        norm_eff_sha = _strip_sha256_prefix(eff_sha)
        if norm_meta_hash != norm_eff_sha:
            raise ContentIntegrityError(
                f"metadata_content_hash_mismatch:metadata={raw_meta_hash},effective={eff_sha}"
            )

    def _row_to_product(self, row: sqlite3.Row) -> Dict[str, Any]:
        blob_rel = str(row["blob_relpath"])
        meta = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
        return {
            "extraction_id": str(row["extraction_id"]),
            "extraction_request_hash": str(row["extraction_request_hash"]),
            "sensor": str(row["sensor"]),
            "provider_product_id": str(row["provider_product_id"]),
            "content_sha256": str(row["content_sha256"]),
            "byte_size": int(row["byte_size"]),
            "acquisition_datetime": row["acquisition_datetime"],
            "crs": row["crs"],
            "transform": json.loads(row["transform_json"]) if row["transform_json"] else None,
            "width": int(row["width"]) if row["width"] is not None else meta.get("width"),
            "height": int(row["height"]) if row["height"] is not None else meta.get("height"),
            "bbox": json.loads(row["bbox_json"]) if row["bbox_json"] else None,
            "pixel_resolution_m": row["pixel_resolution_m"] if row["pixel_resolution_m"] is not None else meta.get("pixel_resolution_m"),
            "bands": json.loads(row["bands_json"]) if row["bands_json"] else [],
            "band_units": json.loads(row["band_units_json"]) if row["band_units_json"] else meta.get("band_units", {}),
            "resampling_method": row["resampling_method"] or meta.get("resampling_method"),
            "operator_version": row["operator_version"] or meta.get("operator_version"),
            "qa_policy": json.loads(row["qa_policy_json"]) if row["qa_policy_json"] else meta.get("qa_policy"),
            "qa_valid_fraction": row["qa_valid_fraction"],
            "provider_response_sha256": row["provider_response_sha256"],
            "exact_product_binding": bool(row["exact_product_binding"]),
            "metadata": meta,
            "stored_at": str(row["stored_at"]),
            "blob_relpath": blob_rel,
            "blob_dir": str(self.root_dir / blob_rel),
        }

    @staticmethod
    def _is_extraction_compatible(
        product: Mapping[str, Any],
        *,
        extraction_id: Optional[str] = None,
        extraction_request_hash: Optional[str] = None,
        acquisition_datetime: Optional[str] = None,
        crs: Optional[str] = None,
        transform: Optional[Sequence[float]] = None,
        affine_transform: Optional[Sequence[float]] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        bbox: Optional[Sequence[float]] = None,
        pixel_resolution_m: Optional[Any] = None,
        bands: Optional[Sequence[str]] = None,
        band_units: Optional[Mapping[str, str]] = None,
        resampling_method: Optional[str] = None,
        operator_version: Optional[str] = None,
        qa_policy: Optional[Any] = None,
        require_exact_bands: bool = False,
    ) -> bool:
        if extraction_id is not None and str(extraction_id).strip():
            if str(product.get("extraction_id") or "") != str(extraction_id).strip():
                return False
        if extraction_request_hash is not None and str(extraction_request_hash).strip():
            if str(product.get("extraction_request_hash") or "") != str(extraction_request_hash).strip():
                return False
        if acquisition_datetime is not None:
            if _normalize_acq_iso(product.get("acquisition_datetime")) != _normalize_acq_iso(acquisition_datetime):
                return False
        if crs is not None:
            if _normalize_crs(product.get("crs")) != _normalize_crs(crs):
                return False
        eff_tf = affine_transform if affine_transform is not None else transform
        if eff_tf is not None:
            if not _float_seq_close(_normalize_float_seq(product.get("transform")), _normalize_float_seq(eff_tf)):
                return False
        if width is not None:
            pw = product.get("width")
            if pw is None or int(pw) != int(width):
                return False
        if height is not None:
            ph = product.get("height")
            if ph is None or int(ph) != int(height):
                return False
        if bbox is not None:
            if not _float_seq_close(_normalize_float_seq(product.get("bbox")), _normalize_float_seq(bbox)):
                return False
        if pixel_resolution_m is not None:
            if not _resolution_close(product.get("pixel_resolution_m"), pixel_resolution_m):
                return False
        if bands is not None:
            req_bands = set(_normalize_bands_list(bands))
            have_bands = set(_normalize_bands_list(product.get("bands")))
            if require_exact_bands:
                if req_bands != have_bands:
                    return False
            elif not req_bands.issubset(have_bands):
                return False
        if band_units is not None:
            req_units = _normalize_band_units(band_units)
            have_units = _normalize_band_units(product.get("band_units"))
            for k, v in req_units.items():
                if have_units.get(k) != v:
                    return False
        if resampling_method is not None:
            if _normalize_resampling(product.get("resampling_method")) != _normalize_resampling(resampling_method):
                return False
        if operator_version is not None:
            if _normalize_operator_version(product.get("operator_version")) != _normalize_operator_version(operator_version):
                return False
        if qa_policy is not None:
            if _normalize_qa_policy(product.get("qa_policy")) != _normalize_qa_policy(qa_policy):
                return False
        return True

    def has_product(
        self,
        sensor: str,
        provider_product_id: str,
        *,
        extraction_id: Optional[str] = None,
        extraction_request_hash: Optional[str] = None,
        acquisition_datetime: Optional[str] = None,
        crs: Optional[str] = None,
        transform: Optional[Sequence[float]] = None,
        affine_transform: Optional[Sequence[float]] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        bbox: Optional[Sequence[float]] = None,
        pixel_resolution_m: Optional[Any] = None,
        bands: Optional[Sequence[str]] = None,
        band_units: Optional[Mapping[str, str]] = None,
        resampling_method: Optional[str] = None,
        operator_version: Optional[str] = None,
        qa_policy: Optional[Any] = None,
        require_exact_extraction: bool = False,
    ) -> bool:
        """Return True iff a compatible extraction product is indexed and its blob directory exists."""
        prod = self.get_product(
            sensor,
            provider_product_id,
            extraction_id=extraction_id,
            extraction_request_hash=extraction_request_hash,
            acquisition_datetime=acquisition_datetime,
            crs=crs,
            transform=transform,
            affine_transform=affine_transform,
            width=width,
            height=height,
            bbox=bbox,
            pixel_resolution_m=pixel_resolution_m,
            bands=bands,
            band_units=band_units,
            resampling_method=resampling_method,
            operator_version=operator_version,
            qa_policy=qa_policy,
            require_exact_extraction=require_exact_extraction,
        )
        if prod is None:
            return False
        blob_dir = Path(prod["blob_dir"])
        return blob_dir.is_dir() and (blob_dir / "checksums.json").is_file()

    def get_product(
        self,
        sensor: str,
        provider_product_id: str,
        *,
        extraction_id: Optional[str] = None,
        extraction_request_hash: Optional[str] = None,
        acquisition_datetime: Optional[str] = None,
        crs: Optional[str] = None,
        transform: Optional[Sequence[float]] = None,
        affine_transform: Optional[Sequence[float]] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        bbox: Optional[Sequence[float]] = None,
        pixel_resolution_m: Optional[Any] = None,
        bands: Optional[Sequence[str]] = None,
        band_units: Optional[Mapping[str, str]] = None,
        resampling_method: Optional[str] = None,
        operator_version: Optional[str] = None,
        qa_policy: Optional[Any] = None,
        require_exact_extraction: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Retrieve product metadata & blob location only when physical extraction parameters are compatible."""
        norm_sensor = _normalize_store_sensor(sensor)
        pid = str(provider_product_id or "").strip()
        if not pid:
            return None

        has_physical_criteria = any(
            v is not None
            for v in (
                extraction_id,
                extraction_request_hash,
                acquisition_datetime,
                crs,
                transform,
                affine_transform,
                width,
                height,
                bbox,
                pixel_resolution_m,
                bands,
                band_units,
                resampling_method,
                operator_version,
                qa_policy,
            )
        )
        if require_exact_extraction and not has_physical_criteria:
            return None

        with contextlib.closing(self._connect()) as conn:
            if extraction_id is not None and str(extraction_id).strip():
                rows = conn.execute(
                    "SELECT * FROM products WHERE extraction_id = ? AND sensor = ? AND provider_product_id = ?;",
                    (str(extraction_id).strip(), norm_sensor, pid),
                ).fetchall()
            elif extraction_request_hash is not None and str(extraction_request_hash).strip():
                rows = conn.execute(
                    "SELECT * FROM products WHERE extraction_request_hash = ? AND sensor = ? AND provider_product_id = ?;",
                    (str(extraction_request_hash).strip(), norm_sensor, pid),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM products WHERE sensor = ? AND provider_product_id = ? ORDER BY stored_at DESC;",
                    (norm_sensor, pid),
                ).fetchall()

        if not rows:
            return None

        products = [self._row_to_product(r) for r in rows]
        if not has_physical_criteria:
            if len(products) > 1:
                # Never silently guess among multiple distinct physical extractions!
                return None
            return products[0]

        compatible = [
            p
            for p in products
            if self._is_extraction_compatible(
                p,
                extraction_id=extraction_id,
                extraction_request_hash=extraction_request_hash,
                acquisition_datetime=acquisition_datetime,
                crs=crs,
                transform=transform,
                affine_transform=affine_transform,
                width=width,
                height=height,
                bbox=bbox,
                pixel_resolution_m=pixel_resolution_m,
                bands=bands,
                band_units=band_units,
                resampling_method=resampling_method,
                operator_version=operator_version,
                qa_policy=qa_policy,
                require_exact_bands=False,
            )
        ]
        if not compatible:
            return None
        if len(compatible) > 1 and require_exact_extraction and extraction_id is None and extraction_request_hash is None:
            return None
        return compatible[0]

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
        affine_transform: Optional[Sequence[float]] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        bbox: Optional[Sequence[float]] = None,
        pixel_resolution_m: Optional[Any] = None,
        band_units: Optional[Mapping[str, str]] = None,
        resampling_method: Optional[str] = None,
        operator_version: Optional[str] = None,
        qa_policy: Optional[Any] = None,
        qa_valid_fraction: Optional[float] = None,
        provider_response_sha256: Optional[str] = None,
        exact_product_binding: Optional[bool] = None,
        content_sha256: Optional[str] = None,
        extraction_id: Optional[str] = None,
        extraction_request_hash: Optional[str] = None,
        requested_bands: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Store a verified satellite product keyed by deterministic ``extraction_id``.

        Never deduplicates solely by ``(sensor, provider_product_id)``. Raises
        ``ContentIntegrityError`` if an identical ``extraction_id`` yields a
        conflicting ``content_sha256``.
        """
        norm_sensor = _normalize_store_sensor(sensor)
        pid = str(provider_product_id or "").strip()
        if not pid:
            raise ContentIntegrityError("provider_product_id_required")

        # 1. Fail early if host free disk space is already below minimum before buffering
        self._check_disk_floor()

        # 2. Validate and serialize bands + compute content_sha256 BEFORE deduplication checks
        if not isinstance(bands, Mapping) or not bands:
            raise ContentIntegrityError("bands_mapping_required")

        normalized_arrays: Dict[str, np.ndarray] = {}
        serialized_files: Dict[str, bytes] = {}
        band_names: List[str] = []
        inferred_w: Optional[int] = None
        inferred_h: Optional[int] = None

        for raw_name, raw_arr in sorted(bands.items(), key=lambda kv: str(kv[0])):
            arr = np.asarray(raw_arr)
            if arr.dtype == object:
                raise ContentIntegrityError(f"object_dtype_forbidden:{raw_name}")
            if arr.size == 0 or not np.any(np.isfinite(arr)):
                raise ContentIntegrityError(f"empty_or_all_nan_band:{raw_name}")
            if np.any(np.isinf(arr)):
                raise ContentIntegrityError(f"infinite_values_in_band:{raw_name}")
            if inferred_h is None and arr.ndim >= 2:
                inferred_h = int(arr.shape[0])
                inferred_w = int(arr.shape[1])
            fname = _normalize_band_filename(str(raw_name))
            stem = fname[:-4]
            normalized_arrays[stem] = arr
            band_names.append(stem)

            buf = io.BytesIO()
            np.savez_compressed(buf, data=arr)
            serialized_files[fname] = buf.getvalue()

        incoming_band_hashes = {
            fname: _sha256_bytes(payload)
            for fname, payload in sorted(serialized_files.items())
        }
        computed_sha = _compute_bands_content_sha256(normalized_arrays)
        eff_sha = _strip_sha256_prefix(content_sha256)
        if eff_sha:
            if not _SHA256_RE.fullmatch(eff_sha):
                raise ContentIntegrityError(f"invalid_content_sha256:{content_sha256}")
        else:
            eff_sha = computed_sha

        meta_dict = dict(metadata or {})
        eff_acq = _normalize_acq_iso(
            acquisition_datetime or meta_dict.get("acquisition_datetime") or meta_dict.get("acquisition_time")
        )
        eff_crs = _normalize_crs(crs or meta_dict.get("crs"))
        raw_tf = affine_transform if affine_transform is not None else (transform if transform is not None else (meta_dict.get("affine_transform") or meta_dict.get("transform")))
        eff_transform = _normalize_float_seq(raw_tf)
        raw_bbox = bbox if bbox is not None else meta_dict.get("bbox")
        eff_bbox = _normalize_float_seq(raw_bbox)
        eff_width = int(width) if width is not None else (int(meta_dict["width"]) if meta_dict.get("width") is not None else inferred_w)
        eff_height = int(height) if height is not None else (int(meta_dict["height"]) if meta_dict.get("height") is not None else inferred_h)
        eff_res_raw = pixel_resolution_m if pixel_resolution_m is not None else meta_dict.get("pixel_resolution_m")
        eff_res_norm = _normalize_resolution_m(eff_res_raw)
        eff_res_scalar = (
            float(eff_res_norm[0])
            if isinstance(eff_res_norm, list) and eff_res_norm
            else (float(eff_res_norm) if isinstance(eff_res_norm, (int, float)) else None)
        )
        eff_band_units = _normalize_band_units(
            band_units if band_units is not None else meta_dict.get("band_units")
        )
        eff_resampling = _normalize_resampling(
            resampling_method if resampling_method is not None else meta_dict.get("resampling_method")
        )
        eff_op_ver = _normalize_operator_version(
            operator_version if operator_version is not None else meta_dict.get("operator_version")
        )
        eff_qa_policy = _normalize_qa_policy(
            qa_policy if qa_policy is not None else meta_dict.get("qa_policy")
        )
        eff_req_bands = _normalize_bands_list(requested_bands) if requested_bands is not None else _normalize_bands_list(band_names)
        if requested_bands is not None:
            actual_upper = {_normalize_band_stem_upper(b) for b in band_names}
            if not actual_upper.issubset(set(eff_req_bands)):
                raise ContentIntegrityError("actual_bands_exceed_requested_extraction_bands")

        computed_req_hash = compute_extraction_request_hash(
            sensor=norm_sensor,
            provider_product_id=pid,
            acquisition_datetime=eff_acq,
            crs=eff_crs,
            affine_transform=eff_transform,
            width=eff_width,
            height=eff_height,
            bbox=eff_bbox,
            pixel_resolution_m=eff_res_norm,
            bands=eff_req_bands,
            band_units=eff_band_units,
            resampling_method=eff_resampling,
            operator_version=eff_op_ver,
            qa_policy=eff_qa_policy,
        )
        if extraction_request_hash is not None:
            supplied_req = str(extraction_request_hash).strip().lower()
            if supplied_req != computed_req_hash:
                raise ContentIntegrityError(
                    f"extraction_request_hash_mismatch:supplied={supplied_req},computed={computed_req_hash}"
                )
        eff_req_hash = computed_req_hash
        computed_ext_id = compute_extraction_id_from_hash(eff_req_hash)
        if extraction_id is not None:
            supplied_ext = str(extraction_id).strip()
            if supplied_ext != computed_ext_id:
                raise ContentIntegrityError(
                    f"extraction_id_mismatch:supplied={supplied_ext},computed={computed_ext_id}"
                )
        eff_ext_id = computed_ext_id

        # 3. Extraction-qualified deduplication check (NEVER by sensor + provider_product_id alone!)
        existing = self.get_product(norm_sensor, pid, extraction_id=eff_ext_id)
        if existing is not None:
            if existing["content_sha256"] != eff_sha:
                raise ContentIntegrityError(
                    f"conflicting_content_sha256_for_extraction:{eff_ext_id}:existing={existing['content_sha256']},incoming={eff_sha}"
                )
            if not self._is_extraction_compatible(
                existing,
                extraction_id=eff_ext_id,
                extraction_request_hash=eff_req_hash,
                acquisition_datetime=eff_acq,
                crs=eff_crs,
                affine_transform=eff_transform,
                width=eff_width,
                height=eff_height,
                bbox=eff_bbox,
                pixel_resolution_m=eff_res_norm,
                band_units=eff_band_units,
                resampling_method=eff_resampling,
                operator_version=eff_op_ver,
                qa_policy=eff_qa_policy,
            ):
                raise ContentIntegrityError(f"incompatible_extraction_collision:{eff_ext_id}")
            blob_dir = Path(existing["blob_dir"])
            self._verify_blob_band_digests(blob_dir, incoming_band_hashes, eff_ext_id)
            self._validate_metadata_content_hash(meta_dict, eff_sha)
            return {
                "deduplicated_hit": True,
                "extraction_id": eff_ext_id,
                "extraction_request_hash": eff_req_hash,
                "content_sha256": existing["content_sha256"],
                "byte_size": existing["byte_size"],
                "blob_dir": str(blob_dir),
            }

        self._validate_metadata_content_hash(meta_dict, eff_sha)
        meta_dict.setdefault("sensor", norm_sensor)
        meta_dict.setdefault("provider_product_id", pid)
        meta_dict.setdefault("content_hash", eff_sha)
        meta_dict["extraction_id"] = eff_ext_id
        meta_dict["extraction_request_hash"] = eff_req_hash
        if eff_width is not None:
            meta_dict.setdefault("width", eff_width)
        if eff_height is not None:
            meta_dict.setdefault("height", eff_height)
        if eff_res_norm is not None:
            meta_dict.setdefault("pixel_resolution_m", eff_res_norm)
        if eff_resampling is not None:
            meta_dict.setdefault("resampling_method", eff_resampling)
        if eff_op_ver is not None:
            meta_dict.setdefault("operator_version", eff_op_ver)
        if eff_qa_policy is not None:
            meta_dict.setdefault("qa_policy", eff_qa_policy)

        meta_bytes = _canonical_json_bytes(meta_dict)
        serialized_files["metadata.json"] = meta_bytes

        checksums = {fname: _sha256_bytes(payload) for fname, payload in sorted(serialized_files.items())}
        checksums_bytes = _canonical_json_bytes(checksums)
        serialized_files["checksums.json"] = checksums_bytes

        total_byte_size = sum(len(payload) for payload in serialized_files.values())

        blob_relpath = f"blobs/{norm_sensor}/{eff_sha[:2]}/{eff_sha}_{eff_req_hash[:16]}"
        blob_dir = self.root_dir / blob_relpath

        blob_already_valid = False
        reservation_id = ""
        wrote_new_blob_dir = False
        try:
            if blob_dir.is_dir() and (blob_dir / "checksums.json").is_file():
                self._verify_blob_band_digests(blob_dir, incoming_band_hashes, eff_ext_id)
                blob_already_valid = True
            else:
                reservation_id = self.reserve_storage(eff_ext_id, total_byte_size)
                staging_dir = (
                    self.blobs_dir
                    / norm_sensor
                    / eff_sha[:2]
                    / f".tmp.{eff_sha}_{eff_req_hash[:16]}.{os.getpid()}.{time.time_ns()}"
                )
                staging_dir.mkdir(parents=True, exist_ok=True)
                try:
                    for fname, payload in serialized_files.items():
                        target_f = staging_dir / fname
                        _atomic_write_bytes(target_f, payload)
                        if self.read_only_blobs:
                            with contextlib.suppress(OSError):
                                os.chmod(target_f, 0o444)
                    blob_dir.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        os.replace(staging_dir, blob_dir)
                        wrote_new_blob_dir = True
                    except OSError:
                        if blob_dir.is_dir():
                            self._verify_blob_band_digests(blob_dir, incoming_band_hashes, eff_ext_id)
                            _rmtree_force(staging_dir)
                        else:
                            raise
                except Exception:
                    _rmtree_force(staging_dir)
                    raise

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
                    "SELECT content_sha256, byte_size, blob_relpath FROM products WHERE extraction_id = ?;",
                    (eff_ext_id,),
                ).fetchone()
                if row is not None:
                    if reservation_id:
                        conn.execute(
                            "DELETE FROM storage_reservations WHERE reservation_id = ?;",
                            (reservation_id,),
                        )
                    conn.execute("COMMIT;")
                    if str(row["content_sha256"]) != eff_sha:
                        raise ContentIntegrityError(
                            f"conflicting_content_sha256_for_extraction:{eff_ext_id}:existing={row['content_sha256']},incoming={eff_sha}"
                        )
                    existing_dir = self.root_dir / str(row["blob_relpath"])
                    self._verify_blob_band_digests(existing_dir, incoming_band_hashes, eff_ext_id)
                    return {
                        "deduplicated_hit": True,
                        "extraction_id": eff_ext_id,
                        "extraction_request_hash": eff_req_hash,
                        "content_sha256": str(row["content_sha256"]),
                        "byte_size": int(row["byte_size"]),
                        "blob_dir": str(existing_dir),
                    }
                if not blob_already_valid:
                    self._prune_expired_reservations(conn)
                    cur_bytes = self._current_total_bytes(conn)
                    other_reserved = int(
                        (
                            conn.execute(
                                "SELECT COALESCE(SUM(reserved_bytes), 0) AS r FROM storage_reservations WHERE reservation_id != ?;",
                                (reservation_id,),
                            ).fetchone()
                            or {"r": 0}
                        )["r"]
                        or 0
                    )
                    if (cur_bytes + other_reserved + total_byte_size) > self.max_storage_bytes:
                        conn.execute("ROLLBACK;")
                        raise StorageQuotaExceededError(
                            f"observation_store_quota_exceeded:current={cur_bytes},reserved={other_reserved},incoming={total_byte_size},max={self.max_storage_bytes}"
                        )
                conn.execute(
                    """
                    INSERT INTO products (
                        extraction_id, extraction_request_hash, sensor, provider_product_id,
                        content_sha256, byte_size, acquisition_datetime, crs, transform_json,
                        width, height, bbox_json, pixel_resolution_m, bands_json,
                        band_units_json, resampling_method, operator_version, qa_policy_json,
                        qa_valid_fraction, provider_response_sha256, exact_product_binding,
                        metadata_json, stored_at, blob_relpath
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        eff_ext_id,
                        eff_req_hash,
                        norm_sensor,
                        pid,
                        eff_sha,
                        int(total_byte_size),
                        eff_acq,
                        eff_crs,
                        _canonical_json_compact(eff_transform) if eff_transform is not None else None,
                        eff_width,
                        eff_height,
                        _canonical_json_compact(eff_bbox) if eff_bbox is not None else None,
                        eff_res_scalar,
                        json.dumps(sorted(band_names)),
                        _canonical_json_compact(eff_band_units) if eff_band_units else None,
                        eff_resampling,
                        eff_op_ver,
                        _canonical_json_compact(eff_qa_policy) if eff_qa_policy is not None else None,
                        float(eff_qa) if eff_qa is not None else None,
                        str(eff_resp_sha) if eff_resp_sha is not None else None,
                        1 if eff_exact else 0,
                        json.dumps(meta_dict, sort_keys=True, default=str),
                        stored_at,
                        blob_relpath,
                    ),
                )
                if reservation_id:
                    conn.execute(
                        "DELETE FROM storage_reservations WHERE reservation_id = ?;",
                        (reservation_id,),
                    )
                    reservation_id = ""
                conn.execute("COMMIT;")
        except Exception:
            if wrote_new_blob_dir:
                with contextlib.closing(self._connect()) as conn:
                    ref = conn.execute(
                        "SELECT 1 FROM products WHERE blob_relpath = ? LIMIT 1;",
                        (blob_relpath,),
                    ).fetchone()
                if ref is None:
                    _rmtree_force(blob_dir)
            raise
        finally:
            if reservation_id:
                with contextlib.suppress(Exception):
                    self.release_storage_reservation(reservation_id)

        return {
            "deduplicated_hit": False,
            "extraction_id": eff_ext_id,
            "extraction_request_hash": eff_req_hash,
            "content_sha256": eff_sha,
            "byte_size": int(total_byte_size),
            "blob_dir": str(blob_dir),
        }

    def _validate_existing_materialized_dir(
        self,
        dest_dir: Path,
        checksums: Mapping[str, str],
        product: Mapping[str, Any],
    ) -> None:
        """Revalidate all raster/metadata checksums and physical extraction metadata on an existing .SAFE dir."""
        if not dest_dir.is_dir() or dest_dir.is_symlink():
            raise ContentIntegrityError(f"invalid_materialized_dir:{dest_dir}")

        expected_files = {
            fname: sha
            for fname, sha in checksums.items()
            if fname.lower().endswith(".npz") or fname == "metadata.json"
        }
        for fname, expected_sha in expected_files.items():
            fpath = dest_dir / fname
            if not fpath.is_file() or fpath.is_symlink():
                raise ContentIntegrityError(f"missing_or_symlink_materialized_file:{fpath}")
            actual_sha = _sha256_bytes(fpath.read_bytes())
            if actual_sha != str(expected_sha).strip().lower():
                raise ContentIntegrityError(
                    f"materialized_checksum_mismatch:{fpath}:expected={expected_sha},actual={actual_sha}"
                )

        # Reject unexpected rogue .npz files in dest_dir
        expected_npz = {k for k in expected_files if k.lower().endswith(".npz")}
        for child in dest_dir.iterdir():
            if child.name.lower().endswith(".npz"):
                if child.is_symlink() or child.name not in expected_npz:
                    raise ContentIntegrityError(f"unexpected_or_symlink_materialized_npz:{child}")

        # Verify materialized metadata.json matches product extraction parameters
        meta_path = dest_dir / "metadata.json"
        try:
            mat_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ContentIntegrityError(f"corrupt_materialized_metadata:{meta_path}:{exc}") from exc
        if not isinstance(mat_meta, dict):
            raise ContentIntegrityError(f"invalid_materialized_metadata_type:{meta_path}")

        if mat_meta.get("extraction_id") and str(mat_meta["extraction_id"]) != str(product["extraction_id"]):
            raise ContentIntegrityError(
                f"materialized_extraction_id_mismatch:{mat_meta.get('extraction_id')}!={product['extraction_id']}"
            )
        if mat_meta.get("crs") is not None and product.get("crs") is not None:
            if _normalize_crs(mat_meta.get("crs")) != _normalize_crs(product.get("crs")):
                raise ContentIntegrityError("materialized_crs_mismatch")
        if mat_meta.get("bbox") is not None and product.get("bbox") is not None:
            if not _float_seq_close(_normalize_float_seq(mat_meta.get("bbox")), _normalize_float_seq(product.get("bbox"))):
                raise ContentIntegrityError("materialized_bbox_mismatch")
        if mat_meta.get("transform") is not None and product.get("transform") is not None:
            if not _float_seq_close(_normalize_float_seq(mat_meta.get("transform")), _normalize_float_seq(product.get("transform"))):
                raise ContentIntegrityError("materialized_transform_mismatch")
        if mat_meta.get("width") is not None and product.get("width") is not None:
            if int(mat_meta["width"]) != int(product["width"]):
                raise ContentIntegrityError("materialized_width_mismatch")
        if mat_meta.get("height") is not None and product.get("height") is not None:
            if int(mat_meta["height"]) != int(product["height"]):
                raise ContentIntegrityError("materialized_height_mismatch")
        if mat_meta.get("operator_version") is not None and product.get("operator_version") is not None:
            if _normalize_operator_version(mat_meta.get("operator_version")) != _normalize_operator_version(product.get("operator_version")):
                raise ContentIntegrityError("materialized_operator_version_mismatch")

    def materialize_for_plot(
        self,
        plot_id: str,
        geometry_hash: str,
        sensor: str,
        provider_product_id: str,
        target_scene_store_dir: Path | str,
        *,
        tenant_id: str = "",
        farm_id: str = "",
        extraction_id: Optional[str] = None,
        extraction_request_hash: Optional[str] = None,
        acquisition_datetime: Optional[str] = None,
        crs: Optional[str] = None,
        transform: Optional[Sequence[float]] = None,
        affine_transform: Optional[Sequence[float]] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        bbox: Optional[Sequence[float]] = None,
        pixel_resolution_m: Optional[Any] = None,
        bands: Optional[Sequence[str]] = None,
        band_units: Optional[Mapping[str, str]] = None,
        resampling_method: Optional[str] = None,
        operator_version: Optional[str] = None,
        qa_policy: Optional[Any] = None,
    ) -> Path:
        """Verify blob checksums & extraction compatibility and materialize ``<safe_product_dir>.SAFE/`` for a plot."""
        norm_sensor = _normalize_store_sensor(sensor)
        pid = str(provider_product_id or "").strip()
        p_id = str(plot_id or "").strip()
        g_hash = str(geometry_hash or "").strip()
        t_id = str(tenant_id or "").strip()
        f_id = str(farm_id or "").strip()
        if not p_id or not pid:
            raise ContentIntegrityError("plot_id_and_provider_product_id_required")

        has_criteria = any(
            v is not None
            for v in (
                extraction_id,
                extraction_request_hash,
                acquisition_datetime,
                crs,
                transform,
                affine_transform,
                width,
                height,
                bbox,
                pixel_resolution_m,
                bands,
                band_units,
                resampling_method,
                operator_version,
                qa_policy,
            )
        )

        # Check if multiple extractions exist when no criteria were supplied
        cnt = 0
        if not has_criteria:
            with contextlib.closing(self._connect()) as conn:
                cnt_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM products WHERE sensor = ? AND provider_product_id = ?;",
                    (norm_sensor, pid),
                ).fetchone()
                cnt = int(cnt_row["cnt"] or 0) if cnt_row is not None else 0
            if cnt > 1:
                raise ContentIntegrityError(
                    f"ambiguous_product_extractions_require_extraction_id:{norm_sensor}:{pid}:count={cnt}"
                )

        require_exact = extraction_id is None and extraction_request_hash is None
        product = self.get_product(
            norm_sensor,
            pid,
            extraction_id=extraction_id,
            extraction_request_hash=extraction_request_hash,
            acquisition_datetime=acquisition_datetime,
            crs=crs,
            transform=transform,
            affine_transform=affine_transform,
            width=width,
            height=height,
            bbox=bbox,
            pixel_resolution_m=pixel_resolution_m,
            bands=bands,
            band_units=band_units,
            resampling_method=resampling_method,
            operator_version=operator_version,
            qa_policy=qa_policy,
            require_exact_extraction=require_exact,
        )
        if product is None and not has_criteria and cnt == 1:
            # Single-product legacy lookup when no physical criteria were provided
            product = self.get_product(
                norm_sensor,
                pid,
                require_exact_extraction=False,
            )
        if product is None:
            if has_criteria:
                # Distinguish missing product vs ambiguous compatible extractions vs incompatible parameters
                with contextlib.closing(self._connect()) as conn:
                    all_rows = conn.execute(
                        "SELECT * FROM products WHERE sensor = ? AND provider_product_id = ? ORDER BY stored_at DESC;",
                        (norm_sensor, pid),
                    ).fetchall()
                if all_rows:
                    products = [self._row_to_product(r) for r in all_rows]
                    compatible = [
                        p
                        for p in products
                        if self._is_extraction_compatible(
                            p,
                            extraction_id=extraction_id,
                            extraction_request_hash=extraction_request_hash,
                            acquisition_datetime=acquisition_datetime,
                            crs=crs,
                            transform=transform,
                            affine_transform=affine_transform,
                            width=width,
                            height=height,
                            bbox=bbox,
                            pixel_resolution_m=pixel_resolution_m,
                            bands=bands,
                            band_units=band_units,
                            resampling_method=resampling_method,
                            operator_version=operator_version,
                            qa_policy=qa_policy,
                            require_exact_bands=False,
                        )
                    ]
                    if len(compatible) > 1:
                        raise ContentIntegrityError(
                            f"ambiguous_product_extractions_require_extraction_id:{norm_sensor}:{pid}:count={len(compatible)}"
                        )
                    raise ContentIntegrityError(
                        f"incompatible_extraction_parameters:{norm_sensor}:{pid}"
                    )
            raise FileNotFoundError(f"observation_product_not_found:{norm_sensor}:{pid}")

        blob_dir = Path(product["blob_dir"])
        checksums = self._verify_blob_dir(blob_dir)

        target_root = Path(target_scene_store_dir)
        target_root.mkdir(parents=True, exist_ok=True)
        safe_dir_name = _safe_product_dir_name(pid)
        dest_dir = target_root / safe_dir_name

        if dest_dir.exists():
            # Always revalidate existing materialization checksums & physical metadata!
            self._validate_existing_materialized_dir(dest_dir, checksums, product)
        else:
            tmp_dir = target_root / f".{safe_dir_name}.tmp.{os.getpid()}.{time.time_ns()}"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            try:
                for fname in sorted(checksums):
                    src_file = blob_dir / fname
                    dst_file = tmp_dir / fname
                    if fname.lower().endswith(".npz"):
                        # Protect immutable source blobs: hardlink ONLY if source is read-only (0o444);
                        # otherwise copy-isolate so mutations in dest_dir never corrupt source blobs.
                        if self.read_only_blobs or _is_file_read_only(src_file):
                            try:
                                os.link(src_file, dst_file)
                            except OSError:
                                shutil.copy2(src_file, dst_file)
                        else:
                            shutil.copy2(src_file, dst_file)
                    elif fname == "metadata.json":
                        shutil.copy2(src_file, dst_file)
                try:
                    os.replace(tmp_dir, dest_dir)
                except OSError:
                    if dest_dir.exists():
                        _rmtree_force(tmp_dir)
                        self._validate_existing_materialized_dir(dest_dir, checksums, product)
                    else:
                        raise
            except Exception:
                _rmtree_force(tmp_dir)
                raise

        eff_ext_id = str(product["extraction_id"])
        eff_csha = str(product["content_sha256"])
        parcel_obs_id = compute_parcel_observation_id(
            tenant_id=t_id,
            farm_id=f_id,
            plot_id=p_id,
            geometry_hash=g_hash,
            extraction_id=eff_ext_id,
            content_sha256=eff_csha,
        )
        linked_at = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT OR IGNORE INTO plot_projections (
                    tenant_id, farm_id, plot_id, geometry_hash, sensor, provider_product_id,
                    extraction_id, parcel_observation_id, content_sha256, materialized_dir, linked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (t_id, f_id, p_id, g_hash, norm_sensor, pid, eff_ext_id, parcel_obs_id, eff_csha, str(dest_dir), linked_at),
            )
            conn.execute("COMMIT;")

        return dest_dir

    def revalidate_stored_observations(
        self,
        *,
        sensor: Optional[str] = None,
        provider_product_id: Optional[str] = None,
        extraction_id: Optional[str] = None,
        validate_projections: bool = True,
        raise_on_error: bool = False,
    ) -> Dict[str, Any]:
        """Read-only integrity & metadata revalidation over stored products without rewriting worldline events."""
        clauses: List[str] = []
        params: List[Any] = []
        if sensor is not None and str(sensor).strip():
            clauses.append("sensor = ?")
            params.append(_normalize_store_sensor(sensor))
        if provider_product_id is not None and str(provider_product_id).strip():
            clauses.append("provider_product_id = ?")
            params.append(str(provider_product_id).strip())
        if extraction_id is not None and str(extraction_id).strip():
            clauses.append("extraction_id = ?")
            params.append(str(extraction_id).strip())
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        with contextlib.closing(self._connect()) as conn:
            prod_rows = conn.execute(
                f"SELECT * FROM products {where_sql} ORDER BY stored_at ASC;",
                params,
            ).fetchall()
            proj_rows = (
                conn.execute("SELECT * FROM plot_projections;").fetchall()
                if validate_projections
                else []
            )

        products_by_ext: Dict[str, Dict[str, Any]] = {}
        checksums_by_ext: Dict[str, Dict[str, str]] = {}
        valid_count = 0
        invalid_count = 0
        errors: List[Dict[str, Any]] = []

        for r in prod_rows:
            prod = self._row_to_product(r)
            ext_id = prod["extraction_id"]
            products_by_ext[ext_id] = prod
            blob_dir = Path(prod["blob_dir"])
            try:
                checksums = self._verify_blob_dir(blob_dir)
                meta_obj = json.loads((blob_dir / "metadata.json").read_text(encoding="utf-8"))
                if not isinstance(meta_obj, dict):
                    raise ContentIntegrityError("blob_metadata_not_dict")
                self._validate_metadata_content_hash(meta_obj, prod["content_sha256"])
                for fname in checksums:
                    if fname.lower().endswith(".npz"):
                        with np.load(blob_dir / fname, allow_pickle=False) as npz:
                            if "data" not in npz:
                                raise ContentIntegrityError(f"missing_data_key_in_npz:{fname}")
                            arr = np.asarray(npz["data"])
                            if arr.size == 0 or not np.any(np.isfinite(arr)) or np.any(np.isinf(arr)):
                                raise ContentIntegrityError(f"invalid_npz_array:{fname}")
                checksums_by_ext[ext_id] = checksums
                valid_count += 1
            except Exception as exc:
                invalid_count += 1
                errors.append(
                    {
                        "extraction_id": ext_id,
                        "sensor": prod["sensor"],
                        "provider_product_id": prod["provider_product_id"],
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

        proj_checked = 0
        proj_invalid = 0
        proj_errors: List[Dict[str, Any]] = []
        if validate_projections:
            for pr in proj_rows:
                ext_id = str(pr["extraction_id"] or "")
                if ext_id and ext_id not in products_by_ext and clauses:
                    continue
                proj_checked += 1
                mat_dir = Path(str(pr["materialized_dir"]))
                prod = products_by_ext.get(ext_id)
                checksums = checksums_by_ext.get(ext_id)
                if prod is None or checksums is None:
                    proj_invalid += 1
                    proj_errors.append(
                        {
                            "plot_id": str(pr["plot_id"]),
                            "extraction_id": ext_id,
                            "materialized_dir": str(mat_dir),
                            "error": "missing_or_invalid_parent_product_blob",
                        }
                    )
                    continue
                if not mat_dir.exists():
                    proj_invalid += 1
                    proj_errors.append(
                        {
                            "plot_id": str(pr["plot_id"]),
                            "extraction_id": ext_id,
                            "materialized_dir": str(mat_dir),
                            "error": "missing_materialized_dir",
                        }
                    )
                    continue
                try:
                    self._validate_existing_materialized_dir(mat_dir, checksums, prod)
                except Exception as exc:
                    proj_invalid += 1
                    proj_errors.append(
                        {
                            "plot_id": str(pr["plot_id"]),
                            "extraction_id": ext_id,
                            "materialized_dir": str(mat_dir),
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )

        report = {
            "root_dir": str(self.root_dir),
            "validated_count": len(prod_rows),
            "valid_count": valid_count,
            "invalid_count": invalid_count,
            "errors": errors,
            "projection_checked_count": proj_checked,
            "projection_invalid_count": proj_invalid,
            "projection_errors": proj_errors,
            "worldline_events_rewritten": False,
            "all_valid": (invalid_count == 0 and proj_invalid == 0),
        }
        if raise_on_error and not report["all_valid"]:
            raise ContentIntegrityError(
                f"stored_observation_revalidation_failed:invalid={invalid_count},proj_invalid={proj_invalid}"
            )
        return report

    def summary(
        self,
        *,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        plot_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return deduplication, quota, projection, and disk-space telemetry (optionally scoped)."""
        proj_clauses: List[str] = []
        proj_params: List[Any] = []
        if tenant_id is not None and str(tenant_id).strip():
            proj_clauses.append("tenant_id = ?")
            proj_params.append(str(tenant_id).strip())
        if farm_id is not None and str(farm_id).strip():
            proj_clauses.append("farm_id = ?")
            proj_params.append(str(farm_id).strip())
        if plot_id is not None and str(plot_id).strip():
            proj_clauses.append("plot_id = ?")
            proj_params.append(str(plot_id).strip())
        if geometry_hash is not None and str(geometry_hash).strip():
            proj_clauses.append("geometry_hash = ?")
            proj_params.append(str(geometry_hash).strip())

        is_scoped = bool(proj_clauses)
        proj_where = ("WHERE " + " AND ".join(proj_clauses)) if proj_clauses else ""

        with contextlib.closing(self._connect()) as conn:
            if is_scoped:
                proj_row = conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM plot_projections {proj_where};",
                    proj_params,
                ).fetchone()
                prod_row = conn.execute(
                    f"""
                    SELECT COUNT(DISTINCT p.extraction_id) AS cnt
                    FROM products p
                    INNER JOIN plot_projections pp ON pp.extraction_id = p.extraction_id
                    {proj_where.replace('tenant_id', 'pp.tenant_id').replace('farm_id', 'pp.farm_id').replace('plot_id', 'pp.plot_id').replace('geometry_hash', 'pp.geometry_hash')};
                    """,
                    proj_params,
                ).fetchone()
                blob_row = conn.execute(
                    f"""
                    SELECT COUNT(*) AS blob_cnt, COALESCE(SUM(byte_size), 0) AS total_bytes
                    FROM (
                        SELECT p.blob_relpath, MAX(p.byte_size) AS byte_size
                        FROM products p
                        INNER JOIN plot_projections pp ON pp.extraction_id = p.extraction_id
                        {proj_where.replace('tenant_id', 'pp.tenant_id').replace('farm_id', 'pp.farm_id').replace('plot_id', 'pp.plot_id').replace('geometry_hash', 'pp.geometry_hash')}
                        GROUP BY p.blob_relpath
                    );
                    """,
                    proj_params,
                ).fetchone()
                sensor_rows = conn.execute(
                    f"""
                    SELECT p.sensor AS sensor, COUNT(DISTINCT p.extraction_id) AS cnt
                    FROM products p
                    INNER JOIN plot_projections pp ON pp.extraction_id = p.extraction_id
                    {proj_where.replace('tenant_id', 'pp.tenant_id').replace('farm_id', 'pp.farm_id').replace('plot_id', 'pp.plot_id').replace('geometry_hash', 'pp.geometry_hash')}
                    GROUP BY p.sensor ORDER BY p.sensor;
                    """,
                    proj_params,
                ).fetchall()
            else:
                prod_row = conn.execute("SELECT COUNT(*) AS cnt FROM products;").fetchone()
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
                proj_row = conn.execute("SELECT COUNT(*) AS cnt FROM plot_projections;").fetchone()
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


def revalidate_stored_observations(
    store_or_root: ContentAddressedObservationStore | Path | str,
    *,
    sensor: Optional[str] = None,
    provider_product_id: Optional[str] = None,
    extraction_id: Optional[str] = None,
    validate_projections: bool = True,
    raise_on_error: bool = False,
) -> Dict[str, Any]:
    """Convenience helper to revalidate stored observations without modifying worldline events."""
    store = (
        store_or_root
        if isinstance(store_or_root, ContentAddressedObservationStore)
        else ContentAddressedObservationStore(store_or_root)
    )
    return store.revalidate_stored_observations(
        sensor=sensor,
        provider_product_id=provider_product_id,
        extraction_id=extraction_id,
        validate_projections=validate_projections,
        raise_on_error=raise_on_error,
    )


__all__ = [
    "StorageQuotaExceededError",
    "ContentIntegrityError",
    "ContentAddressedObservationStore",
    "compute_extraction_request_hash",
    "compute_extraction_id_from_hash",
    "compute_extraction_id",
    "compute_parcel_observation_id",
    "revalidate_stored_observations",
]

"""Transactional, append-only, tamper-evident V3 Prospective Forecast & Score Ledger.

Persists prospective forecast issuances and worldline-verified realization scores
inside 4-level collision-resistant partitions:
  ``<root>/<tenant_tok>/<farm_tok>/<plot_tok>/<geom_tok>/``

Storage architecture (V3-B):
  - ACID SQLite WAL store (``ledger.sqlite3``, ``PRAGMA synchronous=FULL``,
    ``BEGIN IMMEDIATE``, ``UNIQUE`` constraints, ``FOREIGN KEY`` links)
  - Canonical hash-chained JSONL append mirrors (``issuances.jsonl``, ``scores.jsonl``)
  - Detached HMAC-SHA256 external head anchor (``ledger_head_anchor.json``)
  - Read-only inspection compatibility for preserved pre-V3 cohort partitions
    without rewriting or backfilling historical records

Canonical 6-state verification lifecycle (B.3):
  - ``awaiting_future_observations``
  - ``awaiting_qualified_observation``
  - ``observation_rejected``
  - ``scored``
  - ``expired_unscored``
  - ``incomparable``
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import hmac
import json
import logging
import math
import os
import sqlite3
import sys
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from services.agribrain.world_model.canonical_worldline import (
    CanonicalWorldlineService,
    _parse_utc_iso,
)

from .world_model_contracts import (
    build_geographical_grid_identity,
    collision_safe_scope_token,
    verify_geographical_grid_alignment,
)

if sys.platform == "win32":  # pragma: no branch - platform lock backend
    import msvcrt
else:  # pragma: no cover
    import fcntl

logger = logging.getLogger(__name__)

WINDOW_STATUS_VALUES: Tuple[str, ...] = (
    "awaiting_future_observations",
    "awaiting_qualified_observation",
    "observation_rejected",
    "scored",
    "expired_unscored",
    "incomparable",
)

_LEGACY_STATUS_NORMALIZATION: Dict[str, str] = {
    "pending_awaiting_window": "awaiting_future_observations",
    "expired_unobserved_window": "expired_unscored",
    "expired_cloud_or_quality_rejected": "observation_rejected",
    "no_predicted_channels": "incomparable",
}

_CHANNEL_PHYSICAL_UNITS: Dict[str, Tuple[str, float, float]] = {
    "ndvi": ("dimensionless_index", -1.0, 1.0),
    "ndmi": ("dimensionless_index", -1.0, 1.0),
    "ndre": ("dimensionless_index", -1.0, 1.0),
    "evi": ("dimensionless_index", -1.0, 1.0),
    "ndwi": ("dimensionless_index", -1.0, 1.0),
    "bsi": ("dimensionless_index", -1.0, 1.0),
    "sar_vv": ("normalized_backscatter", 0.0, 1.0),
    "sar_vh": ("normalized_backscatter", 0.0, 1.0),
    "sar_ratio": ("normalized_backscatter", 0.0, 1.0),
}

_DISALLOWED_SYNTHETIC_SOURCES: frozenset[str] = frozenset({
    "mock",
    "synthetic",
    "simulated",
    "fallback",
    "heuristic",
    "stub",
    "manual_unverified",
    "unverified",
})

_ADMITTED_PHYSICAL_SOURCES: frozenset[str] = frozenset({
    "sentinel2",
    "sentinel-2",
    "s2",
    "sentinel1",
    "sentinel-1",
    "s1",
    "landsat",
    "planet",
    "in_situ_probe",
    "soil_probe",
    "field_sensor",
})

_DEV_ANCHOR_SECRET = "dev_ephemeral_prospective_ledger_anchor_secret_nonprod_v1"


class ProspectiveLedgerError(ValueError):
    """Base error for causal, scope, or authority violations in the prospective ledger."""


class ImmutableIssuanceError(ProspectiveLedgerError):
    """Raised on duplicate forecast IDs or attempts to modify stored issuances."""


class CausalIssuanceViolation(ProspectiveLedgerError):
    """Raised when knowledge cutoff, target window, or horizon violates causality."""


class RetroactiveOutcomeViolation(ProspectiveLedgerError):
    """Raised when attempting to score an observation committed before forecast issuance."""


class ImmutableScoreError(ProspectiveLedgerError):
    """Raised on duplicate scoring of the same (forecast_id, channel) pair."""


class IntegrityTamperError(ProspectiveLedgerError):
    """Raised when SQLite parity, hash-chain, SHA-256, or anchor verification fails."""


class ObservationQualificationError(ProspectiveLedgerError):
    """Raised when a candidate observation fails physical, quality, source, or geometry proof."""


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)


def _sha256_payload(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _strip_sha256_prefix(digest: str) -> str:
    clean = str(digest or "").strip().lower()
    if clean.startswith("sha256:"):
        return clean[len("sha256:"):]
    return clean


def _is_valid_sha256_hex(hex_str: str) -> bool:
    return len(hex_str) == 64 and all(ch in "0123456789abcdef" for ch in hex_str)


class _AtomicPreloadedRasterStore:
    """In-memory RasterStore facade serving strictly pre-hashed .npz band arrays (zero TOCTOU)."""

    def __init__(self, loaded_bands: Mapping[str, Any], safe_dir: Path) -> None:
        self._loaded_bands = dict(loaded_bands)
        self._safe_dir = Path(safe_dir).resolve()

    def load_band(self, path_str: str) -> Any:
        key = Path(str(path_str)).name
        if key not in self._loaded_bands:
            raise ObservationQualificationError(f"unhashed_npz_band_requested:{key}")
        return self._loaded_bands[key]


class _AtomicPreloadedSceneStore:
    """In-memory SceneProductStore facade bound to atomically loaded & hashed band arrays."""

    def __init__(self, *, base_dir: Any, loaded_bands: Mapping[str, Any], safe_dir: Path) -> None:
        self.base_dir = str(base_dir)
        self.safe_dir = Path(safe_dir)
        self.raster_store = _AtomicPreloadedRasterStore(loaded_bands, safe_dir)


def load_and_hash_scene_rasters_atomic(
    scene_store: Any,
    plot_id: str,
    scene_record: Mapping[str, Any],
    source_raw: Optional[str] = None,
) -> Tuple[str, Path, Dict[str, Any]]:
    """Open and load every .npz band in safe_dir ONCE, validate invariants, and hash in-memory arrays.

    Returns ``(computed_hash, safe_dir, loaded_bands_by_filename)`` so callers derive masks
    and physical channel values from the exact verified in-memory arrays without a second
    racy disk read (closing P1-02 TOCTOU).
    """
    import numpy as np

    from .historical_state_reconstructor import _resolve_safe_dir

    if scene_store is None or not hasattr(scene_store, "base_dir") or not hasattr(scene_store, "raster_store"):
        raise ObservationQualificationError("scene_store_with_raster_store_required_for_qualified_scene")

    scene_id = str(scene_record.get("scene_id") or "").strip()
    if not scene_id:
        raise ObservationQualificationError("qualified_scene_missing_scene_id")

    store_base = Path(str(scene_store.base_dir))
    safe_dir = _resolve_safe_dir(store_base, plot_id, dict(scene_record))
    if safe_dir is None and scene_record.get("scene_dir"):
        cand = Path(str(scene_record["scene_dir"]))
        try:
            cand_res = cand.resolve()
            base_res = store_base.resolve()
            if cand_res.is_dir() and (cand_res == base_res or base_res in cand_res.parents):
                safe_dir = cand_res
        except Exception:
            safe_dir = None
    if safe_dir is None or not safe_dir.is_dir() or not (safe_dir / "metadata.json").is_file():
        raise ObservationQualificationError(
            f"missing_scene_raster_directory_or_metadata:{plot_id}:{scene_id}"
        )

    eff_source = str(source_raw or "").strip().lower()
    if not eff_source:
        with contextlib.suppress(Exception):
            meta_obj = json.loads((safe_dir / "metadata.json").read_text(encoding="utf-8"))
            if isinstance(meta_obj, dict):
                eff_source = str(meta_obj.get("sensor") or meta_obj.get("source") or "").strip().lower()
    if not eff_source:
        eff_source = str(
            scene_record.get("source")
            or scene_record.get("sensor")
            or ""
        ).strip().lower()

    if "s2" in eff_source or "sentinel2" in eff_source or "sentinel-2" in eff_source:
        if not (safe_dir / "B04.npz").is_file() or not (safe_dir / "B08.npz").is_file():
            raise ObservationQualificationError(f"missing_required_s2_npz_bands:{scene_id}")
    elif "s1" in eff_source or "sentinel1" in eff_source or "sentinel-1" in eff_source:
        if not (safe_dir / "VV.npz").is_file():
            raise ObservationQualificationError(f"missing_required_s1_vv_npz_band:{scene_id}")

    npz_files = sorted(safe_dir.glob("*.npz"), key=lambda p: p.name)
    if not npz_files:
        raise ObservationQualificationError(f"no_npz_band_files_found_in_scene_store:{scene_id}")

    hasher = hashlib.sha256()
    loaded_bands: Dict[str, np.ndarray] = {}
    for npz_path in npz_files:
        try:
            band_arr = np.asarray(scene_store.raster_store.load_band(str(npz_path)), dtype=np.float64)
        except Exception as exc:
            raise ObservationQualificationError(
                f"corrupt_or_unreadable_npz_band:{npz_path.name}:{exc}"
            ) from exc
        if band_arr.size == 0 or not np.any(np.isfinite(band_arr)):
            raise ObservationQualificationError(f"empty_or_all_nan_npz_band:{npz_path.name}")
        if np.any(np.isinf(band_arr)):
            raise ObservationQualificationError(f"infinite_values_in_npz_band:{npz_path.name}")
        canon = np.ascontiguousarray(band_arr, dtype="<f8")
        hasher.update(f"{npz_path.name}:{canon.shape}:{canon.dtype}".encode("utf-8"))
        hasher.update(canon.tobytes())
        loaded_bands[npz_path.name] = canon

    return f"sha256:{hasher.hexdigest()}", safe_dir, loaded_bands


def compute_scene_raster_content_hash(
    scene_store: Any,
    plot_id: str,
    scene_meta: Mapping[str, Any],
    source_raw: str,
) -> Tuple[str, Path]:
    """Compute canonical sha256:<hex> directly over decoded on-disk .npz raster band arrays (P1-02)."""
    digest, safe_dir, _ = load_and_hash_scene_rasters_atomic(
        scene_store, plot_id, scene_meta, source_raw=source_raw,
    )
    return digest, safe_dir


def _norm_utc_iso(value: Any, *, field_name: str) -> datetime:
    dt = _parse_utc_iso(str(value or "").strip())
    if dt is None:
        raise ProspectiveLedgerError(f"Invalid or missing UTC ISO timestamp for {field_name}: {value!r}")
    return dt.astimezone(timezone.utc)


def _finite_float_or_none(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _gaussian_crps(y_obs: float, mu: float, sigma: float) -> float:
    sig = max(1e-4, float(sigma))
    z = (y_obs - mu) / sig
    pdf = math.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)
    cdf = 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))
    return sig * (z * (2.0 * cdf - 1.0) + 2.0 * pdf - 1.0 / math.sqrt(math.pi))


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


def _is_production_env() -> bool:
    env = (
        os.getenv("NODE_ENV")
        or os.getenv("AGRIBRAIN_ENV")
        or os.getenv("ENVIRONMENT")
        or ""
    ).strip().lower()
    return env in {"production", "prod", "staging"}


def _resolve_anchor_signing_key(*, require_production_anchor: bool) -> Tuple[Optional[bytes], str]:
    provisioned = (
        os.getenv("AGRIBRAIN_LEDGER_ANCHOR_SECRET")
        or os.getenv("AGRIBRAIN_CALIBRATION_TRUST_SECRET")
        or ""
    ).strip()
    if provisioned:
        return provisioned.encode("utf-8"), "PROVISIONED_HMAC_ANCHOR_SECRET"
    if require_production_anchor or _is_production_env():
        return None, "PRODUCTION_ANCHOR_SECRET_MISSING"
    return _DEV_ANCHOR_SECRET.encode("utf-8"), "DEV_EPHEMERAL_ANCHOR_NONPROD"


def _legacy_safe_part(val: str, default: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(val or default))


def _normalize_window_status(raw_status: Optional[str]) -> str:
    if raw_status in WINDOW_STATUS_VALUES:
        return str(raw_status)
    return _LEGACY_STATUS_NORMALIZATION.get(str(raw_status or ""), "awaiting_future_observations")


def predeclare_verification_window(
    issued_dt: datetime,
    target_dt: datetime,
    horizon_days: int,
    *,
    window_half_width_hours: Optional[float] = None,
) -> Tuple[datetime, datetime, Dict[str, Any]]:
    """Compute a deterministic, predeclared forward verification window prior to issuance."""
    if window_half_width_hours is not None and float(window_half_width_hours) > 0.0:
        half_h = float(window_half_width_hours)
        rule = "predeclared_custom_half_width_v1"
    else:
        h = int(horizon_days)
        half_h = 72.0 if h <= 7 else (120.0 if h <= 16 else 168.0)
        rule = "predeclared_symmetric_horizon_window_v1"

    min_start = issued_dt + timedelta(hours=12) if (target_dt - issued_dt) > timedelta(hours=12) else issued_dt + timedelta(seconds=1)
    win_start = max(min_start, target_dt - timedelta(hours=half_h))
    win_end = max(win_start, target_dt + timedelta(hours=half_h))
    return win_start, win_end, {
        "target_window_policy": rule,
        "window_half_width_hours": half_h,
    }


def _open_sqlite(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=FULL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=15000;")
    return conn


def _ensure_sqlite_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS ledger_scope (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            tenant_id TEXT NOT NULL,
            farm_id TEXT NOT NULL,
            plot_id TEXT NOT NULL,
            geometry_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS issuances (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            forecast_id TEXT NOT NULL UNIQUE,
            plot_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            farm_id TEXT NOT NULL,
            geometry_hash TEXT NOT NULL,
            issued_at TEXT NOT NULL,
            target_valid_time TEXT NOT NULL,
            target_window_start TEXT NOT NULL,
            target_window_end TEXT NOT NULL,
            horizon_days INTEGER NOT NULL,
            prev_record_sha256 TEXT NOT NULL UNIQUE,
            record_sha256 TEXT NOT NULL UNIQUE,
            payload_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS scores (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            score_id TEXT NOT NULL UNIQUE,
            forecast_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            issuance_record_sha256 TEXT NOT NULL,
            prev_score_sha256 TEXT NOT NULL UNIQUE,
            score_sha256 TEXT NOT NULL UNIQUE,
            payload_json TEXT NOT NULL,
            UNIQUE(forecast_id, channel),
            FOREIGN KEY(forecast_id) REFERENCES issuances(forecast_id) ON DELETE RESTRICT
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_issuances_prev_record_sha256
            ON issuances(prev_record_sha256);

        CREATE UNIQUE INDEX IF NOT EXISTS idx_scores_prev_score_sha256
            ON scores(prev_score_sha256);

        CREATE TABLE IF NOT EXISTS reconciliation_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            reconciled_at TEXT NOT NULL,
            state_json TEXT NOT NULL
        );
        """
    )


class _LedgerProcessLock:
    """In-process RLock + cross-process exclusive advisory file lock with bounded timeout."""

    _THREAD_LOCKS_GUARD = threading.Lock()
    _THREAD_LOCKS: Dict[str, threading.RLock] = {}

    def __init__(self, lock_path: Path, timeout_s: float = 15.0) -> None:
        self.lock_path = lock_path
        self.timeout_s = max(0.5, float(timeout_s))
        self._fh = None
        self._rlock: Optional[threading.RLock] = None
        self._thread_locked = False

    @classmethod
    def _get_thread_lock(cls, lock_path: Path) -> threading.RLock:
        key = str(lock_path.resolve())
        with cls._THREAD_LOCKS_GUARD:
            lock = cls._THREAD_LOCKS.get(key)
            if lock is None:
                lock = threading.RLock()
                cls._THREAD_LOCKS[key] = lock
            return lock

    def __enter__(self) -> "_LedgerProcessLock":
        deadline = time.monotonic() + self.timeout_s
        self._rlock = self._get_thread_lock(self.lock_path)
        if not self._rlock.acquire(timeout=self.timeout_s):
            raise TimeoutError(f"Timed out waiting for in-process prospective ledger lock: {self.lock_path}")
        self._thread_locked = True
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.lock_path.open("a+b")
            if sys.platform == "win32":
                self._fh.seek(0, os.SEEK_END)
                if self._fh.tell() == 0:
                    self._fh.write(b"\x00")
                    self._fh.flush()
                while True:
                    try:
                        self._fh.seek(0)
                        msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out waiting for prospective ledger lock: {self.lock_path}")
                        time.sleep(0.015)
            else:  # pragma: no cover
                while True:
                    try:
                        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out waiting for prospective ledger lock: {self.lock_path}")
                        time.sleep(0.015)
            return self
        except BaseException:
            if self._fh is not None:
                with contextlib.suppress(Exception):
                    self._fh.close()
                self._fh = None
            if self._thread_locked and self._rlock is not None:
                self._thread_locked = False
                self._rlock.release()
            raise

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        try:
            if self._fh is not None:
                try:
                    if sys.platform == "win32":
                        self._fh.seek(0)
                        msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:  # pragma: no cover
                        fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                finally:
                    self._fh.close()
                    self._fh = None
        finally:
            if self._thread_locked and self._rlock is not None:
                self._thread_locked = False
                self._rlock.release()


@dataclass(frozen=True)
class _ResolvedScope:
    scope_dir: Path
    anchor_path: Path
    is_legacy: bool
    tenant_id: str
    farm_id: Optional[str]
    plot_id: str
    geometry_hash: Optional[str]


@dataclass(frozen=True)
class ProspectiveForecastIssuance:
    """Immutable snapshot of a single issued prospective forecast."""

    ledger_schema_version: str
    forecast_id: str
    plot_id: str
    tenant_id: str
    farm_id: Optional[str]
    geometry_hash: str
    issued_at: str
    knowledge_cutoff_time: str
    target_valid_time: str
    target_window_start: str
    target_window_end: str
    horizon_days: int
    model_version: str
    calibration_version: str
    state_schema_version: str
    input_manifest_hash: str
    observation_lineage_hash: str
    crop_chronology_hash: str
    weather_lineage_hash: str
    specialist_config_hash: str
    complete_model_state: Dict[str, Any]
    crop_posterior: Dict[str, Any]
    weather_forecast: Dict[str, Any]
    channel_calibration: Dict[str, Any]
    specialist_outputs: Dict[str, Any]
    bma_weights: Dict[str, float]
    predicted_channels: Dict[str, Any]
    prev_record_sha256: str
    record_sha256: str
    target_window_policy: str = "caller_explicit_window"
    window_half_width_hours: Optional[float] = None
    issuance_cycle_id: Optional[str] = None
    server_recorded_at: Optional[str] = None
    issuance_authority_mode: str = "LIVE_PROSPECTIVE_SERVER_CLOCK"
    prospective_qualification_eligible: bool = True

    def body_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("record_sha256", None)
        return d

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ProspectiveScoreReceipt:
    """Immutable companion score receipt attached once realized future observation arrives."""

    score_schema_version: str
    score_id: str
    forecast_id: str
    issuance_record_sha256: str
    plot_id: str
    tenant_id: str
    channel: str
    observed_at: str
    obs_committed_at: str
    observation_content_hash: str
    y_obs: float
    y_pred: float
    pred_sigma: float
    y_pers: Optional[float]
    error: float
    abs_error: float
    squared_error: float
    persistence_squared_error: Optional[float]
    abs_z: float
    within_1sigma: bool
    within_2sigma: bool
    crps: float
    scored_at: str
    prev_score_sha256: str
    score_sha256: str
    worldline_verified: bool = False
    verification_mode: str = "caller_supplied_unverified"
    prediction_source: str = "calibrated"
    distribution_sigma_source: str = "sigma"
    matched_observation_event_id: Optional[str] = None
    matched_observation_event_hash: Optional[str] = None
    matched_scene_id: Optional[str] = None
    observation_source: Optional[str] = None
    observation_resolution_m: Optional[float] = None
    observation_spatial_support: Optional[str] = None
    actual_lead_days: Optional[float] = None
    window_offset_days: Optional[float] = None
    y_clim: Optional[float] = None
    clim_squared_error: Optional[float] = None
    issuance_cycle_id: Optional[str] = None
    spatial_verification: Optional[Dict[str, Any]] = None
    baseline_frozen_at_issuance: bool = False
    raster_content_hash_reverified: bool = False

    def body_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("score_sha256", None)
        return d

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ProspectiveForecastLedger:
    """SQLite-WAL + anchored hash-chained prospective forecast & observation ledger."""

    GENESIS_HASH = "0" * 64

    def __init__(
        self,
        root_dir: Path,
        *,
        anchor_root: Optional[Path] = None,
        require_worldline_proof: bool = False,
        require_production_anchor: Optional[bool] = None,
        enforce_server_issuance_clock: bool = False,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.anchor_root = Path(anchor_root) if anchor_root is not None else (self.root_dir.parent / "prospective_ledger_anchors")
        self.require_worldline_proof = bool(require_worldline_proof)
        self.require_production_anchor = (
            _is_production_env() if require_production_anchor is None else bool(require_production_anchor)
        )
        self.enforce_server_issuance_clock = bool(enforce_server_issuance_clock)
        self._last_recovery_events: List[Dict[str, Any]] = []

    def _canonical_rel_scope(
        self,
        *,
        tenant_id: str,
        farm_id: str,
        plot_id: str,
        geometry_hash: str,
    ) -> Path:
        return (
            Path(collision_safe_scope_token("t", tenant_id))
            / collision_safe_scope_token("f", farm_id)
            / collision_safe_scope_token("p", plot_id)
            / collision_safe_scope_token("g", geometry_hash)
        )

    def _legacy_matches_scope(
        self,
        legacy_dir: Path,
        *,
        farm_id: Optional[str],
        geometry_hash: Optional[str],
    ) -> bool:
        iss_file = legacy_dir / "issuances.jsonl"
        if not iss_file.is_file() or (legacy_dir / "ledger.sqlite3").is_file():
            return False
        if not farm_id and not geometry_hash:
            return True
        try:
            for line in iss_file.read_text(encoding="utf-8").splitlines():
                txt = line.strip()
                if not txt:
                    continue
                row = json.loads(txt)
                if not isinstance(row, dict):
                    continue
                if farm_id and str(row.get("farm_id") or "").strip() != str(farm_id).strip():
                    continue
                if geometry_hash and str(row.get("geometry_hash") or "").strip() != str(geometry_hash).strip():
                    continue
                return True
        except Exception:
            return False
        return False

    def _resolve_scope(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        require_complete_scope: bool = False,
        allow_legacy_readonly: bool = True,
    ) -> _ResolvedScope:
        t_str = str(tenant_id or "").strip()
        p_str = str(plot_id or "").strip()
        if not t_str or not p_str:
            raise ProspectiveLedgerError("tenant_id and plot_id are required for prospective ledger scope")

        f_str = str(farm_id).strip() if farm_id is not None and str(farm_id).strip() else None
        g_str = str(geometry_hash).strip() if geometry_hash is not None and str(geometry_hash).strip() else None

        leg_dir = self.root_dir / _legacy_safe_part(t_str, "default") / _legacy_safe_part(p_str, "plot")
        leg_anchor = self.anchor_root / _legacy_safe_part(t_str, "default") / _legacy_safe_part(p_str, "plot") / "ledger_head_anchor.json"

        if f_str and g_str:
            rel = self._canonical_rel_scope(tenant_id=t_str, farm_id=f_str, plot_id=p_str, geometry_hash=g_str)
            v3_dir = self.root_dir / rel
            if (
                (v3_dir / "ledger.sqlite3").is_file()
                or (v3_dir / "issuances.jsonl").is_file()
                or not allow_legacy_readonly
            ):
                return _ResolvedScope(
                    scope_dir=v3_dir,
                    anchor_path=self.anchor_root / rel / "ledger_head_anchor.json",
                    is_legacy=False,
                    tenant_id=t_str,
                    farm_id=f_str,
                    plot_id=p_str,
                    geometry_hash=g_str,
                )
            if allow_legacy_readonly and self._legacy_matches_scope(leg_dir, farm_id=f_str, geometry_hash=g_str):
                return _ResolvedScope(
                    scope_dir=leg_dir,
                    anchor_path=leg_anchor,
                    is_legacy=True,
                    tenant_id=t_str,
                    farm_id=f_str,
                    plot_id=p_str,
                    geometry_hash=g_str,
                )
            return _ResolvedScope(
                scope_dir=v3_dir,
                anchor_path=self.anchor_root / rel / "ledger_head_anchor.json",
                is_legacy=False,
                tenant_id=t_str,
                farm_id=f_str,
                plot_id=p_str,
                geometry_hash=g_str,
            )

        if require_complete_scope:
            raise ProspectiveLedgerError(
                f"complete_4part_scope_required:tenant_id={t_str},farm_id={f_str},plot_id={p_str},geometry_hash={g_str}"
            )

        t_dir = self.root_dir / collision_safe_scope_token("t", t_str)
        p_tok = collision_safe_scope_token("p", p_str)
        f_tok = collision_safe_scope_token("f", f_str) if f_str else None
        g_tok = collision_safe_scope_token("g", g_str) if g_str else None

        matches: List[Path] = []
        if t_dir.is_dir():
            for f_dir in sorted(t_dir.iterdir()):
                if not f_dir.is_dir():
                    continue
                if f_tok is not None and f_dir.name != f_tok:
                    continue
                p_dir = f_dir / p_tok
                if not p_dir.is_dir():
                    continue
                for g_dir in sorted(p_dir.iterdir()):
                    if not g_dir.is_dir():
                        continue
                    if g_tok is not None and g_dir.name != g_tok:
                        continue
                    if (g_dir / "ledger.sqlite3").is_file() or (g_dir / "issuances.jsonl").is_file():
                        matches.append(g_dir)

        if len(matches) == 1:
            m = matches[0]
            rel = m.relative_to(self.root_dir)
            return _ResolvedScope(
                scope_dir=m,
                anchor_path=self.anchor_root / rel / "ledger_head_anchor.json",
                is_legacy=False,
                tenant_id=t_str,
                farm_id=f_str,
                plot_id=p_str,
                geometry_hash=g_str,
            )
        if len(matches) > 1:
            raise ProspectiveLedgerError(
                f"ambiguous_ledger_scope_multiple_partitions:tenant_id={t_str},plot_id={p_str},partitions={len(matches)}"
            )

        if allow_legacy_readonly and self._legacy_matches_scope(leg_dir, farm_id=f_str, geometry_hash=g_str):
            return _ResolvedScope(
                scope_dir=leg_dir,
                anchor_path=leg_anchor,
                is_legacy=True,
                tenant_id=t_str,
                farm_id=f_str,
                plot_id=p_str,
                geometry_hash=g_str,
            )

        empty_rel = self._canonical_rel_scope(
            tenant_id=t_str,
            farm_id=f_str or "__unscoped__",
            plot_id=p_str,
            geometry_hash=g_str or "__unscoped__",
        )
        return _ResolvedScope(
            scope_dir=self.root_dir / empty_rel,
            anchor_path=self.anchor_root / empty_rel / "ledger_head_anchor.json",
            is_legacy=False,
            tenant_id=t_str,
            farm_id=f_str,
            plot_id=p_str,
            geometry_hash=g_str,
        )

    def _scope_dir(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
    ) -> Path:
        return self._resolve_scope(
            plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geometry_hash,
        ).scope_dir

    def _anchor_path(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
    ) -> Path:
        return self._resolve_scope(
            plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geometry_hash,
        ).anchor_path

    def _lock_path(self, scope: _ResolvedScope) -> Path:
        return scope.scope_dir / ".prospective_ledger.lock"

    def _sqlite_path(self, scope: _ResolvedScope) -> Path:
        return scope.scope_dir / "ledger.sqlite3"

    def _wal_path(
        self,
        scope: Optional[_ResolvedScope] = None,
        *,
        plot_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
    ) -> Path:
        sc = scope or self._resolve_scope(
            plot_id=str(plot_id or ""),
            tenant_id=str(tenant_id or ""),
            farm_id=farm_id,
            geometry_hash=geometry_hash,
        )
        return sc.scope_dir / ".pending_append.json"

    def _reconciliation_state_path(self, scope: _ResolvedScope) -> Path:
        return scope.scope_dir / "reconciliation_state.json"

    def _issuance_path(
        self,
        scope: Optional[_ResolvedScope] = None,
        *,
        plot_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
    ) -> Path:
        sc = scope or self._resolve_scope(
            plot_id=str(plot_id or ""),
            tenant_id=str(tenant_id or ""),
            farm_id=farm_id,
            geometry_hash=geometry_hash,
        )
        return sc.scope_dir / "issuances.jsonl"

    def _scores_path(
        self,
        scope: Optional[_ResolvedScope] = None,
        *,
        plot_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
    ) -> Path:
        sc = scope or self._resolve_scope(
            plot_id=str(plot_id or ""),
            tenant_id=str(tenant_id or ""),
            farm_id=farm_id,
            geometry_hash=geometry_hash,
        )
        return sc.scope_dir / "scores.jsonl"

    def _quarantine_or_recover_tail(self, path: Path, wal_path: Path) -> None:
        """Recover cleanly from interrupted partial-line EOF writes without masking committed tampering."""
        if not path.is_file():
            return
        raw = path.read_bytes()
        if not raw:
            return
        has_incomplete_eof = not raw.endswith(b"\n")
        if has_incomplete_eof:
            last_nl = raw.rfind(b"\n")
            tail_bytes = raw[last_nl + 1:] if last_nl >= 0 else raw
            tail_str = tail_bytes.decode("utf-8", errors="replace").strip()
            tail_is_valid_json = False
            if tail_str:
                try:
                    obj = json.loads(tail_str)
                    tail_is_valid_json = isinstance(obj, dict)
                except json.JSONDecodeError:
                    tail_is_valid_json = False
            if not tail_is_valid_json or wal_path.is_file():
                clean_bytes = raw[: last_nl + 1] if last_nl >= 0 else b""
                with path.open("wb") as fh:
                    fh.write(clean_bytes)
                    fh.flush()
                    os.fsync(fh.fileno())
                self._last_recovery_events.append({
                    "path": str(path),
                    "recovered_at": datetime.now(timezone.utc).isoformat(),
                    "action": "truncated_uncommitted_partial_eof_tail",
                    "discarded_bytes": len(tail_bytes),
                })

    def _read_jsonl(self, path: Path, *, wal_path: Optional[Path] = None) -> List[Dict[str, Any]]:
        if not path.is_file():
            return []
        if wal_path is not None:
            self._quarantine_or_recover_tail(path, wal_path)
        rows: List[Dict[str, Any]] = []
        for idx, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines()):
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError as exc:
                raise IntegrityTamperError(f"Malformed JSONL record in {path.name} at line {idx + 1}: {exc}") from exc
            if not isinstance(parsed, dict):
                raise IntegrityTamperError(f"Non-object JSONL record in {path.name} at line {idx + 1}")
            rows.append(parsed)
        return rows

    def _compute_anchor_hmac(self, anchor_body: Mapping[str, Any]) -> Tuple[Optional[str], str]:
        key, tier = _resolve_anchor_signing_key(require_production_anchor=self.require_production_anchor)
        if key is None:
            return None, tier
        digest = hmac.new(key, _canonical_json(anchor_body).encode("utf-8"), hashlib.sha256).hexdigest()
        return digest, tier

    def _write_external_anchor(
        self,
        *,
        scope: _ResolvedScope,
        issuance_count: int,
        issuance_head_sha256: Optional[str],
        score_count: int,
        score_head_sha256: Optional[str],
    ) -> None:
        body = {
            "anchor_schema_version": "asmae_prospective_anchor_v2",
            "plot_id": scope.plot_id,
            "tenant_id": scope.tenant_id,
            "farm_id": scope.farm_id,
            "geometry_hash": scope.geometry_hash,
            "issuance_count": int(issuance_count),
            "issuance_head_sha256": issuance_head_sha256,
            "score_count": int(score_count),
            "score_head_sha256": score_head_sha256,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        sig, tier = self._compute_anchor_hmac(body)
        if self.require_production_anchor and sig is None:
            raise IntegrityTamperError("production_ledger_anchor_secret_missing")
        payload = {**body, "anchor_authority_tier": tier, "hmac_sha256": sig}
        _atomic_write_text(scope.anchor_path, json.dumps(payload, sort_keys=True, indent=2))

    def _verify_external_anchor(
        self,
        *,
        scope: _ResolvedScope,
        issuance_count: int,
        issuance_head_sha256: Optional[str],
        score_count: int,
        score_head_sha256: Optional[str],
    ) -> Dict[str, Any]:
        if not scope.anchor_path.is_file():
            return {
                "external_anchor_present": False,
                "anchor_verified": False,
                "anchor_authority_tier": "UNANCHORED_LEGACY_OR_EMPTY",
            }
        try:
            anchor = json.loads(scope.anchor_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise IntegrityTamperError(f"Corrupt external ledger anchor: {exc}") from exc
        if not isinstance(anchor, dict):
            raise IntegrityTamperError("External ledger anchor is not a JSON object")

        stored_sig = anchor.get("hmac_sha256")
        anchor_body = {k: v for k, v in anchor.items() if k not in ("hmac_sha256", "anchor_authority_tier")}
        expected_sig, tier = self._compute_anchor_hmac(anchor_body)
        if stored_sig is not None and expected_sig is not None and not hmac.compare_digest(str(stored_sig), str(expected_sig)):
            raise IntegrityTamperError("External ledger anchor HMAC verification failed")
        if self.require_production_anchor and (
            anchor.get("anchor_authority_tier") != "PROVISIONED_HMAC_ANCHOR_SECRET" or expected_sig is None
        ):
            raise IntegrityTamperError("External ledger anchor lacks production HMAC trust")

        if (
            int(anchor.get("issuance_count", -1)) != int(issuance_count)
            or anchor.get("issuance_head_sha256") != issuance_head_sha256
            or int(anchor.get("score_count", -1)) != int(score_count)
            or anchor.get("score_head_sha256") != score_head_sha256
        ):
            raise IntegrityTamperError(
                f"External ledger anchor mismatch: anchor=({anchor.get('issuance_count')}, {anchor.get('score_count')}) "
                f"vs files=({issuance_count}, {score_count})"
            )
        return {
            "external_anchor_present": True,
            "anchor_verified": True,
            "anchor_authority_tier": anchor.get("anchor_authority_tier") or tier,
        }

    def _verify_sqlite_parity(
        self,
        *,
        scope: _ResolvedScope,
        iss_rows: Sequence[Mapping[str, Any]],
        scr_rows: Sequence[Mapping[str, Any]],
    ) -> bool:
        db_path = self._sqlite_path(scope)
        if not db_path.is_file():
            if iss_rows or scr_rows:
                raise IntegrityTamperError(
                    f"Missing SQLite ledger backing store for non-empty V3 partition: {db_path}"
                )
            return False

        with contextlib.closing(_open_sqlite(db_path)) as conn:
            scope_row = conn.execute(
                "SELECT tenant_id, farm_id, plot_id, geometry_hash FROM ledger_scope WHERE id = 1"
            ).fetchone()
            if scope_row is not None:
                if (
                    str(scope_row["tenant_id"]) != scope.tenant_id
                    or str(scope_row["plot_id"]) != scope.plot_id
                    or (scope.farm_id and str(scope_row["farm_id"]) != scope.farm_id)
                    or (scope.geometry_hash and str(scope_row["geometry_hash"]) != scope.geometry_hash)
                ):
                    raise IntegrityTamperError("SQLite ledger_scope identity mismatch against partition path")

            db_iss = conn.execute(
                "SELECT forecast_id, record_sha256, payload_json FROM issuances ORDER BY seq ASC"
            ).fetchall()
            db_scr = conn.execute(
                "SELECT score_id, score_sha256, payload_json FROM scores ORDER BY seq ASC"
            ).fetchall()

        if len(db_iss) != len(iss_rows):
            raise IntegrityTamperError(
                f"SQLite vs JSONL issuance count mismatch: sqlite={len(db_iss)} vs jsonl={len(iss_rows)}"
            )
        for idx, (db_r, json_r) in enumerate(zip(db_iss, iss_rows)):
            if str(db_r["forecast_id"]) != str(json_r.get("forecast_id") or "") or str(db_r["record_sha256"]) != str(
                json_r.get("record_sha256") or ""
            ):
                raise IntegrityTamperError(f"SQLite vs JSONL issuance mismatch at index {idx}")
            if str(db_r["payload_json"]) != _canonical_json(json_r):
                raise IntegrityTamperError(f"SQLite vs JSONL issuance payload tamper at index {idx}")

        if len(db_scr) != len(scr_rows):
            raise IntegrityTamperError(
                f"SQLite vs JSONL score count mismatch: sqlite={len(db_scr)} vs jsonl={len(scr_rows)}"
            )
        for idx, (db_s, json_s) in enumerate(zip(db_scr, scr_rows)):
            if str(db_s["score_id"]) != str(json_s.get("score_id") or "") or str(db_s["score_sha256"]) != str(
                json_s.get("score_sha256") or ""
            ):
                raise IntegrityTamperError(f"SQLite vs JSONL score mismatch at index {idx}")
            if str(db_s["payload_json"]) != _canonical_json(json_s):
                raise IntegrityTamperError(f"SQLite vs JSONL score payload tamper at index {idx}")
        return True

    def _recover_interrupted_sqlite_tail_if_needed(
        self,
        *,
        scope: _ResolvedScope,
        iss_file: Path,
        scr_file: Path,
        wal_path: Path,
        wal_meta: Mapping[str, Any],
        iss_rows: List[Dict[str, Any]],
        scr_rows: List[Dict[str, Any]],
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Deterministically replay committed SQLite tail rows when crash occurred before JSONL/anchor flush."""
        db_path = self._sqlite_path(scope)
        if not db_path.is_file():
            if not iss_rows and not scr_rows:
                wal_path.unlink(missing_ok=True)
                return iss_rows, scr_rows
            raise IntegrityTamperError(
                f"Missing SQLite ledger backing store for non-empty V3 partition: {db_path}"
            )

        with contextlib.closing(_open_sqlite(db_path)) as conn:
            scope_row = conn.execute(
                "SELECT tenant_id, farm_id, plot_id, geometry_hash FROM ledger_scope WHERE id = 1"
            ).fetchone()
            if scope_row is not None:
                if (
                    str(scope_row["tenant_id"]) != scope.tenant_id
                    or str(scope_row["plot_id"]) != scope.plot_id
                    or (scope.farm_id and str(scope_row["farm_id"]) != scope.farm_id)
                    or (scope.geometry_hash and str(scope_row["geometry_hash"]) != scope.geometry_hash)
                ):
                    raise IntegrityTamperError("SQLite ledger_scope identity mismatch against partition path")

            db_iss = conn.execute(
                "SELECT seq, forecast_id, prev_record_sha256, record_sha256, payload_json FROM issuances ORDER BY seq ASC"
            ).fetchall()
            db_scr = conn.execute(
                "SELECT seq, score_id, forecast_id, issuance_record_sha256, prev_score_sha256, score_sha256, payload_json FROM scores ORDER BY seq ASC"
            ).fetchall()

        if len(iss_rows) > len(db_iss) or len(scr_rows) > len(db_scr):
            raise IntegrityTamperError(
                f"SQLite vs JSONL count mismatch during recovery: sqlite=({len(db_iss)},{len(db_scr)}) vs jsonl=({len(iss_rows)},{len(scr_rows)})"
            )

        parsed_db_iss: List[Dict[str, Any]] = []
        db_iss_by_id: Dict[str, Dict[str, Any]] = {}
        prev_iss = self.GENESIS_HASH
        for idx, db_r in enumerate(db_iss):
            try:
                p_row = json.loads(str(db_r["payload_json"]))
            except Exception as exc:
                raise IntegrityTamperError(f"Malformed SQLite issuance payload_json at index {idx}") from exc
            if not isinstance(p_row, dict) or _canonical_json(p_row) != str(db_r["payload_json"]):
                raise IntegrityTamperError(f"Non-canonical SQLite issuance payload_json at index {idx}")
            if str(db_r["prev_record_sha256"]) != prev_iss or str(p_row.get("prev_record_sha256") or "") != prev_iss:
                raise IntegrityTamperError(f"SQLite issuance chain link mismatch at index {idx}")
            body = {k: v for k, v in p_row.items() if k != "record_sha256"}
            expected_sha = _sha256_payload(body)
            if str(db_r["record_sha256"]) != expected_sha or str(p_row.get("record_sha256") or "") != expected_sha:
                raise IntegrityTamperError(f"SQLite issuance content hash tampered at index {idx}")
            prev_iss = expected_sha
            parsed_db_iss.append(p_row)
            db_iss_by_id[str(p_row.get("forecast_id"))] = p_row

        parsed_db_scr: List[Dict[str, Any]] = []
        prev_scr = self.GENESIS_HASH
        for idx, db_s in enumerate(db_scr):
            try:
                p_scr = json.loads(str(db_s["payload_json"]))
            except Exception as exc:
                raise IntegrityTamperError(f"Malformed SQLite score payload_json at index {idx}") from exc
            if not isinstance(p_scr, dict) or _canonical_json(p_scr) != str(db_s["payload_json"]):
                raise IntegrityTamperError(f"Non-canonical SQLite score payload_json at index {idx}")
            if str(db_s["prev_score_sha256"]) != prev_scr or str(p_scr.get("prev_score_sha256") or "") != prev_scr:
                raise IntegrityTamperError(f"SQLite score chain link mismatch at index {idx}")
            fid = str(p_scr.get("forecast_id") or "")
            iss_ref = db_iss_by_id.get(fid)
            if iss_ref is None or str(db_s["issuance_record_sha256"]) != str(iss_ref.get("record_sha256") or "") or str(
                p_scr.get("issuance_record_sha256") or ""
            ) != str(iss_ref.get("record_sha256") or ""):
                raise IntegrityTamperError(f"SQLite score references missing or mismatched issuance {fid}")
            body = {k: v for k, v in p_scr.items() if k != "score_sha256"}
            expected_sha = _sha256_payload(body)
            if str(db_s["score_sha256"]) != expected_sha or str(p_scr.get("score_sha256") or "") != expected_sha:
                raise IntegrityTamperError(f"SQLite score content hash tampered at index {idx}")
            prev_scr = expected_sha
            parsed_db_scr.append(p_scr)

        for idx, json_r in enumerate(iss_rows):
            if _canonical_json(json_r) != str(db_iss[idx]["payload_json"]):
                raise IntegrityTamperError(f"Prefix issuance mismatch during WAL recovery at index {idx}")
        for idx, json_s in enumerate(scr_rows):
            if _canonical_json(json_s) != str(db_scr[idx]["payload_json"]):
                raise IntegrityTamperError(f"Prefix score mismatch during WAL recovery at index {idx}")

        replayed_iss_n = len(db_iss) - len(iss_rows)
        replayed_scr_n = len(db_scr) - len(scr_rows)
        cur_iss_head = prev_iss if db_iss else None
        cur_scr_head = prev_scr if db_scr else None

        if replayed_iss_n > 0 or replayed_scr_n > 0:
            if replayed_iss_n > 0:
                iss_file.parent.mkdir(parents=True, exist_ok=True)
                with iss_file.open("a", encoding="utf-8") as fh:
                    for db_r in db_iss[len(iss_rows):]:
                        fh.write(str(db_r["payload_json"]) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                iss_rows = list(parsed_db_iss)
            if replayed_scr_n > 0:
                scr_file.parent.mkdir(parents=True, exist_ok=True)
                with scr_file.open("a", encoding="utf-8") as fh:
                    for db_s in db_scr[len(scr_rows):]:
                        fh.write(str(db_s["payload_json"]) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                scr_rows = list(parsed_db_scr)

            self._write_external_anchor(
                scope=scope,
                issuance_count=len(iss_rows),
                issuance_head_sha256=cur_iss_head,
                score_count=len(scr_rows),
                score_head_sha256=cur_scr_head,
            )
            self._last_recovery_events.append({
                "scope_dir": str(scope.scope_dir),
                "recovered_at": datetime.now(timezone.utc).isoformat(),
                "action": "replayed_committed_sqlite_tail_to_jsonl",
                "replayed_issuance_count": replayed_iss_n,
                "replayed_score_count": replayed_scr_n,
            })
            wal_path.unlink(missing_ok=True)
            return iss_rows, scr_rows

        target_rec_hash = str(wal_meta.get("record_hash") or "")
        if (db_iss or db_scr) and target_rec_hash and target_rec_hash in {cur_iss_head, cur_scr_head}:
            need_anchor_refresh = False
            if not scope.anchor_path.is_file():
                if len(db_iss) + len(db_scr) == 1:
                    need_anchor_refresh = True
            else:
                try:
                    self._verify_external_anchor(
                        scope=scope,
                        issuance_count=len(iss_rows),
                        issuance_head_sha256=cur_iss_head,
                        score_count=len(scr_rows),
                        score_head_sha256=cur_scr_head,
                    )
                except IntegrityTamperError:
                    prev_iss_head = str(db_iss[-2]["record_sha256"]) if len(db_iss) >= 2 else None
                    prev_scr_head = str(db_scr[-2]["score_sha256"]) if len(db_scr) >= 2 else None
                    if target_rec_hash == cur_iss_head:
                        self._verify_external_anchor(
                            scope=scope,
                            issuance_count=len(iss_rows) - 1,
                            issuance_head_sha256=prev_iss_head,
                            score_count=len(scr_rows),
                            score_head_sha256=cur_scr_head,
                        )
                        need_anchor_refresh = True
                    elif target_rec_hash == cur_scr_head:
                        self._verify_external_anchor(
                            scope=scope,
                            issuance_count=len(iss_rows),
                            issuance_head_sha256=cur_iss_head,
                            score_count=len(scr_rows) - 1,
                            score_head_sha256=prev_scr_head,
                        )
                        need_anchor_refresh = True
            if need_anchor_refresh:
                self._write_external_anchor(
                    scope=scope,
                    issuance_count=len(iss_rows),
                    issuance_head_sha256=cur_iss_head,
                    score_count=len(scr_rows),
                    score_head_sha256=cur_scr_head,
                )
                self._last_recovery_events.append({
                    "scope_dir": str(scope.scope_dir),
                    "recovered_at": datetime.now(timezone.utc).isoformat(),
                    "action": "refreshed_interrupted_external_anchor",
                    "record_hash": target_rec_hash,
                })

        wal_path.unlink(missing_ok=True)
        return iss_rows, scr_rows

    def _verify_chain_unlocked(self, scope: _ResolvedScope) -> Dict[str, Any]:
        iss_file = self._issuance_path(scope)
        scr_file = self._scores_path(scope)
        wal_path = self._wal_path(scope)

        if scope.is_legacy:
            # Read-only legacy inspection: never modify JSONL, WAL, or SQLite on pre-V3 archives.
            iss_rows_all = self._read_jsonl(iss_file, wal_path=None)
            scr_rows_all = self._read_jsonl(scr_file, wal_path=None)
            iss_by_id: Dict[str, Dict[str, Any]] = {}
            prev_iss = self.GENESIS_HASH
            for idx, row in enumerate(iss_rows_all):
                if str(row.get("prev_record_sha256") or "") != prev_iss:
                    raise IntegrityTamperError(f"Legacy issuance chain link mismatch at index {idx}")
                body = {k: v for k, v in row.items() if k != "record_sha256"}
                if str(row.get("record_sha256") or "") != _sha256_payload(body):
                    raise IntegrityTamperError(f"Legacy issuance content hash tampered at index {idx}")
                prev_iss = str(row.get("record_sha256") or "")
                iss_by_id[str(row.get("forecast_id"))] = row

            prev_scr = self.GENESIS_HASH
            for idx, row in enumerate(scr_rows_all):
                if str(row.get("prev_score_sha256") or "") != prev_scr:
                    raise IntegrityTamperError(f"Legacy score chain link mismatch at index {idx}")
                body = {k: v for k, v in row.items() if k != "score_sha256"}
                if str(row.get("score_sha256") or "") != _sha256_payload(body):
                    raise IntegrityTamperError(f"Legacy score content hash tampered at index {idx}")
                prev_scr = str(row.get("score_sha256") or "")

            iss_rows = [
                r for r in iss_rows_all
                if (not scope.farm_id or str(r.get("farm_id") or "").strip() == scope.farm_id)
                and (not scope.geometry_hash or str(r.get("geometry_hash") or "").strip() == scope.geometry_hash)
            ]
            kept_fids = {str(r.get("forecast_id")) for r in iss_rows}
            scr_rows = [r for r in scr_rows_all if str(r.get("forecast_id")) in kept_fids]
            iss_head = prev_iss if iss_rows_all else None
            scr_head = prev_scr if scr_rows_all else None
            anchor_info = self._verify_external_anchor(
                scope=scope,
                issuance_count=len(iss_rows_all),
                issuance_head_sha256=iss_head,
                score_count=len(scr_rows_all),
                score_head_sha256=scr_head,
            )
            return {
                "chain_valid": True,
                "sqlite_verified": False,
                "is_legacy": True,
                "issuance_count": len(iss_rows),
                "score_count": len(scr_rows),
                "issuance_head_sha256": iss_head,
                "score_head_sha256": scr_head,
                "issuances": iss_rows,
                "scores": scr_rows,
                **anchor_info,
            }

        wal_present = wal_path.is_file()
        wal_meta: Dict[str, Any] = {}
        if wal_present:
            with contextlib.suppress(Exception):
                parsed_w = json.loads(wal_path.read_text(encoding="utf-8"))
                if isinstance(parsed_w, dict):
                    wal_meta = parsed_w

        iss_rows = self._read_jsonl(iss_file, wal_path=wal_path if wal_present else None)
        scr_rows = self._read_jsonl(scr_file, wal_path=wal_path if wal_present else None)
        if wal_present:
            iss_rows, scr_rows = self._recover_interrupted_sqlite_tail_if_needed(
                scope=scope,
                iss_file=iss_file,
                scr_file=scr_file,
                wal_path=wal_path,
                wal_meta=wal_meta,
                iss_rows=iss_rows,
                scr_rows=scr_rows,
            )

        iss_by_id = {}
        prev_iss = self.GENESIS_HASH
        for idx, row in enumerate(iss_rows):
            stored_prev = str(row.get("prev_record_sha256") or "")
            stored_sha = str(row.get("record_sha256") or "")
            if stored_prev != prev_iss:
                raise IntegrityTamperError(f"Issuance chain link mismatch at index {idx}")
            body = {k: v for k, v in row.items() if k != "record_sha256"}
            expected_sha = _sha256_payload(body)
            if stored_sha != expected_sha:
                raise IntegrityTamperError(f"Issuance content hash tampered at index {idx} ({row.get('forecast_id')})")
            prev_iss = stored_sha
            iss_by_id[str(row.get("forecast_id"))] = row

        prev_scr = self.GENESIS_HASH
        for idx, row in enumerate(scr_rows):
            stored_prev = str(row.get("prev_score_sha256") or "")
            stored_sha = str(row.get("score_sha256") or "")
            if stored_prev != prev_scr:
                raise IntegrityTamperError(f"Score chain link mismatch at index {idx}")
            fid = str(row.get("forecast_id") or "")
            iss = iss_by_id.get(fid)
            if iss is None or str(row.get("issuance_record_sha256") or "") != str(iss.get("record_sha256") or ""):
                raise IntegrityTamperError(f"Score references missing or mismatched issuance {fid}")
            body = {k: v for k, v in row.items() if k != "score_sha256"}
            expected_sha = _sha256_payload(body)
            if stored_sha != expected_sha:
                raise IntegrityTamperError(f"Score content hash tampered at index {idx} ({row.get('score_id')})")
            prev_scr = stored_sha

        sqlite_verified = self._verify_sqlite_parity(scope=scope, iss_rows=iss_rows, scr_rows=scr_rows)
        iss_head = prev_iss if iss_rows else None
        scr_head = prev_scr if scr_rows else None
        anchor_info = self._verify_external_anchor(
            scope=scope,
            issuance_count=len(iss_rows),
            issuance_head_sha256=iss_head,
            score_count=len(scr_rows),
            score_head_sha256=scr_head,
        )
        return {
            "chain_valid": True,
            "sqlite_verified": sqlite_verified,
            "is_legacy": False,
            "issuance_count": len(iss_rows),
            "score_count": len(scr_rows),
            "issuance_head_sha256": iss_head,
            "score_head_sha256": scr_head,
            "issuances": iss_rows,
            "scores": scr_rows,
            **anchor_info,
        }

    def verify_chain_integrity(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Verify SQLite parity, hash chains, and external anchor over stored issuances and scores."""
        scope = self._resolve_scope(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            allow_legacy_readonly=True,
        )
        if scope.is_legacy or not scope.scope_dir.exists():
            info = self._verify_chain_unlocked(scope)
        else:
            with _LedgerProcessLock(self._lock_path(scope)):
                info = self._verify_chain_unlocked(scope)
        return {k: v for k, v in info.items() if k not in ("issuances", "scores")}

    @staticmethod
    def _validate_persistence_baseline_causality(
        predicted_channels: Mapping[str, Any],
        *,
        issued_dt: datetime,
        k_dt: Optional[datetime] = None,
    ) -> None:
        cutoff_dt = min(issued_dt, k_dt) if k_dt is not None else issued_dt
        for ch_name, ch_entry in (predicted_channels or {}).items():
            if not isinstance(ch_entry, Mapping):
                continue
            raw_pers_ts = ch_entry.get("y_pers_observed_at")
            if raw_pers_ts is None or str(raw_pers_ts).strip() == "":
                continue
            try:
                pers_dt = _norm_utc_iso(raw_pers_ts, field_name=f"predicted_channels.{ch_name}.y_pers_observed_at")
            except ProspectiveLedgerError as exc:
                raise CausalIssuanceViolation(
                    f"Invalid y_pers_observed_at for channel {ch_name!r}: {raw_pers_ts!r}"
                ) from exc
            if pers_dt > issued_dt or pers_dt > cutoff_dt:
                raise CausalIssuanceViolation(
                    f"Frozen persistence baseline y_pers_observed_at {pers_dt.isoformat()} for channel {ch_name!r} "
                    f"exceeds causal issuance cutoff {cutoff_dt.isoformat()}"
                )

    def _commit_sqlite_issuance(
        self,
        *,
        scope: _ResolvedScope,
        issuance: ProspectiveForecastIssuance,
    ) -> None:
        assert scope.farm_id and scope.geometry_hash
        row_dict = issuance.to_dict()
        canon = _canonical_json(row_dict)
        now_iso = datetime.now(timezone.utc).isoformat()
        with contextlib.closing(_open_sqlite(self._sqlite_path(scope))) as conn:
            _ensure_sqlite_schema(conn)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing_scope = conn.execute(
                    "SELECT tenant_id, farm_id, plot_id, geometry_hash FROM ledger_scope WHERE id = 1"
                ).fetchone()
                if existing_scope is None:
                    conn.execute(
                        "INSERT INTO ledger_scope (id, tenant_id, farm_id, plot_id, geometry_hash, created_at) VALUES (1, ?, ?, ?, ?, ?)",
                        (scope.tenant_id, scope.farm_id, scope.plot_id, scope.geometry_hash, now_iso),
                    )
                elif (
                    str(existing_scope["tenant_id"]) != scope.tenant_id
                    or str(existing_scope["farm_id"]) != scope.farm_id
                    or str(existing_scope["plot_id"]) != scope.plot_id
                    or str(existing_scope["geometry_hash"]) != scope.geometry_hash
                ):
                    raise IntegrityTamperError("Existing ledger_scope metadata conflicts with issuance scope")

                dup = conn.execute(
                    "SELECT 1 FROM issuances WHERE forecast_id = ? LIMIT 1",
                    (issuance.forecast_id,),
                ).fetchone()
                if dup is not None:
                    raise ImmutableIssuanceError(f"duplicate_forecast_id_immutable:{issuance.forecast_id}")

                try:
                    conn.execute(
                        """
                        INSERT INTO issuances (
                            forecast_id, plot_id, tenant_id, farm_id, geometry_hash,
                            issued_at, target_valid_time, target_window_start, target_window_end,
                            horizon_days, prev_record_sha256, record_sha256, payload_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            issuance.forecast_id,
                            issuance.plot_id,
                            issuance.tenant_id,
                            scope.farm_id,
                            scope.geometry_hash,
                            issuance.issued_at,
                            issuance.target_valid_time,
                            issuance.target_window_start,
                            issuance.target_window_end,
                            int(issuance.horizon_days),
                            issuance.prev_record_sha256,
                            issuance.record_sha256,
                            canon,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    if "forecast_id" in str(exc):
                        raise ImmutableIssuanceError(f"duplicate_forecast_id_immutable:{issuance.forecast_id}") from exc
                    raise IntegrityTamperError(f"issuance_chain_fork_or_integrity_violation:{issuance.forecast_id}:{exc}") from exc
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def _commit_sqlite_score(
        self,
        *,
        scope: _ResolvedScope,
        receipt: ProspectiveScoreReceipt,
    ) -> None:
        canon = _canonical_json(receipt.to_dict())
        with contextlib.closing(_open_sqlite(self._sqlite_path(scope))) as conn:
            _ensure_sqlite_schema(conn)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                dup = conn.execute(
                    "SELECT 1 FROM scores WHERE forecast_id = ? AND channel = ? LIMIT 1",
                    (receipt.forecast_id, receipt.channel),
                ).fetchone()
                if dup is not None:
                    raise ImmutableScoreError(
                        f"forecast_already_scored_immutable:{receipt.forecast_id}:{receipt.channel}"
                    )
                try:
                    conn.execute(
                        """
                        INSERT INTO scores (
                            score_id, forecast_id, channel, issuance_record_sha256,
                            prev_score_sha256, score_sha256, payload_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            receipt.score_id,
                            receipt.forecast_id,
                            receipt.channel,
                            receipt.issuance_record_sha256,
                            receipt.prev_score_sha256,
                            receipt.score_sha256,
                            canon,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    if "forecast_id" in str(exc) or "score_id" in str(exc):
                        raise ImmutableScoreError(
                            f"forecast_already_scored_immutable:{receipt.forecast_id}:{receipt.channel}"
                        ) from exc
                    raise IntegrityTamperError(
                        f"score_chain_fork_or_integrity_violation:{receipt.forecast_id}:{receipt.channel}:{exc}"
                    ) from exc
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def _sync_committed_jsonl_and_anchor(
        self,
        *,
        scope: _ResolvedScope,
        target_path: Path,
        canon_row_json: str,
        issuance_count: int,
        issuance_head_sha256: Optional[str],
        score_count: int,
        score_head_sha256: Optional[str],
    ) -> None:
        wal_path = self._wal_path(scope)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with target_path.open("a", encoding="utf-8") as fh:
            fh.write(canon_row_json + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self._write_external_anchor(
            scope=scope,
            issuance_count=issuance_count,
            issuance_head_sha256=issuance_head_sha256,
            score_count=score_count,
            score_head_sha256=score_head_sha256,
        )
        if wal_path.is_file():
            wal_path.unlink(missing_ok=True)

    def _append_jsonl_durable(
        self,
        *,
        scope: _ResolvedScope,
        target_path: Path,
        row: Mapping[str, Any],
        issuance_count: int,
        issuance_head_sha256: Optional[str],
        score_count: int,
        score_head_sha256: Optional[str],
    ) -> None:
        wal_path = self._wal_path(scope)
        _atomic_write_text(
            wal_path,
            _canonical_json({
                "target": target_path.name,
                "record_hash": row.get("record_sha256") or row.get("score_sha256"),
                "started_at": datetime.now(timezone.utc).isoformat(),
            }),
        )
        self._sync_committed_jsonl_and_anchor(
            scope=scope,
            target_path=target_path,
            canon_row_json=_canonical_json(row),
            issuance_count=issuance_count,
            issuance_head_sha256=issuance_head_sha256,
            score_count=score_count,
            score_head_sha256=score_head_sha256,
        )

    def record_forecast_issuance(
        self,
        *,
        forecast_id: str,
        plot_id: str,
        tenant_id: str,
        farm_id: Optional[str],
        geometry_hash: str,
        issued_at: str,
        knowledge_cutoff_time: str,
        target_valid_time: str,
        target_window_start: Optional[str] = None,
        target_window_end: Optional[str] = None,
        window_half_width_hours: Optional[float] = None,
        issuance_cycle_id: Optional[str] = None,
        horizon_days: int,
        model_version: str,
        calibration_version: str,
        state_schema_version: str,
        input_manifest_hash: str,
        observation_lineage_hash: str,
        crop_chronology_hash: str,
        weather_lineage_hash: str,
        specialist_config_hash: str,
        complete_model_state: Mapping[str, Any],
        crop_posterior: Mapping[str, Any],
        weather_forecast: Mapping[str, Any],
        channel_calibration: Mapping[str, Any],
        specialist_outputs: Mapping[str, Any],
        bma_weights: Mapping[str, Any],
        predicted_channels: Mapping[str, Any],
        allow_historical_backtest: bool = False,
        max_clock_skew_seconds: float = 300.0,
        server_now_override: Optional[datetime] = None,
        enforce_server_clock: Optional[bool] = None,
        fencing_guard: Optional[Callable[[], Any]] = None,
    ) -> ProspectiveForecastIssuance:
        """Atomically persist an immutable V4 prospective forecast inside SQLite + JSONL + external anchor."""
        fid = str(forecast_id or "").strip()
        if not fid:
            raise ProspectiveLedgerError("forecast_id is required")
        if not str(input_manifest_hash or "").strip():
            raise ProspectiveLedgerError("input_manifest_hash is required")

        scope = self._resolve_scope(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            require_complete_scope=True,
            allow_legacy_readonly=False,
        )

        issued_dt = _norm_utc_iso(issued_at, field_name="issued_at")
        k_dt = _norm_utc_iso(knowledge_cutoff_time, field_name="knowledge_cutoff_time")
        target_dt = _norm_utc_iso(target_valid_time, field_name="target_valid_time")

        # P1-01: Server-authoritative issuance clock & historical simulation quarantine
        server_now = (
            server_now_override.astimezone(timezone.utc)
            if server_now_override is not None
            else datetime.now(timezone.utc)
        )
        server_recorded_at = server_now.isoformat()
        eff_enforce_clock = (
            self.enforce_server_issuance_clock
            if enforce_server_clock is None
            else bool(enforce_server_clock)
        )
        clock_skew_s = abs((server_now - issued_dt).total_seconds())
        if allow_historical_backtest:
            issuance_authority_mode = "HISTORICAL_SIMULATION_NON_PROSPECTIVE"
            prospective_qualification_eligible = False
        elif clock_skew_s <= float(max_clock_skew_seconds):
            issuance_authority_mode = "LIVE_PROSPECTIVE_SERVER_CLOCK"
            prospective_qualification_eligible = True
        else:
            if eff_enforce_clock:
                raise CausalIssuanceViolation(
                    f"prospective_issuance_backdating_forbidden:issued_at={issued_dt.isoformat()},"
                    f"server_now={server_now.isoformat()},skew_seconds={round(clock_skew_s, 2)}"
                )
            issuance_authority_mode = "HISTORICAL_SIMULATION_NON_PROSPECTIVE"
            prospective_qualification_eligible = False

        if k_dt > issued_dt:
            raise CausalIssuanceViolation("knowledge_cutoff_time cannot exceed issued_at")
        if int(horizon_days) < 1:
            raise CausalIssuanceViolation("horizon_days must be >= 1 for a prospective forecast")
        if target_dt <= issued_dt:
            raise CausalIssuanceViolation("Prospective target_valid_time must lie strictly after issued_at")

        if target_window_start or target_window_end:
            win_start_dt = _norm_utc_iso(target_window_start or target_valid_time, field_name="target_window_start")
            win_end_dt = _norm_utc_iso(target_window_end or target_valid_time, field_name="target_window_end")
            win_policy = "caller_explicit_window"
            half_w_hours = round((win_end_dt - win_start_dt).total_seconds() / 7200.0, 4)
        else:
            win_start_dt, win_end_dt, win_meta = predeclare_verification_window(
                issued_dt, target_dt, int(horizon_days), window_half_width_hours=window_half_width_hours,
            )
            win_policy = str(win_meta["target_window_policy"])
            half_w_hours = float(win_meta["window_half_width_hours"])

        if win_start_dt <= issued_dt:
            raise CausalIssuanceViolation("Prospective target window must lie strictly after issued_at")
        if win_end_dt < win_start_dt:
            raise CausalIssuanceViolation("target_window_end cannot precede target_window_start")
        # A05: target_valid_time MUST reside inside [target_window_start, target_window_end]
        if target_dt < win_start_dt or target_dt > win_end_dt:
            raise CausalIssuanceViolation(
                f"target_valid_time {target_dt.isoformat()} falls outside verification window [{win_start_dt.isoformat()}, {win_end_dt.isoformat()}]"
            )

        self._validate_persistence_baseline_causality(predicted_channels, issued_dt=issued_dt, k_dt=k_dt)

        # Pre-check production anchor secret availability BEFORE committing SQLite row
        if self.require_production_anchor:
            sig_key, _ = _resolve_anchor_signing_key(require_production_anchor=True)
            if sig_key is None:
                raise IntegrityTamperError("production_ledger_anchor_secret_missing")

        cycle_id = str(issuance_cycle_id or f"{plot_id}_{issued_dt.date().isoformat()}")
        assert scope.farm_id and scope.geometry_hash

        with _LedgerProcessLock(self._lock_path(scope)):
            self._verify_chain_unlocked(scope)
            wal_path = self._wal_path(scope)
            target_path = self._issuance_path(scope)
            now_iso = datetime.now(timezone.utc).isoformat()
            wal_written = False

            with contextlib.closing(_open_sqlite(self._sqlite_path(scope))) as conn:
                _ensure_sqlite_schema(conn)
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    existing_scope = conn.execute(
                        "SELECT tenant_id, farm_id, plot_id, geometry_hash FROM ledger_scope WHERE id = 1"
                    ).fetchone()
                    if existing_scope is None:
                        conn.execute(
                            "INSERT INTO ledger_scope (id, tenant_id, farm_id, plot_id, geometry_hash, created_at) VALUES (1, ?, ?, ?, ?, ?)",
                            (scope.tenant_id, scope.farm_id, scope.plot_id, scope.geometry_hash, now_iso),
                        )
                    elif (
                        str(existing_scope["tenant_id"]) != scope.tenant_id
                        or str(existing_scope["farm_id"]) != scope.farm_id
                        or str(existing_scope["plot_id"]) != scope.plot_id
                        or str(existing_scope["geometry_hash"]) != scope.geometry_hash
                    ):
                        raise IntegrityTamperError("Existing ledger_scope metadata conflicts with issuance scope")

                    dup = conn.execute(
                        "SELECT 1 FROM issuances WHERE forecast_id = ? LIMIT 1",
                        (fid,),
                    ).fetchone()
                    if dup is not None:
                        raise ImmutableIssuanceError(f"duplicate_forecast_id_immutable:{fid}")

                    head_row = conn.execute(
                        "SELECT seq, record_sha256 FROM issuances ORDER BY seq DESC LIMIT 1"
                    ).fetchone()
                    iss_count_before = int(conn.execute("SELECT COUNT(*) FROM issuances").fetchone()[0])
                    scr_head_row = conn.execute(
                        "SELECT seq, score_sha256 FROM scores ORDER BY seq DESC LIMIT 1"
                    ).fetchone()
                    scr_count_now = int(conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0])

                    prev_sha = str(head_row["record_sha256"]) if head_row is not None else self.GENESIS_HASH
                    scr_head_sha = str(scr_head_row["score_sha256"]) if scr_head_row is not None else None

                    body = {
                        "ledger_schema_version": "asmae_prospective_issuance_v4",
                        "forecast_id": fid,
                        "plot_id": scope.plot_id,
                        "tenant_id": scope.tenant_id,
                        "farm_id": scope.farm_id,
                        "geometry_hash": str(scope.geometry_hash or ""),
                        "issued_at": issued_dt.isoformat(),
                        "server_recorded_at": server_recorded_at,
                        "issuance_authority_mode": issuance_authority_mode,
                        "prospective_qualification_eligible": prospective_qualification_eligible,
                        "knowledge_cutoff_time": k_dt.isoformat(),
                        "target_valid_time": target_dt.isoformat(),
                        "target_window_start": win_start_dt.isoformat(),
                        "target_window_end": win_end_dt.isoformat(),
                        "target_window_policy": win_policy,
                        "window_half_width_hours": half_w_hours,
                        "issuance_cycle_id": cycle_id,
                        "horizon_days": int(horizon_days),
                        "model_version": str(model_version),
                        "calibration_version": str(calibration_version),
                        "state_schema_version": str(state_schema_version),
                        "input_manifest_hash": str(input_manifest_hash),
                        "observation_lineage_hash": str(observation_lineage_hash),
                        "crop_chronology_hash": str(crop_chronology_hash),
                        "weather_lineage_hash": str(weather_lineage_hash),
                        "specialist_config_hash": str(specialist_config_hash),
                        "complete_model_state": dict(complete_model_state),
                        "crop_posterior": dict(crop_posterior),
                        "weather_forecast": dict(weather_forecast),
                        "channel_calibration": dict(channel_calibration),
                        "specialist_outputs": dict(specialist_outputs),
                        "bma_weights": {
                            str(k): float(v) for k, v in bma_weights.items() if _finite_float_or_none(v) is not None
                        },
                        "predicted_channels": dict(predicted_channels),
                        "prev_record_sha256": prev_sha,
                    }
                    rec_sha = _sha256_payload(body)
                    issuance = ProspectiveForecastIssuance(**body, record_sha256=rec_sha)
                    canon = _canonical_json(issuance.to_dict())

                    # V42-P1-03: Commit-boundary fencing guard inside BEGIN IMMEDIATE prior to INSERT
                    if fencing_guard is not None:
                        fencing_guard()

                    try:
                        conn.execute(
                            """
                            INSERT INTO issuances (
                                forecast_id, plot_id, tenant_id, farm_id, geometry_hash,
                                issued_at, target_valid_time, target_window_start, target_window_end,
                                horizon_days, prev_record_sha256, record_sha256, payload_json
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                issuance.forecast_id,
                                issuance.plot_id,
                                issuance.tenant_id,
                                scope.farm_id,
                                scope.geometry_hash,
                                issuance.issued_at,
                                issuance.target_valid_time,
                                issuance.target_window_start,
                                issuance.target_window_end,
                                int(issuance.horizon_days),
                                issuance.prev_record_sha256,
                                issuance.record_sha256,
                                canon,
                            ),
                        )
                    except sqlite3.IntegrityError as exc:
                        if "forecast_id" in str(exc):
                            raise ImmutableIssuanceError(f"duplicate_forecast_id_immutable:{fid}") from exc
                        raise IntegrityTamperError(f"issuance_chain_fork_or_integrity_violation:{fid}:{exc}") from exc

                    _atomic_write_text(
                        wal_path,
                        _canonical_json({
                            "target": target_path.name,
                            "record_hash": rec_sha,
                            "started_at": now_iso,
                        }),
                    )
                    wal_written = True
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    if wal_written:
                        wal_path.unlink(missing_ok=True)
                    raise

            self._sync_committed_jsonl_and_anchor(
                scope=scope,
                target_path=target_path,
                canon_row_json=canon,
                issuance_count=iss_count_before + 1,
                issuance_head_sha256=rec_sha,
                score_count=scr_count_now,
                score_head_sha256=scr_head_sha,
            )
            return issuance

    @staticmethod
    def _resolve_prediction_distribution(
        pred_entry: Mapping[str, Any],
        *,
        forecast_id: str,
        channel: str,
        prediction_source: str,
    ) -> Tuple[float, float, str]:
        """A04: Bind pred_sigma strictly to the prediction source distribution without silent reuse."""
        if prediction_source == "bma":
            y_pred = _finite_float_or_none(pred_entry.get("bma_mean"))
            sigma = _finite_float_or_none(pred_entry.get("bma_sigma"))
            if y_pred is None:
                raise ProspectiveLedgerError(f"Issuance {forecast_id} channel {channel!r} has no frozen bma_mean")
            if sigma is None:
                raise ProspectiveLedgerError(
                    f"Issuance {forecast_id} channel {channel!r} has no frozen bma_sigma for prediction_source='bma'"
                )
            return y_pred, sigma, "bma_sigma"
        if prediction_source == "raw":
            y_pred = _finite_float_or_none(pred_entry.get("raw_mean"))
            sigma = _finite_float_or_none(pred_entry.get("raw_sigma"))
            if y_pred is None:
                raise ProspectiveLedgerError(f"Issuance {forecast_id} channel {channel!r} has no frozen raw_mean")
            if sigma is None:
                raise ProspectiveLedgerError(
                    f"Issuance {forecast_id} channel {channel!r} has no frozen raw_sigma for prediction_source='raw'"
                )
            return y_pred, sigma, "raw_sigma"

        y_pred = _finite_float_or_none(pred_entry.get("mean"))
        sigma = _finite_float_or_none(pred_entry.get("sigma"))
        if y_pred is None or sigma is None:
            raise ProspectiveLedgerError(
                f"Issuance {forecast_id} channel {channel!r} missing finite calibrated mean or sigma"
            )
        return y_pred, sigma, "sigma"

    def _append_score_receipt_unlocked(
        self,
        *,
        scope: _ResolvedScope,
        chain_state: Optional[Mapping[str, Any]] = None,
        iss: Optional[Mapping[str, Any]] = None,
        forecast_id: str,
        channel: str,
        observed_at: str,
        obs_committed_at: str,
        observation_content_hash: str,
        y_obs: float,
        prediction_source: str,
        scored_at: Optional[str],
        worldline_verified: bool,
        verification_mode: str,
        matched_observation_event_id: Optional[str] = None,
        matched_observation_event_hash: Optional[str] = None,
        matched_scene_id: Optional[str] = None,
        observation_source: Optional[str] = None,
        observation_resolution_m: Optional[float] = None,
        observation_spatial_support: Optional[str] = None,
        spatial_verification: Optional[Dict[str, Any]] = None,
        raster_content_hash_reverified: bool = False,
    ) -> ProspectiveScoreReceipt:
        ch_key = str(channel or "").strip()
        if self.require_production_anchor:
            sig_key, _ = _resolve_anchor_signing_key(require_production_anchor=True)
            if sig_key is None:
                raise IntegrityTamperError("production_ledger_anchor_secret_missing")

        db_path = self._sqlite_path(scope)
        if not db_path.is_file():
            raise ProspectiveLedgerError(f"Unknown prospective forecast_id: {forecast_id}")

        wal_path = self._wal_path(scope)
        target_path = self._scores_path(scope)
        wal_written = False

        with contextlib.closing(_open_sqlite(db_path)) as conn:
            _ensure_sqlite_schema(conn)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                scope_row = conn.execute(
                    "SELECT tenant_id, farm_id, plot_id, geometry_hash FROM ledger_scope WHERE id = 1"
                ).fetchone()
                if scope_row is not None:
                    if (
                        str(scope_row["tenant_id"]) != scope.tenant_id
                        or str(scope_row["plot_id"]) != scope.plot_id
                        or (scope.farm_id and str(scope_row["farm_id"]) != scope.farm_id)
                        or (scope.geometry_hash and str(scope_row["geometry_hash"]) != scope.geometry_hash)
                    ):
                        raise IntegrityTamperError("SQLite ledger_scope identity mismatch against partition path")

                iss_row = conn.execute(
                    "SELECT record_sha256, payload_json FROM issuances WHERE forecast_id = ? LIMIT 1",
                    (str(forecast_id),),
                ).fetchone()
                if iss_row is None:
                    raise ProspectiveLedgerError(f"Unknown prospective forecast_id: {forecast_id}")
                iss_auth = json.loads(str(iss_row["payload_json"]))
                auth_iss_sha = str(iss_row["record_sha256"])

                dup_scr = conn.execute(
                    "SELECT 1 FROM scores WHERE forecast_id = ? AND channel = ? LIMIT 1",
                    (str(forecast_id), ch_key),
                ).fetchone()
                if dup_scr is not None:
                    raise ImmutableScoreError(f"forecast_already_scored_immutable:{forecast_id}:{ch_key}")

                issued_dt = _norm_utc_iso(iss_auth["issued_at"], field_name="issued_at")
                k_iss_raw = iss_auth.get("knowledge_cutoff_time")
                k_iss_dt = _norm_utc_iso(k_iss_raw, field_name="knowledge_cutoff_time") if k_iss_raw else issued_dt
                target_dt = _norm_utc_iso(iss_auth["target_valid_time"], field_name="target_valid_time")
                win_start_dt = _norm_utc_iso(iss_auth["target_window_start"], field_name="target_window_start")
                win_end_dt = _norm_utc_iso(iss_auth["target_window_end"], field_name="target_window_end")
                obs_dt = _norm_utc_iso(observed_at, field_name="observed_at")
                committed_dt = _norm_utc_iso(obs_committed_at, field_name="obs_committed_at")

                if committed_dt <= issued_dt:
                    raise RetroactiveOutcomeViolation(
                        f"Observation committed at {committed_dt.isoformat()} is not strictly after issuance {issued_dt.isoformat()}"
                    )
                if obs_dt <= issued_dt:
                    raise CausalIssuanceViolation(
                        f"Observation acquisition {obs_dt.isoformat()} is not strictly after issuance {issued_dt.isoformat()}"
                    )
                if obs_dt < win_start_dt or obs_dt > win_end_dt:
                    raise CausalIssuanceViolation(
                        f"Observation {obs_dt.isoformat()} falls outside target window [{win_start_dt.isoformat()}, {win_end_dt.isoformat()}]"
                    )

                pred_entry = (iss_auth.get("predicted_channels") or {}).get(ch_key)
                if not isinstance(pred_entry, Mapping):
                    raise ProspectiveLedgerError(f"Issuance {forecast_id} has no forecast for channel {ch_key!r}")

                self._validate_persistence_baseline_causality(
                    {ch_key: pred_entry}, issued_dt=issued_dt, k_dt=k_iss_dt
                )

                y_pred, sigma, sigma_source = self._resolve_prediction_distribution(
                    pred_entry, forecast_id=str(forecast_id), channel=ch_key, prediction_source=str(prediction_source),
                )
                y_obs_f = float(y_obs)
                if not math.isfinite(y_obs_f):
                    raise ProspectiveLedgerError("y_obs must be finite")

                ch_spec = _CHANNEL_PHYSICAL_UNITS.get(ch_key)
                if ch_spec is not None:
                    _, lo_b, hi_b = ch_spec
                    if y_obs_f < lo_b - 1e-6 or y_obs_f > hi_b + 1e-6:
                        raise ObservationQualificationError(
                            f"Observed value {y_obs_f} for channel {ch_key!r} violates physical range [{lo_b}, {hi_b}]"
                        )

                y_pers = _finite_float_or_none(pred_entry.get("y_pers"))
                y_clim = _finite_float_or_none(pred_entry.get("y_clim"))
                err = y_pred - y_obs_f
                sq_err = err * err
                pers_sq_err = ((y_pers - y_obs_f) ** 2) if y_pers is not None else None
                clim_sq_err = ((y_clim - y_obs_f) ** 2) if y_clim is not None else None
                sig_eff = max(1e-4, sigma)
                abs_z = abs(err) / sig_eff
                crps = _gaussian_crps(y_obs_f, y_pred, sig_eff)
                actual_lead_days = round((obs_dt - issued_dt).total_seconds() / 86400.0, 4)
                window_offset_days = round((obs_dt - target_dt).total_seconds() / 86400.0, 4)

                scr_head_row = conn.execute(
                    "SELECT seq, score_sha256 FROM scores ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                scr_count_before = int(conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0])
                iss_head_row = conn.execute(
                    "SELECT seq, record_sha256 FROM issuances ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                iss_count_now = int(conn.execute("SELECT COUNT(*) FROM issuances").fetchone()[0])

                prev_scr = str(scr_head_row["score_sha256"]) if scr_head_row is not None else self.GENESIS_HASH
                iss_head_sha = str(iss_head_row["record_sha256"]) if iss_head_row is not None else None

                scored_iso = (
                    _norm_utc_iso(scored_at, field_name="scored_at") if scored_at else datetime.now(timezone.utc)
                ).isoformat()
                score_id = hashlib.sha256(f"{forecast_id}:{ch_key}:{auth_iss_sha}".encode("utf-8")).hexdigest()[:24]
                body = {
                    "score_schema_version": "asmae_prospective_score_v4",
                    "score_id": f"pscore_{score_id}",
                    "forecast_id": str(forecast_id),
                    "issuance_record_sha256": auth_iss_sha,
                    "plot_id": scope.plot_id,
                    "tenant_id": scope.tenant_id,
                    "channel": ch_key,
                    "observed_at": obs_dt.isoformat(),
                    "obs_committed_at": committed_dt.isoformat(),
                    "observation_content_hash": str(observation_content_hash or ""),
                    "raster_content_hash_reverified": bool(raster_content_hash_reverified),
                    "y_obs": round(y_obs_f, 6),
                    "y_pred": round(y_pred, 6),
                    "pred_sigma": round(sig_eff, 6),
                    "distribution_sigma_source": sigma_source,
                    "y_pers": round(y_pers, 6) if y_pers is not None else None,
                    "y_clim": round(y_clim, 6) if y_clim is not None else None,
                    "baseline_frozen_at_issuance": bool(y_pers is not None),
                    "error": round(err, 6),
                    "abs_error": round(abs(err), 6),
                    "squared_error": round(sq_err, 8),
                    "persistence_squared_error": round(pers_sq_err, 8) if pers_sq_err is not None else None,
                    "clim_squared_error": round(clim_sq_err, 8) if clim_sq_err is not None else None,
                    "abs_z": round(abs_z, 6),
                    "within_1sigma": bool(abs_z <= 1.0),
                    "within_2sigma": bool(abs_z <= 2.0),
                    "crps": round(crps, 6),
                    "scored_at": scored_iso,
                    "worldline_verified": bool(worldline_verified),
                    "verification_mode": str(verification_mode),
                    "prediction_source": str(prediction_source),
                    "matched_observation_event_id": matched_observation_event_id,
                    "matched_observation_event_hash": matched_observation_event_hash,
                    "matched_scene_id": matched_scene_id,
                    "observation_source": observation_source,
                    "observation_resolution_m": float(observation_resolution_m) if observation_resolution_m is not None else None,
                    "observation_spatial_support": observation_spatial_support,
                    "actual_lead_days": actual_lead_days,
                    "window_offset_days": window_offset_days,
                    "issuance_cycle_id": iss_auth.get("issuance_cycle_id") or f"{scope.plot_id}_{issued_dt.date().isoformat()}",
                    "spatial_verification": spatial_verification,
                    "prev_score_sha256": prev_scr,
                }
                scr_sha = _sha256_payload(body)
                receipt = ProspectiveScoreReceipt(**body, score_sha256=scr_sha)
                canon = _canonical_json(receipt.to_dict())

                try:
                    conn.execute(
                        """
                        INSERT INTO scores (
                            score_id, forecast_id, channel, issuance_record_sha256,
                            prev_score_sha256, score_sha256, payload_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            receipt.score_id,
                            receipt.forecast_id,
                            receipt.channel,
                            receipt.issuance_record_sha256,
                            receipt.prev_score_sha256,
                            receipt.score_sha256,
                            canon,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    if "forecast_id" in str(exc) or "score_id" in str(exc):
                        raise ImmutableScoreError(
                            f"forecast_already_scored_immutable:{forecast_id}:{ch_key}"
                        ) from exc
                    raise IntegrityTamperError(
                        f"score_chain_fork_or_integrity_violation:{forecast_id}:{ch_key}:{exc}"
                    ) from exc

                _atomic_write_text(
                    wal_path,
                    _canonical_json({
                        "target": target_path.name,
                        "record_hash": scr_sha,
                        "started_at": datetime.now(timezone.utc).isoformat(),
                    }),
                )
                wal_written = True
                conn.commit()
            except BaseException:
                conn.rollback()
                if wal_written:
                    wal_path.unlink(missing_ok=True)
                raise

        self._sync_committed_jsonl_and_anchor(
            scope=scope,
            target_path=target_path,
            canon_row_json=canon,
            issuance_count=iss_count_now,
            issuance_head_sha256=iss_head_sha,
            score_count=scr_count_before + 1,
            score_head_sha256=scr_sha,
        )
        return receipt

    def attach_realized_observation(
        self,
        *,
        forecast_id: str,
        plot_id: str,
        tenant_id: str,
        channel: str,
        observed_at: str,
        obs_committed_at: str,
        observation_content_hash: str,
        y_obs: float,
        prediction_source: str = "calibrated",
        scored_at: Optional[str] = None,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
    ) -> ProspectiveScoreReceipt:
        """Low-level manual attachment (blocked when require_worldline_proof=True)."""
        if self.require_worldline_proof:
            raise ObservationQualificationError(
                "require_worldline_proof_enabled:caller_supplied_values_rejected_use_score_against_worldline"
            )
        scope = self._resolve_scope(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            allow_legacy_readonly=False,
        )
        with _LedgerProcessLock(self._lock_path(scope)):
            chain_state = self._verify_chain_unlocked(scope)
            issuances = {str(r["forecast_id"]): r for r in chain_state["issuances"]}
            iss = issuances.get(str(forecast_id))
            if iss is None:
                raise ProspectiveLedgerError(f"Unknown prospective forecast_id: {forecast_id}")
            return self._append_score_receipt_unlocked(
                scope=scope,
                chain_state=chain_state,
                iss=iss,
                forecast_id=forecast_id,
                channel=channel,
                observed_at=observed_at,
                obs_committed_at=obs_committed_at,
                observation_content_hash=observation_content_hash,
                y_obs=y_obs,
                prediction_source=prediction_source,
                scored_at=scored_at,
                worldline_verified=False,
                verification_mode="caller_supplied_unverified",
            )

    @staticmethod
    def _validate_and_extract_worldline_observation(
        event: Mapping[str, Any],
        *,
        expected_plot_id: str,
        expected_tenant_id: str,
        expected_geometry_hash: str,
        channel: str,
        scene_store: Any = None,
        polygon_geojson: Optional[Dict[str, Any]] = None,
        require_raster_hash_reverification: bool = False,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Independently verify a canonical OBSERVATION_QUALIFIED event for prospective scoring."""
        import numpy as np

        if str(event.get("event_type") or "") != "OBSERVATION_QUALIFIED":
            return None, "non_observation_event_type"
        if str(event.get("plot_id") or "") != str(expected_plot_id):
            return None, "plot_id_mismatch"
        if expected_tenant_id and str(event.get("tenant_id") or "") != str(expected_tenant_id):
            return None, "tenant_id_mismatch"

        oq = (event.get("payload") or {}).get("observation_qualified") or {}
        if not isinstance(oq, Mapping):
            return None, "missing_observation_qualified_payload"

        ev_geom = str(oq.get("geometry_hash") or "").strip()
        if str(expected_geometry_hash or "").strip() and ev_geom != str(expected_geometry_hash).strip():
            return None, f"geometry_hash_mismatch:{ev_geom}!={expected_geometry_hash}"

        source_raw = str(oq.get("source") or event.get("authority_ref") or "").strip().lower()
        role_raw = str(oq.get("observation_role") or "").strip().lower()
        if any(bad in source_raw for bad in _DISALLOWED_SYNTHETIC_SOURCES) or any(
            bad in role_raw for bad in _DISALLOWED_SYNTHETIC_SOURCES
        ):
            return None, f"synthetic_or_disallowed_source:{source_raw}"
        if not any(src in source_raw for src in _ADMITTED_PHYSICAL_SOURCES):
            return None, f"unrecognized_physical_source:{source_raw}"

        is_probe = any(k in source_raw for k in ("probe", "sensor"))
        if not is_probe:
            cloud = _finite_float_or_none(oq.get("cloud_score"))
            valid_frac = _finite_float_or_none(oq.get("valid_pixel_fraction"))
            qual = _finite_float_or_none(oq.get("quality_score"))
            if cloud is not None and cloud > 0.35:
                return None, f"cloud_score_exceeded:{cloud}"
            if valid_frac is not None and valid_frac < 0.50:
                return None, f"valid_pixel_fraction_too_low:{valid_frac}"
            if qual is not None and qual < 0.40:
                return None, f"quality_score_below_gate:{qual}"

        obs_iso = str(oq.get("acquisition_time") or event.get("observation_or_valid_time") or event.get("effective_at") or "").strip()
        committed_iso = str(event.get("committed_at") or "").strip()
        if not obs_iso or not committed_iso:
            return None, "missing_observation_or_commit_timestamp"

        ch_key = str(channel or "").strip()
        if ch_key not in _CHANNEL_PHYSICAL_UNITS:
            return None, f"unsupported_channel_unit:{ch_key}"

        obs_hash = str(
            oq.get("source_content_hash")
            or event.get("evidence_set_hash")
            or event.get("event_hash")
            or ""
        ).strip()
        if not obs_hash or obs_hash in {"hash_mock", "mock"}:
            return None, "missing_or_mock_observation_content_hash"

        from .historical_state_reconstructor import (
            _load_scene_raster_observations,
            _resolve_safe_dir,
            build_canonical_parcel_grid,
        )

        # P1-02: Atomically load & re-verify on-disk .npz raster SHA-256 against committed worldline hash BEFORE scoring!
        raster_content_hash_reverified = False
        resolved_safe_dir: Optional[Path] = None
        eff_extract_scene_store: Any = scene_store
        if scene_store is not None and hasattr(scene_store, "base_dir") and hasattr(scene_store, "raster_store"):
            is_sha256_raster_digest = (
                obs_hash.lower().startswith("sha256:")
                and _is_valid_sha256_hex(_strip_sha256_prefix(obs_hash))
            )
            store_base = Path(str(scene_store.base_dir))
            safe_dir_probe = _resolve_safe_dir(store_base, str(expected_plot_id), dict(oq))
            has_on_disk_npz = (
                safe_dir_probe is not None
                and safe_dir_probe.is_dir()
                and any(safe_dir_probe.glob("*.npz"))
            )
            if has_on_disk_npz:
                try:
                    actual_hash, resolved_safe_dir, loaded_bands = load_and_hash_scene_rasters_atomic(
                        scene_store, str(expected_plot_id), dict(oq), source_raw=source_raw,
                    )
                except ObservationQualificationError as exc:
                    return None, str(exc)
                if _strip_sha256_prefix(actual_hash) != _strip_sha256_prefix(obs_hash):
                    return None, f"raster_content_hash_mismatch_after_commit:expected={obs_hash},actual={actual_hash}"
                raster_content_hash_reverified = True
                eff_extract_scene_store = _AtomicPreloadedSceneStore(
                    base_dir=scene_store.base_dir,
                    loaded_bands=loaded_bands,
                    safe_dir=resolved_safe_dir,
                )
            elif require_raster_hash_reverification or is_sha256_raster_digest:
                return None, "missing_on_disk_raster_for_hash_reverification"

        can_grid = build_canonical_parcel_grid(polygon_geojson) if polygon_geojson else None
        extracted, grids = _load_scene_raster_observations(
            dict(oq),
            eff_extract_scene_store,
            str(expected_plot_id),
            polygon_geojson,
            canonical_grid=can_grid,
            return_grids=True,
        )
        y_val = _finite_float_or_none((extracted or {}).get(ch_key))
        if y_val is None:
            return None, f"channel_not_present_or_invalid:{ch_key}"

        _, lo_b, hi_b = _CHANNEL_PHYSICAL_UNITS[ch_key]
        if y_val < lo_b - 1e-6 or y_val > hi_b + 1e-6:
            return None, f"channel_out_of_physical_range:{ch_key}={y_val}"

        raw_res = _finite_float_or_none(oq.get("raw_resolution_m"))
        if "s2" in source_raw or "sentinel2" in source_raw:
            base_res = raw_res if raw_res is not None else 10.0
            obs_res = max(base_res, 20.0) if ch_key in {"ndmi", "ndre"} else base_res
        elif "s1" in source_raw or "sentinel1" in source_raw:
            base_res = raw_res if raw_res is not None else 20.0
            obs_res = max(base_res, 20.0)
        else:
            obs_res = raw_res if raw_res is not None else 20.0

        obs_grid_arr = grids.get(ch_key) if isinstance(grids, dict) else None
        obs_grid_identity: Optional[Dict[str, Any]] = None
        eff_geom_hash = str(expected_geometry_hash or ev_geom or "").strip()
        if can_grid is not None and can_grid.get("transform"):
            valid_mask = (
                np.isfinite(np.asarray(obs_grid_arr, dtype=np.float64))
                if obs_grid_arr is not None
                else can_grid.get("inside_mask")
            )
            obs_grid_identity = build_geographical_grid_identity(
                crs=can_grid.get("crs", "EPSG:4326"),
                transform=can_grid["transform"],
                width=int(can_grid["width"]),
                height=int(can_grid["height"]),
                resolution_m=float(obs_res),
                geometry_hash=eff_geom_hash,
                bounds=can_grid.get("bounds"),
                valid_mask=valid_mask,
            )
        elif resolved_safe_dir is not None and (resolved_safe_dir / "metadata.json").is_file():
            with contextlib.suppress(Exception):
                meta_disk = json.loads((resolved_safe_dir / "metadata.json").read_text(encoding="utf-8"))
                if (
                    isinstance(meta_disk, dict)
                    and meta_disk.get("transform")
                    and meta_disk.get("width")
                    and meta_disk.get("height")
                ):
                    obs_grid_identity = build_geographical_grid_identity(
                        crs=meta_disk.get("crs", oq.get("crs", "EPSG:4326")),
                        transform=meta_disk["transform"],
                        width=int(meta_disk["width"]),
                        height=int(meta_disk["height"]),
                        resolution_m=float(obs_res),
                        geometry_hash=eff_geom_hash,
                        valid_mask=(
                            np.isfinite(np.asarray(obs_grid_arr, dtype=np.float64))
                            if obs_grid_arr is not None
                            else None
                        ),
                    )

        return {
            "event_id": str(event.get("event_id") or ""),
            "event_hash": str(event.get("event_hash") or ""),
            "scene_id": str(oq.get("scene_id") or ""),
            "source": source_raw,
            "observed_at": obs_iso,
            "obs_committed_at": committed_iso,
            "observation_content_hash": obs_hash,
            "raster_content_hash_reverified": raster_content_hash_reverified,
            "y_obs": float(y_val),
            "valid_pixel_fraction": float(_finite_float_or_none(oq.get("valid_pixel_fraction")) or 1.0),
            "observation_resolution_m": float(obs_res),
            "observation_spatial_support": str(oq.get("effective_resolution") or oq.get("crs") or f"{obs_res}m"),
            "obs_grid": obs_grid_arr,
            "canonical_grid": can_grid,
            "grid_identity": obs_grid_identity,
        }, None

    @staticmethod
    def _compute_aligned_spatial_verification(
        iss: Mapping[str, Any],
        obs_info: Mapping[str, Any],
        channel: str,
        *,
        require_grid_identity: bool = False,
    ) -> Dict[str, Any]:
        """Compute spatial agreement strictly on matching geographical grid support without silent misalignment."""
        import numpy as np

        pred_entry = (iss.get("predicted_channels") or {}).get(channel) or {}
        pred_res = _finite_float_or_none(pred_entry.get("effective_resolution_m"))
        obs_res = _finite_float_or_none(obs_info.get("observation_resolution_m"))
        pred_grid = pred_entry.get("spatial_grid")
        obs_grid = obs_info.get("obs_grid")
        if pred_grid is None or obs_grid is None:
            return {"status": "withheld_no_matched_spatial_raster", "evaluated": False}

        pred_grid_id = pred_entry.get("grid_identity")
        obs_grid_id = obs_info.get("grid_identity")
        grid_identity_verified = False
        grid_identity_hash: Optional[str] = None
        if require_grid_identity or pred_grid_id is not None or obs_grid_id is not None:
            aligned_ok, mismatch_reason = verify_geographical_grid_alignment(pred_grid_id, obs_grid_id)
            if not aligned_ok:
                return {
                    "status": str(mismatch_reason or "withheld_grid_identity_mismatch"),
                    "evaluated": False,
                    "grid_identity_verified": False,
                    "pred_grid_identity_hash": (
                        pred_grid_id.get("grid_identity_hash") if isinstance(pred_grid_id, Mapping) else None
                    ),
                    "obs_grid_identity_hash": (
                        obs_grid_id.get("grid_identity_hash") if isinstance(obs_grid_id, Mapping) else None
                    ),
                }
            grid_identity_verified = True
            grid_identity_hash = (
                str(pred_grid_id.get("grid_identity_hash"))
                if isinstance(pred_grid_id, Mapping) and pred_grid_id.get("grid_identity_hash")
                else None
            )

        p_arr = np.asarray(pred_grid, dtype=np.float64)
        o_arr = np.asarray(obs_grid, dtype=np.float64)
        if p_arr.shape != o_arr.shape:
            return {
                "status": "withheld_resolution_or_grid_mismatch",
                "evaluated": False,
                "pred_shape": list(p_arr.shape),
                "obs_shape": list(o_arr.shape),
            }
        if pred_res is not None and obs_res is not None and abs(pred_res - obs_res) > 5.0:
            return {
                "status": "withheld_resolution_mismatch",
                "evaluated": False,
                "pred_resolution_m": pred_res,
                "obs_resolution_m": obs_res,
            }
        valid = np.isfinite(p_arr) & np.isfinite(o_arr)
        n_pix = int(np.count_nonzero(valid))
        if n_pix < 2:
            return {"status": "withheld_insufficient_overlapping_pixels", "evaluated": False, "mutually_valid_pixel_count": n_pix}
        diff = p_arr[valid] - o_arr[valid]
        pearson_r = None
        if float(np.std(p_arr[valid])) > 1e-8 and float(np.std(o_arr[valid])) > 1e-8:
            pearson_r = round(float(np.corrcoef(p_arr[valid], o_arr[valid])[0, 1]), 4)
        return {
            "status": "evaluated_aligned_support",
            "evaluated": True,
            "grid_identity_verified": grid_identity_verified,
            "grid_identity_hash": grid_identity_hash,
            "resolution_m": obs_res,
            "mutually_valid_pixel_count": n_pix,
            "spatial_mae": round(float(np.mean(np.abs(diff))), 6),
            "spatial_rmse": round(float(np.sqrt(np.mean(diff * diff))), 6),
            "spatial_bias": round(float(np.mean(diff)), 6),
            "spatial_pearson_r": pearson_r,
        }

    def score_against_worldline(
        self,
        *,
        forecast_id: str,
        plot_id: str,
        tenant_id: str,
        channel: str,
        observation_event_id: Optional[str] = None,
        worldline: CanonicalWorldlineService,
        namespace: str = "default",
        scene_store: Any = None,
        polygon_geojson: Optional[Dict[str, Any]] = None,
        as_of_time: Optional[str] = None,
        prediction_source: str = "calibrated",
        scored_at: Optional[str] = None,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
    ) -> ProspectiveScoreReceipt:
        """Score a pending prospective forecast strictly from a verified canonical worldline observation."""
        ch_key = str(channel or "").strip()
        cutoff_iso = str(as_of_time or datetime.now(timezone.utc).isoformat())
        events = worldline.select_eligible_events(
            plot_id=plot_id,
            event_type="OBSERVATION_QUALIFIED",
            valid_time_T=cutoff_iso,
            knowledge_cutoff_K=cutoff_iso,
            tenant_id=tenant_id,
            namespace=namespace,
            fail_on_corrupt=True,
        )

        scope = self._resolve_scope(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            allow_legacy_readonly=False,
        )
        with _LedgerProcessLock(self._lock_path(scope)):
            chain_state = self._verify_chain_unlocked(scope)
            issuances = {str(r["forecast_id"]): r for r in chain_state["issuances"]}
            iss = issuances.get(str(forecast_id))
            if iss is None:
                raise ProspectiveLedgerError(f"Unknown prospective forecast_id: {forecast_id}")

            issued_dt = _norm_utc_iso(iss["issued_at"], field_name="issued_at")
            target_dt = _norm_utc_iso(iss["target_valid_time"], field_name="target_valid_time")
            win_start_dt = _norm_utc_iso(iss["target_window_start"], field_name="target_window_start")
            win_end_dt = _norm_utc_iso(iss["target_window_end"], field_name="target_window_end")

            candidates: List[Tuple[Tuple[float, float, datetime, str], Dict[str, Any]]] = []
            rejection_reasons: List[str] = []
            for ev in events:
                if observation_event_id is not None and str(ev.get("event_id") or "") != str(observation_event_id):
                    continue
                obs_info, rej = self._validate_and_extract_worldline_observation(
                    ev,
                    expected_plot_id=plot_id,
                    expected_tenant_id=tenant_id,
                    expected_geometry_hash=str(iss.get("geometry_hash") or ""),
                    channel=ch_key,
                    scene_store=scene_store,
                    polygon_geojson=polygon_geojson,
                )
                if obs_info is None:
                    if rej:
                        rejection_reasons.append(f"{ev.get('event_id')}:{rej}")
                    continue
                obs_dt = _norm_utc_iso(obs_info["observed_at"], field_name="observed_at")
                comm_dt = _norm_utc_iso(obs_info["obs_committed_at"], field_name="obs_committed_at")
                if comm_dt <= issued_dt:
                    if observation_event_id is not None:
                        raise RetroactiveOutcomeViolation(
                            f"Worldline event {observation_event_id} committed_at {comm_dt.isoformat()} <= issuance {issued_dt.isoformat()}"
                        )
                    continue
                if obs_dt < win_start_dt or obs_dt > win_end_dt or obs_dt <= issued_dt:
                    if observation_event_id is not None:
                        raise CausalIssuanceViolation(
                            f"Worldline event {observation_event_id} acquisition {obs_dt.isoformat()} outside [{win_start_dt.isoformat()}, {win_end_dt.isoformat()}]"
                        )
                    continue
                sort_key = (
                    abs((obs_dt - target_dt).total_seconds()),
                    -float(obs_info["valid_pixel_fraction"]),
                    comm_dt,
                    str(obs_info["event_id"]),
                )
                candidates.append((sort_key, obs_info))

            if not candidates:
                detail = "; ".join(rejection_reasons[:3]) if rejection_reasons else "no_qualifying_worldline_observation_in_window"
                raise ObservationQualificationError(detail)

            candidates.sort(key=lambda item: item[0])
            best_obs = candidates[0][1]
            spatial_ver = self._compute_aligned_spatial_verification(iss, best_obs, ch_key)
            return self._append_score_receipt_unlocked(
                scope=scope,
                chain_state=chain_state,
                iss=iss,
                forecast_id=str(forecast_id),
                channel=ch_key,
                observed_at=best_obs["observed_at"],
                obs_committed_at=best_obs["obs_committed_at"],
                observation_content_hash=best_obs["observation_content_hash"],
                y_obs=best_obs["y_obs"],
                prediction_source=prediction_source,
                scored_at=scored_at,
                worldline_verified=True,
                verification_mode="canonical_worldline_verified",
                matched_observation_event_id=best_obs["event_id"],
                matched_observation_event_hash=best_obs["event_hash"],
                matched_scene_id=best_obs["scene_id"],
                observation_source=best_obs["source"],
                observation_resolution_m=best_obs["observation_resolution_m"],
                observation_spatial_support=best_obs["observation_spatial_support"],
                spatial_verification=spatial_ver,
                raster_content_hash_reverified=bool(best_obs.get("raster_content_hash_reverified")),
            )

    @staticmethod
    def _is_issuance_incomparable(
        iss: Mapping[str, Any],
        *,
        prediction_source: str,
        allow_legacy_pending_window: bool = False,
        ref_dt: Optional[datetime] = None,
    ) -> Tuple[bool, Optional[str]]:
        preds = iss.get("predicted_channels") or {}
        if not isinstance(preds, Mapping) or not preds:
            return True, "no_predicted_channels"
        try:
            target_dt = _norm_utc_iso(iss.get("target_valid_time"), field_name="target_valid_time")
            ws_dt = _norm_utc_iso(iss.get("target_window_start"), field_name="target_window_start")
            we_dt = _norm_utc_iso(iss.get("target_window_end"), field_name="target_window_end")
            if target_dt < ws_dt or target_dt > we_dt:
                return True, "target_valid_time_outside_window"
        except ProspectiveLedgerError:
            return True, "invalid_window_timestamps"

        if allow_legacy_pending_window and str(iss.get("ledger_schema_version") or "") == "asmae_prospective_issuance_v1":
            if ref_dt is not None and ref_dt <= we_dt:
                return False, None
            return True, "legacy_pre_v3_incomplete_baseline"

        has_any_valid_channel = False
        for ch_name, pred_entry in preds.items():
            if ch_name not in _CHANNEL_PHYSICAL_UNITS or not isinstance(pred_entry, Mapping):
                continue
            try:
                ProspectiveForecastLedger._resolve_prediction_distribution(
                    pred_entry,
                    forecast_id=str(iss.get("forecast_id") or ""),
                    channel=str(ch_name),
                    prediction_source=prediction_source,
                )
                has_any_valid_channel = True
            except ProspectiveLedgerError:
                continue
        if not has_any_valid_channel:
            return True, f"no_valid_channel_distribution_for_{prediction_source}"
        return False, None

    def reconcile_with_worldline(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        worldline: CanonicalWorldlineService,
        namespace: str = "default",
        scene_store: Any = None,
        polygon_geojson: Optional[Dict[str, Any]] = None,
        as_of_time: Optional[str] = None,
        prediction_source: str = "calibrated",
        persist_reconciliation_state: bool = True,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Idempotently match and score all eligible pending forecasts against verified worldline observations."""
        as_of_dt = _norm_utc_iso(as_of_time, field_name="as_of_time") if as_of_time else datetime.now(timezone.utc)
        cutoff_iso = as_of_dt.isoformat()
        events = worldline.select_eligible_events(
            plot_id=plot_id,
            event_type="OBSERVATION_QUALIFIED",
            valid_time_T=cutoff_iso,
            knowledge_cutoff_K=cutoff_iso,
            tenant_id=tenant_id,
            namespace=namespace,
            fail_on_corrupt=True,
        )

        scored_now: List[Dict[str, Any]] = []
        already_scored_skipped = 0
        window_dispositions: Dict[str, str] = {}
        rejection_samples: List[Dict[str, Any]] = []

        scope = self._resolve_scope(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            allow_legacy_readonly=True,
        )

        if scope.is_legacy:
            # Read-only legacy inspection: never rewrite or backfill pre-V3 issuances.
            chain_state = self._verify_chain_unlocked(scope)
            for iss in chain_state["issuances"]:
                fid = str(iss.get("forecast_id") or "")
                win_end_dt = _norm_utc_iso(iss["target_window_end"], field_name="target_window_end")
                incomp, _ = self._is_issuance_incomparable(
                    iss,
                    prediction_source=prediction_source,
                    allow_legacy_pending_window=True,
                    ref_dt=as_of_dt,
                )
                if incomp:
                    window_dispositions[fid] = "incomparable"
                elif as_of_dt > win_end_dt:
                    window_dispositions[fid] = "expired_unscored"
                else:
                    window_dispositions[fid] = "awaiting_future_observations"
            summary = self.summarize(
                plot_id=plot_id,
                tenant_id=tenant_id,
                farm_id=farm_id,
                geometry_hash=geometry_hash,
                as_of_time=cutoff_iso,
            )
            return {
                "reconciled_at": cutoff_iso,
                "legacy_partition_mode": "legacy_pre_v3_read_only",
                "scored_now_count": 0,
                "already_scored_skipped": 0,
                "scored_receipts": [],
                "window_dispositions": window_dispositions,
                "rejection_samples": [],
                "summary": summary,
            }

        with _LedgerProcessLock(self._lock_path(scope)):
            chain_state = self._verify_chain_unlocked(scope)
            issuances = list(chain_state["issuances"])
            existing_pairs: Set[Tuple[str, str]] = {
                (str(s.get("forecast_id")), str(s.get("channel")))
                for s in chain_state["scores"]
            }

            for iss in issuances:
                fid = str(iss.get("forecast_id") or "")
                incomp, incomp_reason = self._is_issuance_incomparable(
                    iss, prediction_source=prediction_source, allow_legacy_pending_window=False,
                )
                if incomp:
                    window_dispositions[fid] = "incomparable"
                    if incomp_reason and len(rejection_samples) < 12:
                        rejection_samples.append({"forecast_id": fid, "channel": None, "event_id": None, "reason": incomp_reason})
                    continue

                issued_dt = _norm_utc_iso(iss["issued_at"], field_name="issued_at")
                target_dt = _norm_utc_iso(iss["target_valid_time"], field_name="target_valid_time")
                win_start_dt = _norm_utc_iso(iss["target_window_start"], field_name="target_window_start")
                win_end_dt = _norm_utc_iso(iss["target_window_end"], field_name="target_window_end")
                channels = sorted((iss.get("predicted_channels") or {}).keys())

                fid_scored = False
                fid_rejected_in_win = False
                for ch_key in channels:
                    if (fid, ch_key) in existing_pairs:
                        already_scored_skipped += 1
                        fid_scored = True
                        continue

                    candidates: List[Tuple[Tuple[float, float, datetime, str], Dict[str, Any]]] = []
                    for ev in events:
                        oq = (ev.get("payload") or {}).get("observation_qualified") or {}
                        obs_dt_raw = _parse_utc_iso(str(oq.get("acquisition_time") or ev.get("observation_or_valid_time") or ev.get("effective_at") or ""))
                        comm_dt_raw = _parse_utc_iso(str(ev.get("committed_at") or ""))
                        if obs_dt_raw is None or comm_dt_raw is None:
                            continue
                        obs_utc = obs_dt_raw.astimezone(timezone.utc)
                        comm_utc = comm_dt_raw.astimezone(timezone.utc)
                        if obs_utc <= issued_dt or obs_utc < win_start_dt or obs_utc > win_end_dt:
                            continue
                        if comm_utc <= issued_dt:
                            fid_rejected_in_win = True
                            if len(rejection_samples) < 12:
                                rejection_samples.append({
                                    "forecast_id": fid,
                                    "channel": ch_key,
                                    "event_id": ev.get("event_id"),
                                    "reason": "retroactive_commit_before_issuance",
                                })
                            continue
                        obs_info, rej = self._validate_and_extract_worldline_observation(
                            ev,
                            expected_plot_id=plot_id,
                            expected_tenant_id=tenant_id,
                            expected_geometry_hash=str(iss.get("geometry_hash") or ""),
                            channel=ch_key,
                            scene_store=scene_store,
                            polygon_geojson=polygon_geojson,
                        )
                        if obs_info is None:
                            fid_rejected_in_win = True
                            if rej and len(rejection_samples) < 12:
                                rejection_samples.append({"forecast_id": fid, "channel": ch_key, "event_id": ev.get("event_id"), "reason": rej})
                            continue
                        sort_key = (
                            abs((obs_utc - target_dt).total_seconds()),
                            -float(obs_info["valid_pixel_fraction"]),
                            comm_utc,
                            str(obs_info["event_id"]),
                        )
                        candidates.append((sort_key, obs_info))

                    if not candidates:
                        continue
                    candidates.sort(key=lambda item: item[0])
                    best_obs = candidates[0][1]
                    spatial_ver = self._compute_aligned_spatial_verification(iss, best_obs, ch_key)
                    receipt = self._append_score_receipt_unlocked(
                        scope=scope,
                        chain_state=chain_state,
                        iss=iss,
                        forecast_id=fid,
                        channel=ch_key,
                        observed_at=best_obs["observed_at"],
                        obs_committed_at=best_obs["obs_committed_at"],
                        observation_content_hash=best_obs["observation_content_hash"],
                        y_obs=best_obs["y_obs"],
                        prediction_source=prediction_source,
                        scored_at=cutoff_iso,
                        worldline_verified=True,
                        verification_mode="canonical_worldline_verified",
                        matched_observation_event_id=best_obs["event_id"],
                        matched_observation_event_hash=best_obs["event_hash"],
                        matched_scene_id=best_obs["scene_id"],
                        observation_source=best_obs["source"],
                        observation_resolution_m=best_obs["observation_resolution_m"],
                        observation_spatial_support=best_obs["observation_spatial_support"],
                        spatial_verification=spatial_ver,
                        raster_content_hash_reverified=bool(best_obs.get("raster_content_hash_reverified")),
                    )
                    chain_state = self._verify_chain_unlocked(scope)
                    existing_pairs.add((fid, ch_key))
                    scored_now.append(receipt.to_dict())
                    fid_scored = True

                if fid_scored:
                    window_dispositions[fid] = "scored"
                elif as_of_dt > win_end_dt:
                    window_dispositions[fid] = "observation_rejected" if fid_rejected_in_win else "expired_unscored"
                else:
                    window_dispositions[fid] = (
                        "awaiting_qualified_observation" if fid_rejected_in_win else "awaiting_future_observations"
                    )

            if persist_reconciliation_state:
                state_obj = {
                    "reconciled_at": cutoff_iso,
                    "plot_id": scope.plot_id,
                    "tenant_id": scope.tenant_id,
                    "farm_id": scope.farm_id,
                    "geometry_hash": scope.geometry_hash,
                    "window_dispositions": window_dispositions,
                    "rejection_samples": rejection_samples,
                }
                _atomic_write_text(
                    self._reconciliation_state_path(scope),
                    json.dumps(state_obj, sort_keys=True, indent=2),
                )
                db_path = self._sqlite_path(scope)
                if db_path.is_file():
                    with contextlib.closing(_open_sqlite(db_path)) as conn:
                        _ensure_sqlite_schema(conn)
                        conn.execute("BEGIN IMMEDIATE;")
                        try:
                            conn.execute(
                                "INSERT OR REPLACE INTO reconciliation_state (id, reconciled_at, state_json) VALUES (1, ?, ?)",
                                (cutoff_iso, _canonical_json(state_obj)),
                            )
                            conn.commit()
                        except Exception:
                            conn.rollback()
                            raise

        summary = self.summarize(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            as_of_time=cutoff_iso,
        )
        return {
            "reconciled_at": cutoff_iso,
            "scored_now_count": len(scored_now),
            "already_scored_skipped": already_scored_skipped,
            "scored_receipts": scored_now,
            "window_dispositions": window_dispositions,
            "rejection_samples": rejection_samples,
            "summary": summary,
        }

    def summarize(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        as_of_time: Optional[str] = None,
        valid_time_T: Optional[str] = None,
        knowledge_cutoff_K: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Summarize pending, rejected, incomparable, expired, and verified prospective scores."""
        t_dt = (
            _norm_utc_iso(valid_time_T, field_name="valid_time_T")
            if valid_time_T is not None and str(valid_time_T).strip() != ""
            else None
        )
        k_dt = (
            _norm_utc_iso(knowledge_cutoff_K, field_name="knowledge_cutoff_K")
            if knowledge_cutoff_K is not None and str(knowledge_cutoff_K).strip() != ""
            else None
        )
        as_of_dt = (
            _norm_utc_iso(as_of_time, field_name="as_of_time")
            if as_of_time is not None and str(as_of_time).strip() != ""
            else None
        )
        bitemporal_active = (t_dt is not None) or (k_dt is not None)
        if bitemporal_active:
            eff_t = t_dt or k_dt or as_of_dt or datetime.now(timezone.utc)
            eff_k = k_dt or t_dt or as_of_dt or datetime.now(timezone.utc)
            eff_valid_cutoff: Optional[datetime] = min(eff_t, eff_k)
            eff_knowledge_cutoff: Optional[datetime] = eff_k
            ref_dt = eff_valid_cutoff
        else:
            eff_t = None
            eff_k = None
            eff_valid_cutoff = None
            eff_knowledge_cutoff = None
            ref_dt = as_of_dt if as_of_dt is not None else datetime.now(timezone.utc)

        scope = self._resolve_scope(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            allow_legacy_readonly=True,
        )
        if scope.is_legacy or not scope.scope_dir.exists():
            chain_info = self._verify_chain_unlocked(scope)
        else:
            with _LedgerProcessLock(self._lock_path(scope)):
                chain_info = self._verify_chain_unlocked(scope)

        raw_issuances = chain_info["issuances"]
        raw_scores = chain_info["scores"]
        if bitemporal_active and eff_valid_cutoff is not None and eff_knowledge_cutoff is not None:
            issuances: List[Dict[str, Any]] = []
            for iss_r in raw_issuances:
                iss_dt_p = _parse_utc_iso(str(iss_r.get("issued_at") or ""))
                if iss_dt_p is not None and iss_dt_p.astimezone(timezone.utc) > eff_knowledge_cutoff:
                    continue
                srv_raw = iss_r.get("server_recorded_at")
                if srv_raw:
                    srv_p = _parse_utc_iso(str(srv_raw))
                    if srv_p is not None and srv_p.astimezone(timezone.utc) > eff_knowledge_cutoff:
                        continue
                issuances.append(iss_r)
            vis_iss_map = {str(r.get("forecast_id")): r for r in issuances}
            scores: List[Dict[str, Any]] = []
            for scr_r in raw_scores:
                iss_parent = vis_iss_map.get(str(scr_r.get("forecast_id") or ""))
                if iss_parent is None:
                    continue
                # Physical/target/observed timestamps must satisfy <= eff_valid_cutoff = min(T, K)
                tgt_p = _parse_utc_iso(str(iss_parent.get("target_valid_time") or ""))
                if tgt_p is not None and tgt_p.astimezone(timezone.utc) > eff_valid_cutoff:
                    continue
                obs_p = _parse_utc_iso(str(scr_r.get("observed_at") or ""))
                if obs_p is not None and obs_p.astimezone(timezone.utc) > eff_valid_cutoff:
                    continue
                # Knowledge timestamps must satisfy <= K
                is_future_k = False
                for k_field in ("obs_committed_at", "scored_at"):
                    kv = scr_r.get(k_field)
                    if kv:
                        kp = _parse_utc_iso(str(kv))
                        if kp is not None and kp.astimezone(timezone.utc) > eff_knowledge_cutoff:
                            is_future_k = True
                            break
                if is_future_k:
                    continue
                scores.append(scr_r)
        else:
            issuances = raw_issuances
            scores = raw_scores

        rec_state: Dict[str, Any] = {}
        rec_state_path = self._reconciliation_state_path(scope)
        if rec_state_path.is_file():
            try:
                loaded_rec = json.loads(rec_state_path.read_text(encoding="utf-8"))
                if isinstance(loaded_rec, dict):
                    rec_ts = _parse_utc_iso(str(loaded_rec.get("reconciled_at") or ""))
                    if (
                        eff_knowledge_cutoff is None
                        or rec_ts is None
                        or rec_ts.astimezone(timezone.utc) <= eff_knowledge_cutoff
                    ):
                        rec_state = loaded_rec
            except Exception:
                rec_state = {}

        scored_fids = {str(s.get("forecast_id")) for s in scores}
        pending = [r for r in issuances if str(r.get("forecast_id")) not in scored_fids]
        saved_disp = dict(rec_state.get("window_dispositions") or {}) if isinstance(rec_state, dict) else {}

        disp_counts: Dict[str, int] = {status_name: 0 for status_name in WINDOW_STATUS_VALUES}
        disp_counts["scored"] = len(scored_fids)
        legacy_incomplete_baseline_count = 0

        for r in pending:
            fid = str(r.get("forecast_id") or "")
            if str(r.get("ledger_schema_version") or "") == "asmae_prospective_issuance_v1":
                legacy_incomplete_baseline_count += 1
            raw_d = saved_disp.get(fid)
            norm_d = _normalize_window_status(raw_d) if raw_d is not None else None
            win_end = _parse_utc_iso(str(r.get("target_window_end") or ""))
            incomp, _ = self._is_issuance_incomparable(
                r,
                prediction_source="calibrated",
                allow_legacy_pending_window=scope.is_legacy,
                ref_dt=ref_dt,
            )
            if incomp or norm_d == "incomparable":
                disp_counts["incomparable"] += 1
            elif norm_d == "observation_rejected":
                disp_counts["observation_rejected"] += 1
            elif norm_d == "awaiting_qualified_observation":
                if win_end is not None and ref_dt > win_end.astimezone(timezone.utc):
                    disp_counts["observation_rejected"] += 1
                else:
                    disp_counts["awaiting_qualified_observation"] += 1
            elif win_end is not None and ref_dt > win_end.astimezone(timezone.utc):
                disp_counts["expired_unscored"] += 1
            else:
                disp_counts["awaiting_future_observations"] += 1

        iss_by_id = {str(r["forecast_id"]): r for r in issuances}
        by_horizon: Dict[str, List[Dict[str, Any]]] = {}
        for s in scores:
            fid = str(s.get("forecast_id"))
            h = int((iss_by_id.get(fid) or {}).get("horizon_days") or 0)
            bucket = (
                "short_1_7d" if h <= 7
                else "medium_8_16d" if h <= 16
                else "extended_17_35d" if h <= 35
                else "exploratory_gt35d"
            )
            by_horizon.setdefault(bucket, []).append(s)

        def _agg(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
            if not rows:
                return {
                    "n": 0,
                    "effective_sample_count": 0,
                    "mae": None,
                    "rmse": None,
                    "bias": None,
                    "mse_skill_vs_persistence": None,
                    "mse_skill_vs_climatology": None,
                    "mean_crps": None,
                    "coverage_1sigma": None,
                    "coverage_2sigma": None,
                    "missing_persistence_baseline_count": 0,
                }
            sq = [float(r["squared_error"]) for r in rows]
            ae = [abs(float(r.get("abs_error") if r.get("abs_error") is not None else r["error"])) for r in rows]
            errs = [float(r["error"]) for r in rows]
            pers_rows = [r for r in rows if r.get("persistence_squared_error") is not None]
            clim_rows = [r for r in rows if r.get("clim_squared_error") is not None]
            cycles = {
                str(
                    r.get("issuance_cycle_id")
                    or (iss_by_id.get(str(r.get("forecast_id"))) or {}).get("issuance_cycle_id")
                    or f"{plot_id}_{str(r.get('observed_at') or '')[:10]}"
                )
                for r in rows
            }
            mse_pers = (
                round(1.0 - (sum(float(r["squared_error"]) for r in pers_rows) / max(1e-12, sum(float(r["persistence_squared_error"]) for r in pers_rows))), 6)
                if pers_rows
                else None
            )
            mse_clim = (
                round(1.0 - (sum(float(r["squared_error"]) for r in clim_rows) / max(1e-12, sum(float(r["clim_squared_error"]) for r in clim_rows))), 6)
                if clim_rows
                else None
            )
            return {
                "n": len(rows),
                "effective_sample_count": len(cycles),
                "mae": round(sum(ae) / len(ae), 6),
                "rmse": round(math.sqrt(sum(sq) / len(sq)), 6),
                "bias": round(sum(errs) / len(errs), 6),
                "mse_skill_vs_persistence": mse_pers,
                "mse_skill_vs_climatology": mse_clim,
                "mean_crps": round(sum(float(r["crps"]) for r in rows) / len(rows), 6),
                "coverage_1sigma": round(sum(1 for r in rows if r.get("within_1sigma")) / len(rows), 4),
                "coverage_2sigma": round(sum(1 for r in rows if r.get("within_2sigma")) / len(rows), 4),
                "missing_persistence_baseline_count": len(rows) - len(pers_rows),
            }

        verified_scores = [s for s in scores if bool(s.get("worldline_verified"))]
        unverified_scores = [s for s in scores if not bool(s.get("worldline_verified"))]
        expired_total = disp_counts["expired_unscored"] + disp_counts["observation_rejected"]

        if verified_scores:
            top_status = "scored" if len(scored_fids) == len(issuances) else "evaluated_worldline_verified_prospective_records"
        elif unverified_scores:
            top_status = "evaluated_unverified_caller_records_only"
        elif issuances:
            if disp_counts["awaiting_qualified_observation"] > 0 and disp_counts["awaiting_future_observations"] == 0:
                top_status = "awaiting_qualified_observation"
            elif disp_counts["awaiting_future_observations"] > 0:
                top_status = "awaiting_future_observations"
            elif disp_counts["observation_rejected"] > 0:
                top_status = "observation_rejected"
            elif disp_counts["expired_unscored"] > 0:
                top_status = "expired_unscored"
            else:
                top_status = "incomparable"
        else:
            top_status = "no_prospective_issuances_recorded_yet"

        return {
            "ledger_schema_version": "asmae_prospective_ledger_v3",
            "epistemic_scope": "genuinely_prospective_post_issuance_only",
            "scope_partition_mode": "legacy_pre_v3_read_only" if scope.is_legacy else "v3_4part_sqlite_wal",
            "legacy_partition_mode": "legacy_pre_v3_read_only" if scope.is_legacy else None,
            "legacy_incomplete_baseline_count": legacy_incomplete_baseline_count,
            "chain_integrity_valid": bool(chain_info["chain_valid"]),
            "sqlite_verified": bool(chain_info.get("sqlite_verified")),
            "external_anchor_present": bool(chain_info.get("external_anchor_present")),
            "anchor_verified": bool(chain_info.get("anchor_verified")),
            "anchor_authority_tier": chain_info.get("anchor_authority_tier"),
            "issuance_count": len(issuances),
            "pending_issuance_count": len(pending),
            "scored_forecast_count": len(scored_fids),
            "scored_channel_receipt_count": len(scores),
            "worldline_verified_score_count": len(verified_scores),
            "unverified_caller_score_count": len(unverified_scores),
            "window_status_counts": disp_counts,
            "expired_unobserved_count": expired_total,
            "issuance_head_sha256": chain_info["issuance_head_sha256"],
            "score_head_sha256": chain_info["score_head_sha256"],
            "aggregate_prospective_metrics": _agg(scores),
            "worldline_verified_prospective_metrics": _agg(verified_scores),
            "by_horizon": {b: _agg(rows) for b, rows in sorted(by_horizon.items())},
            "valid_time_T": eff_t.isoformat() if eff_t is not None else None,
            "knowledge_cutoff_K": eff_k.isoformat() if eff_k is not None else None,
            "effective_valid_cutoff": eff_valid_cutoff.isoformat() if eff_valid_cutoff is not None else None,
            "status": top_status,
        }

    def build_verified_learning_projections(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        as_of_time: Optional[str] = None,
        valid_time_T: Optional[str] = None,
        knowledge_cutoff_K: Optional[str] = None,
        crop_season_resolver: Optional[Callable[..., Optional[str]]] = None,
    ) -> List[Dict[str, Any]]:
        """Join verified prospective scores with immutable issuances under bitemporal (T, K) / as_of_time filtering."""
        t_dt = (
            _norm_utc_iso(valid_time_T, field_name="valid_time_T")
            if valid_time_T is not None and str(valid_time_T).strip() != ""
            else None
        )
        k_dt = (
            _norm_utc_iso(knowledge_cutoff_K, field_name="knowledge_cutoff_K")
            if knowledge_cutoff_K is not None and str(knowledge_cutoff_K).strip() != ""
            else None
        )
        as_of_dt = (
            _norm_utc_iso(as_of_time, field_name="as_of_time")
            if as_of_time is not None and str(as_of_time).strip() != ""
            else None
        )
        if t_dt is not None or k_dt is not None:
            eff_t = t_dt or k_dt or as_of_dt or datetime.now(timezone.utc)
            eff_k = k_dt or t_dt or as_of_dt or datetime.now(timezone.utc)
            eff_valid_cutoff: Optional[datetime] = min(eff_t, eff_k)
            eff_knowledge_cutoff: Optional[datetime] = eff_k
        elif as_of_dt is not None:
            eff_valid_cutoff = as_of_dt
            eff_knowledge_cutoff = as_of_dt
        else:
            eff_valid_cutoff = None
            eff_knowledge_cutoff = None

        scope = self._resolve_scope(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            allow_legacy_readonly=True,
        )
        if scope.is_legacy or not scope.scope_dir.exists():
            return []

        with _LedgerProcessLock(self._lock_path(scope)):
            chain_info = self._verify_chain_unlocked(scope)

        if not bool(chain_info.get("chain_valid")):
            return []

        raw_issuances = list(chain_info.get("issuances") or [])
        raw_scores = list(chain_info.get("scores") or [])

        vis_iss_map: Dict[str, Dict[str, Any]] = {}
        for iss_r in raw_issuances:
            if str(iss_r.get("ledger_schema_version") or "") == "asmae_prospective_issuance_v1":
                continue
            if eff_knowledge_cutoff is not None:
                iss_dt_p = _parse_utc_iso(str(iss_r.get("issued_at") or ""))
                if iss_dt_p is not None and iss_dt_p.astimezone(timezone.utc) > eff_knowledge_cutoff:
                    continue
                srv_raw = iss_r.get("server_recorded_at")
                if srv_raw:
                    srv_p = _parse_utc_iso(str(srv_raw))
                    if srv_p is not None and srv_p.astimezone(timezone.utc) > eff_knowledge_cutoff:
                        continue
            fid = str(iss_r.get("forecast_id") or "").strip()
            if fid:
                vis_iss_map[fid] = iss_r

        projections: List[Dict[str, Any]] = []
        for scr_r in raw_scores:
            if not bool(scr_r.get("worldline_verified")):
                continue
            fid = str(scr_r.get("forecast_id") or "").strip()
            iss_parent = vis_iss_map.get(fid)
            if iss_parent is None:
                continue

            if eff_valid_cutoff is not None and eff_knowledge_cutoff is not None:
                tgt_p = _parse_utc_iso(str(iss_parent.get("target_valid_time") or ""))
                if tgt_p is not None and tgt_p.astimezone(timezone.utc) > eff_valid_cutoff:
                    continue
                obs_p = _parse_utc_iso(str(scr_r.get("observed_at") or ""))
                if obs_p is not None and obs_p.astimezone(timezone.utc) > eff_valid_cutoff:
                    continue
                is_future_k = False
                for k_field in ("obs_committed_at", "scored_at"):
                    kv = scr_r.get(k_field)
                    if kv:
                        kp = _parse_utc_iso(str(kv))
                        if kp is not None and kp.astimezone(timezone.utc) > eff_knowledge_cutoff:
                            is_future_k = True
                            break
                if is_future_k:
                    continue

            resolved_cs: Optional[str] = None
            if crop_season_resolver is not None:
                try:
                    resolved_cs = crop_season_resolver(scr_r, iss_parent)
                except TypeError:
                    with contextlib.suppress(Exception):
                        resolved_cs = crop_season_resolver(iss_parent)
                except Exception:
                    resolved_cs = None

            try:
                proj = project_score_with_issuance(
                    scr_r,
                    iss_parent,
                    crop_season_id=resolved_cs,
                )
            except ProspectiveLedgerError:
                continue
            projections.append(proj)

        projections.sort(
            key=lambda p: (
                str(p.get("observed_at") or ""),
                str(p.get("scored_at") or ""),
                str(p.get("forecast_id") or ""),
                str(p.get("channel") or ""),
            )
        )
        return projections


def _extract_expert_preds_from_issuance(
    issuance_rec: Mapping[str, Any],
    channel: str,
    ch_entry: Mapping[str, Any],
    bma_weights: Mapping[str, Any],
) -> Dict[str, float]:
    """Extract per-expert channel predictions from channel entry or specialist_outputs without mutation."""
    out: Dict[str, float] = {}
    ch_lower = str(channel or "").strip().lower()

    # 1. Explicit per-channel expert predictions on predicted_channels[channel]
    for key in ("expert_preds", "specialist_preds", "specialist_predictions", "experts"):
        raw_map = ch_entry.get(key)
        if isinstance(raw_map, Mapping) and raw_map:
            for exp_k, exp_v in raw_map.items():
                val = _finite_float_or_none(exp_v)
                if val is None and isinstance(exp_v, Mapping):
                    val = _finite_float_or_none(
                        exp_v.get("mean")
                        if exp_v.get("mean") is not None
                        else (exp_v.get("pred") if exp_v.get("pred") is not None else exp_v.get("value"))
                    )
                if val is not None:
                    out[str(exp_k)] = float(val)
            if out:
                return out

    # 2. Fallback to issuance_rec["specialist_outputs"]
    spec_out = issuance_rec.get("specialist_outputs")
    if isinstance(spec_out, Mapping) and spec_out:
        # Shape A: specialist_outputs[channel] = {expert_name: pred_or_dict}
        ch_bucket = spec_out.get(channel)
        if ch_bucket is None and ch_lower:
            ch_bucket = spec_out.get(ch_lower)
        if isinstance(ch_bucket, Mapping):
            for exp_k, exp_v in ch_bucket.items():
                val = _finite_float_or_none(exp_v)
                if val is None and isinstance(exp_v, Mapping):
                    val = _finite_float_or_none(
                        exp_v.get("mean")
                        if exp_v.get("mean") is not None
                        else (exp_v.get("pred") if exp_v.get("pred") is not None else exp_v.get("value"))
                    )
                if val is not None:
                    out[str(exp_k)] = float(val)
            if out:
                return out

        # Shape B: specialist_outputs[expert_name] = {channel: val, ...} or float (if expert in bma_weights)
        bma_keys = {str(k) for k in bma_weights.keys()}
        for exp_k, exp_v in spec_out.items():
            exp_name = str(exp_k)
            if isinstance(exp_v, Mapping):
                cand = exp_v.get(channel)
                if cand is None and ch_lower:
                    cand = exp_v.get(ch_lower)
                if cand is None and isinstance(exp_v.get("predicted_channels"), Mapping):
                    pc_map = exp_v["predicted_channels"]
                    cand = pc_map.get(channel) if channel in pc_map else pc_map.get(ch_lower)
                if cand is None and exp_name in bma_keys:
                    cand = exp_v.get("mean") if exp_v.get("mean") is not None else exp_v.get("pred")
                val = _finite_float_or_none(cand)
                if val is None and isinstance(cand, Mapping):
                    val = _finite_float_or_none(
                        cand.get("mean")
                        if cand.get("mean") is not None
                        else (cand.get("pred") if cand.get("pred") is not None else cand.get("value"))
                    )
                if val is not None:
                    out[exp_name] = float(val)
            elif exp_name in bma_keys:
                val = _finite_float_or_none(exp_v)
                if val is not None:
                    out[exp_name] = float(val)

    return out


def project_score_with_issuance(
    score_rec: Mapping[str, Any],
    issuance_rec: Mapping[str, Any],
    *,
    crop_season_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a verified, non-mutating learning projection joining an immutable score with its issuance (V41-P1-01)."""
    score_dict = (
        copy.deepcopy(score_rec.to_dict())
        if hasattr(score_rec, "to_dict")
        else copy.deepcopy(dict(score_rec))
    )
    iss_dict = (
        issuance_rec.to_dict()
        if hasattr(issuance_rec, "to_dict")
        else dict(issuance_rec)
    )

    score_fid = str(score_dict.get("forecast_id") or "").strip()
    iss_fid = str(iss_dict.get("forecast_id") or "").strip()
    if not score_fid or not iss_fid or score_fid != iss_fid:
        raise ProspectiveLedgerError(
            f"score_to_issuance_forecast_id_mismatch:score={score_fid!r}!=issuance={iss_fid!r}"
        )

    score_iss_sha = str(score_dict.get("issuance_record_sha256") or "").strip()
    iss_sha = str(iss_dict.get("record_sha256") or "").strip()
    if not score_iss_sha or not iss_sha or score_iss_sha != iss_sha:
        raise ProspectiveLedgerError(
            f"score_to_issuance_sha256_mismatch:forecast_id={score_fid}:"
            f"score={score_iss_sha!r}!=issuance={iss_sha!r}"
        )

    crop_post = (
        iss_dict.get("crop_posterior")
        if isinstance(iss_dict.get("crop_posterior"), Mapping)
        else {}
    )
    crop_identity_verified = bool(crop_post.get("crop_identity_verified", False))
    crop_code = "unknown"
    for c_key in ("crop_code", "crop", "crop_type", "resolved_crop_code"):
        raw_c = str(crop_post.get(c_key) or "").strip()
        if raw_c:
            crop_code = raw_c
            break

    ref_ts_raw = (
        score_dict.get("observed_at")
        or iss_dict.get("target_valid_time")
        or iss_dict.get("issued_at")
        or ""
    )
    ref_dt = _parse_utc_iso(str(ref_ts_raw))
    if ref_dt is not None:
        ref_utc = ref_dt.astimezone(timezone.utc)
        observed_year: Any = ref_utc.year
        quarter_num = (ref_utc.month - 1) // 3 + 1
    else:
        observed_year = "unknown"
        quarter_num = 0

    explicit_cs = str(crop_season_id or "").strip()
    post_cs = str(crop_post.get("crop_season_id") or crop_post.get("cycle_id") or "").strip()

    def _is_auth_cs_label(raw_label: str) -> bool:
        clean = str(raw_label or "").strip()
        if not clean:
            return False
        low = clean.lower()
        return not (low.startswith("unverified") or low.startswith("unknown"))

    if explicit_cs:
        resolved_crop_season_id = explicit_cs
        crop_season_authoritative = _is_auth_cs_label(explicit_cs)
    elif post_cs:
        resolved_crop_season_id = post_cs
        crop_season_authoritative = bool(crop_identity_verified) and _is_auth_cs_label(post_cs)
    else:
        resolved_crop_season_id = f"unverified_crop_{observed_year}_Q{quarter_num}"
        crop_season_authoritative = False

    bma_weights = dict(iss_dict.get("bma_weights") or {})
    channel = str(score_dict.get("channel") or "").strip()
    pred_channels = (
        iss_dict.get("predicted_channels")
        if isinstance(iss_dict.get("predicted_channels"), Mapping)
        else {}
    )
    ch_entry_raw = pred_channels.get(channel)
    if ch_entry_raw is None and channel:
        ch_entry_raw = pred_channels.get(channel.lower())
    ch_entry = ch_entry_raw if isinstance(ch_entry_raw, Mapping) else {}

    raw_mean = _finite_float_or_none(ch_entry.get("raw_mean"))
    raw_sigma = _finite_float_or_none(ch_entry.get("raw_sigma"))
    bma_mean = _finite_float_or_none(ch_entry.get("bma_mean"))
    bma_sigma = _finite_float_or_none(ch_entry.get("bma_sigma"))
    y_pers = (
        _finite_float_or_none(score_dict.get("y_pers"))
        if score_dict.get("y_pers") is not None
        else _finite_float_or_none(ch_entry.get("y_pers"))
    )
    y_clim = (
        _finite_float_or_none(score_dict.get("y_clim"))
        if score_dict.get("y_clim") is not None
        else _finite_float_or_none(ch_entry.get("y_clim"))
    )

    y_obs = _finite_float_or_none(score_dict.get("y_obs"))
    expert_preds = _extract_expert_preds_from_issuance(iss_dict, channel, ch_entry, bma_weights)
    expert_errors: Dict[str, float] = {}
    if expert_preds and y_obs is not None:
        expert_errors = {
            k: round(float(pred) - float(y_obs), 8)
            for k, pred in expert_preds.items()
        }
    elif isinstance(score_dict.get("expert_errors"), Mapping) and score_dict.get("expert_errors"):
        expert_errors = {
            str(k): float(v)
            for k, v in score_dict["expert_errors"].items()
            if _finite_float_or_none(v) is not None
        }

    h_raw = iss_dict.get("horizon_days")
    horizon_days: Optional[int] = int(h_raw) if h_raw is not None else None

    obs_event_id = (
        score_dict.get("matched_observation_event_id")
        if score_dict.get("matched_observation_event_id") is not None
        else score_dict.get("observation_event_id")
    )

    projection: Dict[str, Any] = dict(score_dict)
    projection.update({
        "model_version": str(iss_dict.get("model_version") or ""),
        "calibration_version": str(iss_dict.get("calibration_version") or ""),
        "state_schema_version": str(iss_dict.get("state_schema_version") or ""),
        "tenant_id": str(iss_dict.get("tenant_id") or score_dict.get("tenant_id") or ""),
        "farm_id": iss_dict.get("farm_id"),
        "plot_id": str(iss_dict.get("plot_id") or score_dict.get("plot_id") or ""),
        "geometry_hash": str(iss_dict.get("geometry_hash") or ""),
        "issuance_authority_mode": str(iss_dict.get("issuance_authority_mode") or ""),
        "prospective_qualification_eligible": bool(
            iss_dict.get("prospective_qualification_eligible", False)
        ),
        "issued_at": iss_dict.get("issued_at"),
        "server_recorded_at": iss_dict.get("server_recorded_at"),
        "knowledge_cutoff_time": iss_dict.get("knowledge_cutoff_time"),
        "target_valid_time": iss_dict.get("target_valid_time"),
        "horizon_days": horizon_days,
        "observation_event_id": obs_event_id,
        "observation_content_hash": score_dict.get("observation_content_hash"),
        "obs_committed_at": score_dict.get("obs_committed_at"),
        "raster_content_hash_reverified": bool(score_dict.get("raster_content_hash_reverified", False)),
        "baseline_frozen_at_issuance": bool(score_dict.get("baseline_frozen_at_issuance", False)),
        "crop_identity_verified": crop_identity_verified,
        "crop_code": crop_code,
        "crop_season_id": resolved_crop_season_id,
        "crop_season_authoritative": crop_season_authoritative,
        "bma_weights": bma_weights,
        "raw_mean": raw_mean,
        "raw_sigma": raw_sigma,
        "bma_mean": bma_mean,
        "bma_sigma": bma_sigma,
        "y_pers": y_pers,
        "y_clim": y_clim,
        "expert_preds": expert_preds,
        "expert_errors": expert_errors,
        "projection_source": "canonical_ledger_issuance_join_v4_2",
    })
    return projection


def summarize_cohort_prospective_ledger(
    ledger_root: Path,
    plot_scopes: Sequence[Mapping[str, Any]],
    *,
    as_of_time: Optional[str] = None,
    valid_time_T: Optional[str] = None,
    knowledge_cutoff_K: Optional[str] = None,
) -> Dict[str, Any]:
    """Aggregate prospective forecast ledger health and cluster-aware metrics across cohort scopes."""
    ledger = ProspectiveForecastLedger(ledger_root, require_worldline_proof=True)
    per_plot: List[Dict[str, Any]] = []
    tot_iss = 0
    tot_pending = 0
    tot_scored = 0
    tot_verified = 0
    tot_unverified = 0
    tot_expired = 0
    tot_eff_cycles = 0
    tot_legacy_incomplete = 0
    all_valid = True
    all_scores: List[Dict[str, Any]] = []
    verified_scores: List[Dict[str, Any]] = []
    agg_window_counts: Dict[str, int] = {k: 0 for k in WINDOW_STATUS_VALUES}

    for sc in plot_scopes:
        pid = str(sc.get("plot_id") or "")
        tid = str(sc.get("tenant_id") or "default_tenant")
        fid = sc.get("farm_id")
        ghash = sc.get("geometry_hash")
        if not pid:
            continue
        s = ledger.summarize(
            plot_id=pid,
            tenant_id=tid,
            farm_id=str(fid) if fid else None,
            geometry_hash=str(ghash) if ghash else None,
            as_of_time=as_of_time,
            valid_time_T=valid_time_T,
            knowledge_cutoff_K=knowledge_cutoff_K,
        )
        tot_iss += int(s["issuance_count"])
        tot_pending += int(s["pending_issuance_count"])
        tot_scored += int(s["scored_forecast_count"])
        tot_verified += int(s["worldline_verified_score_count"])
        tot_unverified += int(s["unverified_caller_score_count"])
        tot_expired += int(s["expired_unobserved_count"])
        tot_legacy_incomplete += int(s.get("legacy_incomplete_baseline_count") or 0)
        for st_k, st_v in (s.get("window_status_counts") or {}).items():
            if st_k in agg_window_counts:
                agg_window_counts[st_k] += int(st_v or 0)
        all_valid = all_valid and bool(s["chain_integrity_valid"])

        scope = ledger._resolve_scope(
            plot_id=pid,
            tenant_id=tid,
            farm_id=str(fid) if fid else None,
            geometry_hash=str(ghash) if ghash else None,
            allow_legacy_readonly=True,
        )
        if scope.is_legacy or not scope.scope_dir.exists():
            p_rows = ledger._verify_chain_unlocked(scope)["scores"]
        else:
            with _LedgerProcessLock(ledger._lock_path(scope)):
                p_rows = ledger._verify_chain_unlocked(scope)["scores"]
        for sr in p_rows:
            all_scores.append(sr)
            if sr.get("worldline_verified"):
                verified_scores.append(sr)
        tot_eff_cycles += int((s.get("worldline_verified_prospective_metrics") or {}).get("effective_sample_count") or 0)
        per_plot.append({
            "plot_id": pid,
            "farm_id": fid,
            "geometry_hash": ghash,
            "scope_partition_mode": s["scope_partition_mode"],
            "issuance_count": s["issuance_count"],
            "pending_issuance_count": s["pending_issuance_count"],
            "scored_forecast_count": s["scored_forecast_count"],
            "worldline_verified_score_count": s["worldline_verified_score_count"],
            "expired_unobserved_count": s["expired_unobserved_count"],
            "window_status_counts": s["window_status_counts"],
            "chain_integrity_valid": s["chain_integrity_valid"],
            "sqlite_verified": s["sqlite_verified"],
            "anchor_verified": s["anchor_verified"],
            "status": s["status"],
        })

    def _agg_cohort(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        if not rows:
            return {"n": 0, "effective_sample_count": 0, "mae": None, "rmse": None, "bias": None, "mse_skill_vs_persistence": None, "mean_crps": None}
        sq = [float(r["squared_error"]) for r in rows]
        ae = [abs(float(r.get("abs_error") if r.get("abs_error") is not None else r["error"])) for r in rows]
        errs = [float(r["error"]) for r in rows]
        pers = [r for r in rows if r.get("persistence_squared_error") is not None]
        cycles = {str(r.get("issuance_cycle_id") or r.get("forecast_id")) for r in rows}
        return {
            "n": len(rows),
            "effective_sample_count": len(cycles),
            "mae": round(sum(ae) / len(ae), 6),
            "rmse": round(math.sqrt(sum(sq) / len(sq)), 6),
            "bias": round(sum(errs) / len(errs), 6),
            "mse_skill_vs_persistence": (
                round(1.0 - (sum(float(r["squared_error"]) for r in pers) / max(1e-12, sum(float(r["persistence_squared_error"]) for r in pers))), 6)
                if pers
                else None
            ),
            "mean_crps": round(sum(float(r["crps"]) for r in rows) / len(rows), 6),
        }

    return {
        "ledger_schema_version": "asmae_prospective_ledger_v3",
        "chain_integrity_valid": all_valid,
        "total_issuances": tot_iss,
        "total_pending_issuances": tot_pending,
        "total_scored_forecasts": tot_scored,
        "worldline_verified_score_count": tot_verified,
        "unverified_caller_score_count": tot_unverified,
        "expired_unobserved_count": tot_expired,
        "legacy_incomplete_baseline_count": tot_legacy_incomplete,
        "window_status_counts": agg_window_counts,
        "effective_independent_cycle_count": tot_eff_cycles,
        "worldline_verified_aggregate_metrics": _agg_cohort(verified_scores),
        "all_records_aggregate_metrics": _agg_cohort(all_scores),
        "per_plot": per_plot,
    }


__all__ = [
    "CausalIssuanceViolation",
    "ImmutableIssuanceError",
    "ImmutableScoreError",
    "IntegrityTamperError",
    "ObservationQualificationError",
    "ProspectiveForecastIssuance",
    "ProspectiveForecastLedger",
    "ProspectiveLedgerError",
    "ProspectiveScoreReceipt",
    "RetroactiveOutcomeViolation",
    "WINDOW_STATUS_VALUES",
    "compute_scene_raster_content_hash",
    "load_and_hash_scene_rasters_atomic",
    "predeclare_verification_window",
    "project_score_with_issuance",
    "summarize_cohort_prospective_ledger",
]

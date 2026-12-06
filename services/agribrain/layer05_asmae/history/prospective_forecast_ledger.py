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

import base64
import contextlib
import copy
import hashlib
import hmac
import inspect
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

try:
    from services.agribrain.common.plot_namespace import (
        LeaseLostError as SharedLeaseLostError,
        compute_domain_scope_hash,
        is_placeholder_identifier,
        resolve_and_validate_fencing_generation,
    )
except ImportError:  # pragma: no cover
    from common.plot_namespace import (  # type: ignore[no-redef]
        LeaseLostError as SharedLeaseLostError,
        compute_domain_scope_hash,
        is_placeholder_identifier,
        resolve_and_validate_fencing_generation,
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
_PRODUCTION_ANCHOR_TIERS: frozenset[str] = frozenset({
    "PROVISIONED_HMAC_ANCHOR_SECRET",
    "PROVISIONED_ED25519_ANCHOR",
})


class ProspectiveLedgerError(ValueError):
    """Base error for causal, scope, or authority violations in the prospective ledger."""


class LedgerFencingError(SharedLeaseLostError, ProspectiveLedgerError):
    """Raised when a stale or regressive fencing generation hits the prospective ledger boundary."""


LeaseLostError = LedgerFencingError
StaleFencingGenerationError = LedgerFencingError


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


def _normalize_ledger_namespace(namespace: Optional[str]) -> str:
    if namespace is None:
        return "default"
    ns = str(namespace).strip()
    if not ns or ns.lower() == "default":
        return "default"
    return ns


def _is_same_or_subpath(child: Path, parent: Path) -> bool:
    try:
        c_res = child.resolve()
        p_res = parent.resolve()
        return c_res == p_res or p_res in c_res.parents
    except Exception:
        return False


def _coerce_ed25519_public_key(raw_key: Any, *, key_id: str = "") -> Any:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    if isinstance(raw_key, ed25519.Ed25519PublicKey):
        return raw_key
    if isinstance(raw_key, ed25519.Ed25519PrivateKey):
        return raw_key.public_key()
    if isinstance(raw_key, Mapping):
        for fk in (
            "public_key_pem",
            "ed25519_public_key_pem",
            "pem",
            "public_key_hex",
            "ed25519_public_key_hex",
            "public_key_b64",
            "public_key",
        ):
            if raw_key.get(fk):
                return _coerce_ed25519_public_key(raw_key[fk], key_id=key_id)
        raise IntegrityTamperError(f"invalid_verification_public_key_mapping:{key_id}")
    if isinstance(raw_key, (bytes, bytearray)):
        raw_b = bytes(raw_key)
        if len(raw_b) == 32:
            return ed25519.Ed25519PublicKey.from_public_bytes(raw_b)
        if raw_b.lstrip().startswith(b"-----BEGIN"):
            raw_key = raw_b.decode("utf-8", errors="replace")
        else:
            raw_key = raw_b.decode("utf-8", errors="replace")
    val = str(raw_key or "").strip()
    if not val:
        raise IntegrityTamperError(f"empty_verification_public_key:{key_id}")
    if val.startswith("-----BEGIN"):
        try:
            loaded_pub = serialization.load_pem_public_key(val.encode("utf-8"))
            if isinstance(loaded_pub, ed25519.Ed25519PublicKey):
                return loaded_pub
        except Exception:
            pass
        try:
            loaded_priv = serialization.load_pem_private_key(val.encode("utf-8"), password=None)
            if isinstance(loaded_priv, ed25519.Ed25519PrivateKey):
                return loaded_priv.public_key()
        except Exception:
            pass
        raise IntegrityTamperError(f"invalid_ed25519_pem_verification_key:{key_id}")
    clean_hex = val[len("ed25519:"):] if val.lower().startswith("ed25519:") else val
    try:
        raw_h = bytes.fromhex(clean_hex)
        if len(raw_h) == 32:
            return ed25519.Ed25519PublicKey.from_public_bytes(raw_h)
    except ValueError:
        pass
    try:
        raw_b64 = base64.b64decode(val, validate=True)
        if len(raw_b64) == 32:
            return ed25519.Ed25519PublicKey.from_public_bytes(raw_b64)
    except Exception:
        pass
    raise IntegrityTamperError(f"invalid_verification_public_key:{key_id}")


def _coerce_hmac_key_bytes(raw_key: Any, *, key_id: str = "") -> bytes:
    if isinstance(raw_key, Mapping):
        if raw_key.get("secret_hex"):
            try:
                sec = bytes.fromhex(str(raw_key["secret_hex"]).strip())
                if sec:
                    return sec
            except ValueError as exc:
                raise IntegrityTamperError(f"invalid_verification_hmac_hex:{key_id}:{exc}") from exc
        if raw_key.get("secret_b64"):
            try:
                sec = base64.b64decode(str(raw_key["secret_b64"]).strip(), validate=True)
                if sec:
                    return sec
            except Exception as exc:
                raise IntegrityTamperError(f"invalid_verification_hmac_b64:{key_id}:{exc}") from exc
        for fk in ("secret", "hmac_secret", "anchor_secret", "key"):
            if raw_key.get(fk) is not None and str(raw_key[fk]).strip():
                return str(raw_key[fk]).strip().encode("utf-8")
        raise IntegrityTamperError(f"empty_verification_hmac_key:{key_id}")
    if isinstance(raw_key, (bytes, bytearray)):
        sec = bytes(raw_key)
        if not sec:
            raise IntegrityTamperError(f"empty_verification_hmac_key:{key_id}")
        return sec
    if isinstance(raw_key, str):
        sec_str = raw_key.strip()
        if not sec_str:
            raise IntegrityTamperError(f"empty_verification_hmac_key:{key_id}")
        return sec_str.encode("utf-8")
    raise IntegrityTamperError(f"invalid_verification_hmac_key:{key_id}")


def _build_verification_keyrings(
    verification_public_keys: Optional[Mapping[str, Any]] = None,
    verification_hmac_keys: Optional[Mapping[str, Any]] = None,
) -> Tuple[Dict[str, Any], Dict[str, bytes]]:
    pub_ring: Dict[str, Any] = {}
    hmac_ring: Dict[str, bytes] = {}
    if verification_public_keys:
        for raw_kid, raw_val in verification_public_keys.items():
            kid = str(raw_kid or "").strip()
            if not kid:
                raise IntegrityTamperError("empty_key_id_in_verification_public_keys")
            pub_ring[kid] = _coerce_ed25519_public_key(raw_val, key_id=kid)
    if verification_hmac_keys:
        for raw_kid, raw_val in verification_hmac_keys.items():
            kid = str(raw_kid or "").strip()
            if not kid:
                raise IntegrityTamperError("empty_key_id_in_verification_hmac_keys")
            hmac_ring[kid] = _coerce_hmac_key_bytes(raw_val, key_id=kid)
    return pub_ring, hmac_ring


def _load_anchor_key_file(key_file: Path) -> Dict[str, Any]:
    """Load an external production anchor authority from JSON, PEM, or raw secret bytes."""
    if not key_file.is_file():
        raise IntegrityTamperError(f"anchor_key_file_missing:{key_file}")
    raw_bytes = key_file.read_bytes()
    raw_text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not raw_bytes or not raw_text:
        raise IntegrityTamperError(f"anchor_key_file_empty:{key_file}")

    def _ed25519_result(
        priv_key: Any,
        pub_key: Any,
        explicit_key_id: Optional[str] = None,
        previous_key_id: Optional[str] = None,
        key_rotated_at: Optional[str] = None,
        verification_public_keys: Optional[Mapping[str, Any]] = None,
        verification_hmac_keys: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        from cryptography.hazmat.primitives import serialization

        pub_raw = pub_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        key_id = explicit_key_id or ("ed25519:" + hashlib.sha256(pub_raw).hexdigest()[:16])
        return {
            "tier": "PROVISIONED_ED25519_ANCHOR",
            "algorithm": "Ed25519",
            "signing_key": priv_key,
            "verify_key": pub_key,
            "anchor_key_id": key_id,
            "key_id": key_id,
            "previous_key_id": previous_key_id,
            "key_rotated_at": key_rotated_at,
            "verification_public_keys": verification_public_keys,
            "verification_hmac_keys": verification_hmac_keys,
        }

    def _decode_ed25519_priv(raw_val: str) -> Any:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519

        val = str(raw_val or "").strip()
        if val.startswith("-----BEGIN"):
            loaded = serialization.load_pem_private_key(val.encode("utf-8"), password=None)
            if not isinstance(loaded, ed25519.Ed25519PrivateKey):
                raise IntegrityTamperError(f"anchor_key_file_unsupported_pem_key:{key_file}")
            return loaded
        clean_hex = val[len("ed25519:"):] if val.lower().startswith("ed25519:") else val
        try:
            raw_k = bytes.fromhex(clean_hex)
            if len(raw_k) == 64:
                raw_k = raw_k[:32]
            if len(raw_k) == 32:
                return ed25519.Ed25519PrivateKey.from_private_bytes(raw_k)
        except ValueError:
            pass
        try:
            raw_b64 = base64.b64decode(val, validate=True)
            if len(raw_b64) == 64:
                raw_b64 = raw_b64[:32]
            if len(raw_b64) == 32:
                return ed25519.Ed25519PrivateKey.from_private_bytes(raw_b64)
        except Exception:
            pass
        raise IntegrityTamperError(f"anchor_key_file_invalid_ed25519_private_key:{key_file}")

    def _decode_ed25519_pub(raw_val: str) -> Any:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519

        val = str(raw_val or "").strip()
        if val.startswith("-----BEGIN"):
            loaded = serialization.load_pem_public_key(val.encode("utf-8"))
            if not isinstance(loaded, ed25519.Ed25519PublicKey):
                raise IntegrityTamperError(f"anchor_key_file_unsupported_pem_public_key:{key_file}")
            return loaded
        clean_hex = val[len("ed25519:"):] if val.lower().startswith("ed25519:") else val
        try:
            raw_k = bytes.fromhex(clean_hex)
            if len(raw_k) == 32:
                return ed25519.Ed25519PublicKey.from_public_bytes(raw_k)
        except ValueError:
            pass
        try:
            raw_b64 = base64.b64decode(val, validate=True)
            if len(raw_b64) == 32:
                return ed25519.Ed25519PublicKey.from_public_bytes(raw_b64)
        except Exception:
            pass
        raise IntegrityTamperError(f"anchor_key_file_invalid_ed25519_public_key:{key_file}")

    if raw_text.startswith("-----BEGIN"):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519

        try:
            priv_k = serialization.load_pem_private_key(raw_bytes, password=None)
            if not isinstance(priv_k, ed25519.Ed25519PrivateKey):
                raise IntegrityTamperError(f"anchor_key_file_unsupported_pem_key:{key_file}")
            return _ed25519_result(priv_k, priv_k.public_key())
        except IntegrityTamperError:
            raise
        except Exception:
            try:
                pub_k = serialization.load_pem_public_key(raw_bytes)
            except Exception as exc:
                raise IntegrityTamperError(f"anchor_key_file_invalid_pem:{key_file}:{exc}") from exc
            if not isinstance(pub_k, ed25519.Ed25519PublicKey):
                raise IntegrityTamperError(f"anchor_key_file_unsupported_pem_public_key:{key_file}")
            return _ed25519_result(None, pub_k)

    if raw_text.startswith("{"):
        try:
            obj = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise IntegrityTamperError(f"anchor_key_file_invalid_json:{key_file}:{exc}") from exc
        if not isinstance(obj, dict):
            raise IntegrityTamperError(f"anchor_key_file_invalid_json:{key_file}:not_an_object")

        anchor_key_id = str(obj.get("anchor_key_id") or obj.get("key_id") or "").strip() or None
        previous_key_id = str(obj.get("previous_key_id") or "").strip() or None
        key_rotated_at = str(obj.get("key_rotated_at") or "").strip() or None
        file_pub_keys = (
            obj.get("verification_public_keys")
            if isinstance(obj.get("verification_public_keys"), Mapping)
            else None
        )
        file_hmac_keys = (
            obj.get("verification_hmac_keys")
            if isinstance(obj.get("verification_hmac_keys"), Mapping)
            else None
        )
        alg_hint = str(obj.get("algorithm") or obj.get("key_type") or obj.get("type") or "").strip().lower()

        priv_field = None
        for fk in ("private_key_pem", "ed25519_private_key_pem", "pem", "private_key_hex", "ed25519_private_key_hex", "private_key_b64", "ed25519_private_key_b64", "seed_hex"):
            if obj.get(fk):
                priv_field = str(obj[fk])
                break
        if priv_field is None and "ed25519" in alg_hint:
            for fk in ("private_key", "key", "secret"):
                if obj.get(fk):
                    priv_field = str(obj[fk])
                    break

        pub_field = None
        for fk in ("public_key_pem", "ed25519_public_key_pem", "public_key_hex", "ed25519_public_key_hex", "public_key_b64", "public_key"):
            if obj.get(fk):
                pub_field = str(obj[fk])
                break

        if priv_field is not None:
            priv_k = _decode_ed25519_priv(priv_field)
            pub_k = _decode_ed25519_pub(pub_field) if pub_field is not None else priv_k.public_key()
            return _ed25519_result(
                priv_k,
                pub_k,
                explicit_key_id=anchor_key_id,
                previous_key_id=previous_key_id,
                key_rotated_at=key_rotated_at,
                verification_public_keys=file_pub_keys,
                verification_hmac_keys=file_hmac_keys,
            )
        if pub_field is not None and ("ed25519" in alg_hint or "ed25519" in str(anchor_key_id or "").lower() or any(k.startswith("ed25519_") for k in obj)):
            pub_k = _decode_ed25519_pub(pub_field)
            return _ed25519_result(
                None,
                pub_k,
                explicit_key_id=anchor_key_id,
                previous_key_id=previous_key_id,
                key_rotated_at=key_rotated_at,
                verification_public_keys=file_pub_keys,
                verification_hmac_keys=file_hmac_keys,
            )

        secret_bytes: Optional[bytes] = None
        if obj.get("secret_hex"):
            try:
                secret_bytes = bytes.fromhex(str(obj["secret_hex"]).strip())
            except ValueError as exc:
                raise IntegrityTamperError(f"anchor_key_file_invalid_secret_hex:{key_file}:{exc}") from exc
        elif obj.get("secret_b64"):
            try:
                secret_bytes = base64.b64decode(str(obj["secret_b64"]).strip(), validate=True)
            except Exception as exc:
                raise IntegrityTamperError(f"anchor_key_file_invalid_secret_b64:{key_file}:{exc}") from exc
        else:
            for fk in ("secret", "hmac_secret", "anchor_secret", "key"):
                if obj.get(fk) is not None and str(obj[fk]).strip():
                    secret_bytes = str(obj[fk]).strip().encode("utf-8")
                    break
        if secret_bytes:
            return {
                "tier": "PROVISIONED_HMAC_ANCHOR_SECRET",
                "algorithm": "HMAC-SHA256",
                "signing_key": secret_bytes,
                "verify_key": secret_bytes,
                "anchor_key_id": anchor_key_id,
                "key_id": anchor_key_id,
                "previous_key_id": previous_key_id,
                "key_rotated_at": key_rotated_at,
                "verification_public_keys": file_pub_keys,
                "verification_hmac_keys": file_hmac_keys,
            }
        raise IntegrityTamperError(f"anchor_key_file_unrecognized_json_key_format:{key_file}")

    secret_bytes = raw_text.encode("utf-8") if raw_text else raw_bytes
    return {
        "tier": "PROVISIONED_HMAC_ANCHOR_SECRET",
        "algorithm": "HMAC-SHA256",
        "signing_key": secret_bytes,
        "verify_key": secret_bytes,
        "anchor_key_id": None,
        "key_id": None,
        "previous_key_id": None,
        "key_rotated_at": None,
        "verification_public_keys": None,
        "verification_hmac_keys": None,
    }


def _resolve_anchor_authority(*, require_production_anchor: bool) -> Dict[str, Any]:
    env_key_id = (os.getenv("AGRIBRAIN_LEDGER_ANCHOR_KEY_ID") or "").strip() or None
    env_prev_key_id = (os.getenv("AGRIBRAIN_LEDGER_ANCHOR_PREVIOUS_KEY_ID") or "").strip() or None
    env_rotated_at = (os.getenv("AGRIBRAIN_LEDGER_ANCHOR_KEY_ROTATED_AT") or "").strip() or None

    key_file_raw = (os.getenv("AGRIBRAIN_LEDGER_ANCHOR_KEY_FILE") or "").strip()
    if key_file_raw:
        loaded = _load_anchor_key_file(Path(key_file_raw))
        if not loaded.get("anchor_key_id") and env_key_id:
            loaded["anchor_key_id"] = env_key_id
            loaded["key_id"] = env_key_id
        if not loaded.get("key_id"):
            loaded["key_id"] = loaded.get("anchor_key_id")
        if not loaded.get("previous_key_id") and env_prev_key_id:
            loaded["previous_key_id"] = env_prev_key_id
        if not loaded.get("key_rotated_at") and env_rotated_at:
            loaded["key_rotated_at"] = env_rotated_at
        return loaded
    provisioned = (
        os.getenv("AGRIBRAIN_LEDGER_ANCHOR_SECRET")
        or os.getenv("AGRIBRAIN_CALIBRATION_TRUST_SECRET")
        or ""
    ).strip()
    if provisioned:
        sec_bytes = provisioned.encode("utf-8")
        return {
            "tier": "PROVISIONED_HMAC_ANCHOR_SECRET",
            "algorithm": "HMAC-SHA256",
            "signing_key": sec_bytes,
            "verify_key": sec_bytes,
            "anchor_key_id": env_key_id,
            "key_id": env_key_id,
            "previous_key_id": env_prev_key_id,
            "key_rotated_at": env_rotated_at,
        }
    if require_production_anchor or _is_production_env():
        return {
            "tier": "PRODUCTION_ANCHOR_SECRET_MISSING",
            "algorithm": None,
            "signing_key": None,
            "verify_key": None,
            "anchor_key_id": None,
            "key_id": None,
            "previous_key_id": None,
            "key_rotated_at": None,
        }
    dev_bytes = _DEV_ANCHOR_SECRET.encode("utf-8")
    return {
        "tier": "DEV_EPHEMERAL_ANCHOR_NONPROD",
        "algorithm": "HMAC-SHA256",
        "signing_key": dev_bytes,
        "verify_key": dev_bytes,
        "anchor_key_id": env_key_id,
        "key_id": env_key_id,
        "previous_key_id": env_prev_key_id,
        "key_rotated_at": env_rotated_at,
    }


def _resolve_anchor_signing_key(*, require_production_anchor: bool) -> Tuple[Optional[Any], str]:
    auth = _resolve_anchor_authority(require_production_anchor=require_production_anchor)
    key = auth.get("signing_key") if auth.get("signing_key") is not None else auth.get("verify_key")
    return key, str(auth["tier"])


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

        CREATE TABLE IF NOT EXISTS scope_fencing_watermarks (
            scope_key TEXT PRIMARY KEY,
            min_generation INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )


def _expected_ledger_scope_hash(scope: "_ResolvedScope") -> Optional[str]:
    t_id = str(scope.tenant_id or "").strip()
    f_id = str(scope.farm_id or "").strip()
    p_id = str(scope.plot_id or "").strip()
    g_hash = str(scope.geometry_hash or "").strip()
    ns = str(scope.namespace or "default").strip() or "default"
    if (
        not is_placeholder_identifier(t_id)
        and not is_placeholder_identifier(f_id)
        and not is_placeholder_identifier(p_id)
        and not is_placeholder_identifier(g_hash)
    ):
        try:
            return compute_domain_scope_hash(t_id, f_id, p_id, g_hash, ns)
        except ValueError:
            return None
    return None


def _validate_ledger_fencing(
    scope: "_ResolvedScope",
    fencing_guard: Optional[Any],
    fencing_generation: Optional[int],
) -> Optional[int]:
    try:
        return resolve_and_validate_fencing_generation(
            fencing_guard=fencing_guard,
            fencing_generation=fencing_generation,
            require_generation=False,
            expected_scope_hash=_expected_ledger_scope_hash(scope),
        )
    except SharedLeaseLostError as exc:
        if type(exc) is SharedLeaseLostError:
            raise LedgerFencingError(str(exc)) from exc
        raise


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
    namespace: str = "default"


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
    fencing_generation: Optional[int] = None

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
        external_anchor_mirror_root: Optional[Path] = None,
        require_worldline_proof: bool = False,
        require_production_anchor: Optional[bool] = None,
        enforce_server_issuance_clock: bool = False,
        verification_public_keys: Optional[Mapping[str, Any]] = None,
        verification_hmac_keys: Optional[Mapping[str, Any]] = None,
        key_id: Optional[str] = None,
        previous_key_id: Optional[str] = None,
        key_rotated_at: Optional[str] = None,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.anchor_root = Path(anchor_root) if anchor_root is not None else (self.root_dir.parent / "prospective_ledger_anchors")
        raw_mirror = (
            external_anchor_mirror_root
            if external_anchor_mirror_root is not None
            else ((os.getenv("ASMAE_EXTERNAL_ANCHOR_MIRROR_DIR") or "").strip() or None)
        )
        self.external_anchor_mirror_root: Optional[Path] = Path(raw_mirror) if raw_mirror is not None else None
        if self.external_anchor_mirror_root is not None and (
            _is_same_or_subpath(self.external_anchor_mirror_root, self.root_dir)
            or _is_same_or_subpath(self.external_anchor_mirror_root, self.anchor_root)
        ):
            raise ProspectiveLedgerError(
                f"external_anchor_mirror_root_must_be_outside_ledger_and_anchor_roots:{self.external_anchor_mirror_root}"
            )
        self.require_worldline_proof = bool(require_worldline_proof)
        self.require_production_anchor = (
            _is_production_env() if require_production_anchor is None else bool(require_production_anchor)
        )
        self.enforce_server_issuance_clock = bool(enforce_server_issuance_clock)
        self.verification_public_keys, self.verification_hmac_keys = _build_verification_keyrings(
            verification_public_keys, verification_hmac_keys,
        )
        self._key_id_override: Optional[str] = str(key_id or "").strip() or None
        self._previous_key_id_override: Optional[str] = str(previous_key_id or "").strip() or None
        self._key_rotated_at_override: Optional[str] = str(key_rotated_at or "").strip() or None
        self._last_recovery_events: List[Dict[str, Any]] = []

    def _canonical_rel_scope(
        self,
        *,
        tenant_id: str,
        farm_id: str,
        plot_id: str,
        geometry_hash: str,
        namespace: str = "default",
    ) -> Path:
        base = (
            Path(collision_safe_scope_token("t", tenant_id))
            / collision_safe_scope_token("f", farm_id)
            / collision_safe_scope_token("p", plot_id)
            / collision_safe_scope_token("g", geometry_hash)
        )
        ns_norm = _normalize_ledger_namespace(namespace)
        if ns_norm != "default":
            return base / collision_safe_scope_token("ns", ns_norm)
        return base

    def _watermark_scope_key(self, scope: _ResolvedScope) -> str:
        try:
            return scope.scope_dir.relative_to(self.root_dir).as_posix()
        except ValueError:
            return str(scope.scope_dir)

    def _enforce_and_advance_fencing_watermark_unlocked(
        self,
        conn: sqlite3.Connection,
        *,
        scope: _ResolvedScope,
        fencing_generation: Optional[int],
        now_iso: Optional[str] = None,
    ) -> Optional[int]:
        """Enforce and monotonically advance per-scope fencing watermark inside BEGIN IMMEDIATE."""
        scope_key = self._watermark_scope_key(scope)
        row = conn.execute(
            "SELECT min_generation FROM scope_fencing_watermarks WHERE scope_key = ? LIMIT 1",
            (scope_key,),
        ).fetchone()
        min_gen = int(row["min_generation"]) if row is not None else 0
        if fencing_generation is None:
            if row is not None and min_gen > 0:
                raise LedgerFencingError(
                    f"unfenced_write_blocked_at_write_boundary:min_generation={min_gen}"
                )
            return None
        gen_int = int(fencing_generation)
        if row is not None and gen_int < min_gen:
            raise LedgerFencingError(
                f"stale_fencing_generation_blocked_at_write_boundary:{gen_int}<{min_gen}"
            )
        if row is None or gen_int > min_gen:
            ts_iso = now_iso or datetime.now(timezone.utc).isoformat()
            conn.execute(
                """
                INSERT INTO scope_fencing_watermarks (scope_key, min_generation, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    min_generation = MAX(scope_fencing_watermarks.min_generation, excluded.min_generation),
                    updated_at = excluded.updated_at
                """,
                (scope_key, gen_int, ts_iso),
            )
            return gen_int
        return min_gen

    def advance_fencing_watermark(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        namespace: str = "default",
        fencing_generation: int,
        require_complete_scope: bool = False,
    ) -> int:
        """Atomically and monotonically advance the durable SQLite WAL fencing generation watermark."""
        if isinstance(fencing_generation, bool):
            raise ProspectiveLedgerError(f"invalid_fencing_generation_type:{fencing_generation!r}")
        gen_int = int(fencing_generation)
        if gen_int < 0:
            raise ProspectiveLedgerError(f"invalid_negative_fencing_generation:{gen_int}")
        scope = self._resolve_scope(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            namespace=namespace,
            require_complete_scope=bool(require_complete_scope),
            allow_legacy_readonly=False,
        )
        scope_key = self._watermark_scope_key(scope)
        now_iso = datetime.now(timezone.utc).isoformat()
        with _LedgerProcessLock(self._lock_path(scope)):
            with contextlib.closing(_open_sqlite(self._sqlite_path(scope))) as conn:
                _ensure_sqlite_schema(conn)
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    row = conn.execute(
                        "SELECT min_generation FROM scope_fencing_watermarks WHERE scope_key = ? LIMIT 1",
                        (scope_key,),
                    ).fetchone()
                    if row is not None:
                        cur_min = int(row["min_generation"])
                        if gen_int < cur_min:
                            raise LedgerFencingError(
                                f"stale_fencing_generation_blocked_at_write_boundary:{gen_int}<{cur_min}"
                            )
                    eff_min = gen_int
                    conn.execute(
                        """
                        INSERT INTO scope_fencing_watermarks (scope_key, min_generation, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(scope_key) DO UPDATE SET
                            min_generation = MAX(scope_fencing_watermarks.min_generation, excluded.min_generation),
                            updated_at = excluded.updated_at
                        """,
                        (scope_key, eff_min, now_iso),
                    )
                    conn.commit()
                    return eff_min
                except BaseException:
                    conn.rollback()
                    raise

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
        namespace: str = "default",
        require_complete_scope: bool = False,
        allow_legacy_readonly: bool = True,
    ) -> _ResolvedScope:
        t_str = str(tenant_id or "").strip()
        p_str = str(plot_id or "").strip()
        if not t_str or not p_str:
            raise ProspectiveLedgerError("tenant_id and plot_id are required for prospective ledger scope")

        f_str = str(farm_id).strip() if farm_id is not None and str(farm_id).strip() else None
        g_str = str(geometry_hash).strip() if geometry_hash is not None and str(geometry_hash).strip() else None
        ns_norm = _normalize_ledger_namespace(namespace)

        if require_complete_scope and (
            not f_str or not g_str or f_str == "__unscoped__" or g_str == "__unscoped__"
        ):
            raise ProspectiveLedgerError(
                f"complete_4part_scope_required:tenant_id={t_str},farm_id={f_str},plot_id={p_str},geometry_hash={g_str},namespace={ns_norm}"
            )

        leg_dir = self.root_dir / _legacy_safe_part(t_str, "default") / _legacy_safe_part(p_str, "plot")
        leg_anchor = self.anchor_root / _legacy_safe_part(t_str, "default") / _legacy_safe_part(p_str, "plot") / "ledger_head_anchor.json"

        if f_str and g_str:
            rel = self._canonical_rel_scope(
                tenant_id=t_str, farm_id=f_str, plot_id=p_str, geometry_hash=g_str, namespace=ns_norm,
            )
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
                    namespace=ns_norm,
                )
            if (
                allow_legacy_readonly
                and ns_norm == "default"
                and self._legacy_matches_scope(leg_dir, farm_id=f_str, geometry_hash=g_str)
            ):
                return _ResolvedScope(
                    scope_dir=leg_dir,
                    anchor_path=leg_anchor,
                    is_legacy=True,
                    tenant_id=t_str,
                    farm_id=f_str,
                    plot_id=p_str,
                    geometry_hash=g_str,
                    namespace="default",
                )
            return _ResolvedScope(
                scope_dir=v3_dir,
                anchor_path=self.anchor_root / rel / "ledger_head_anchor.json",
                is_legacy=False,
                tenant_id=t_str,
                farm_id=f_str,
                plot_id=p_str,
                geometry_hash=g_str,
                namespace=ns_norm,
            )

        t_dir = self.root_dir / collision_safe_scope_token("t", t_str)
        p_tok = collision_safe_scope_token("p", p_str)
        f_tok = collision_safe_scope_token("f", f_str) if f_str else None
        g_tok = collision_safe_scope_token("g", g_str) if g_str else None
        ns_tok = collision_safe_scope_token("ns", ns_norm) if ns_norm != "default" else None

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
                    target_dir = (g_dir / ns_tok) if ns_tok is not None else g_dir
                    if target_dir.is_dir() and (
                        (target_dir / "ledger.sqlite3").is_file()
                        or (target_dir / "issuances.jsonl").is_file()
                    ):
                        matches.append(target_dir)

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
                namespace=ns_norm,
            )
        if len(matches) > 1:
            raise ProspectiveLedgerError(
                f"ambiguous_ledger_scope_multiple_partitions:tenant_id={t_str},plot_id={p_str},namespace={ns_norm},partitions={len(matches)}"
            )

        if (
            allow_legacy_readonly
            and ns_norm == "default"
            and self._legacy_matches_scope(leg_dir, farm_id=f_str, geometry_hash=g_str)
        ):
            return _ResolvedScope(
                scope_dir=leg_dir,
                anchor_path=leg_anchor,
                is_legacy=True,
                tenant_id=t_str,
                farm_id=f_str,
                plot_id=p_str,
                geometry_hash=g_str,
                namespace="default",
            )

        empty_rel = self._canonical_rel_scope(
            tenant_id=t_str,
            farm_id=f_str or "__unscoped__",
            plot_id=p_str,
            geometry_hash=g_str or "__unscoped__",
            namespace=ns_norm,
        )
        return _ResolvedScope(
            scope_dir=self.root_dir / empty_rel,
            anchor_path=self.anchor_root / empty_rel / "ledger_head_anchor.json",
            is_legacy=False,
            tenant_id=t_str,
            farm_id=f_str,
            plot_id=p_str,
            geometry_hash=g_str,
            namespace=ns_norm,
        )

    def _scope_dir(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        namespace: str = "default",
    ) -> Path:
        return self._resolve_scope(
            plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geometry_hash, namespace=namespace,
        ).scope_dir

    def _anchor_path(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        namespace: str = "default",
    ) -> Path:
        return self._resolve_scope(
            plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geometry_hash, namespace=namespace,
        ).anchor_path

    def _anchor_receipts_path(self, scope: _ResolvedScope) -> Path:
        return scope.anchor_path.parent / "anchor_receipts.jsonl"

    def _mirror_scope_dir(self, scope: _ResolvedScope) -> Optional[Path]:
        if self.external_anchor_mirror_root is None:
            return None
        try:
            rel = scope.scope_dir.relative_to(self.root_dir)
        except ValueError:
            return None
        return self.external_anchor_mirror_root / rel

    def _mirror_anchor_path(self, scope: _ResolvedScope) -> Optional[Path]:
        base = self._mirror_scope_dir(scope)
        return (base / "ledger_head_anchor.json") if base is not None else None

    def _mirror_receipts_path(self, scope: _ResolvedScope) -> Optional[Path]:
        base = self._mirror_scope_dir(scope)
        return (base / "anchor_receipts.jsonl") if base is not None else None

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
        namespace: str = "default",
    ) -> Path:
        sc = scope or self._resolve_scope(
            plot_id=str(plot_id or ""),
            tenant_id=str(tenant_id or ""),
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            namespace=namespace,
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
        namespace: str = "default",
    ) -> Path:
        sc = scope or self._resolve_scope(
            plot_id=str(plot_id or ""),
            tenant_id=str(tenant_id or ""),
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            namespace=namespace,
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
        namespace: str = "default",
    ) -> Path:
        sc = scope or self._resolve_scope(
            plot_id=str(plot_id or ""),
            tenant_id=str(tenant_id or ""),
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            namespace=namespace,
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
        auth = _resolve_anchor_authority(require_production_anchor=self.require_production_anchor)
        key = auth.get("signing_key")
        tier = str(auth["tier"])
        if key is None or auth.get("algorithm") != "HMAC-SHA256":
            return None, tier
        digest = hmac.new(key, _canonical_json(anchor_body).encode("utf-8"), hashlib.sha256).hexdigest()
        return digest, tier

    def _resolve_existing_issuance_anchor_tier(self, scope: _ResolvedScope) -> Optional[str]:
        receipts_path = self._anchor_receipts_path(scope)
        if receipts_path.is_file():
            for raw_line in receipts_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise IntegrityTamperError(f"Corrupt anchor_receipts.jsonl record: {exc}") from exc
                if not isinstance(rec, dict):
                    raise IntegrityTamperError("Non-object record in anchor_receipts.jsonl")
                tier = rec.get("anchored_at_issuance_tier") or rec.get("anchor_authority_tier")
                if tier:
                    return str(tier)
                break
        if scope.anchor_path.is_file():
            try:
                anchor = json.loads(scope.anchor_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise IntegrityTamperError(f"Corrupt external ledger anchor: {exc}") from exc
            if isinstance(anchor, dict):
                tier = anchor.get("anchored_at_issuance_tier") or anchor.get("anchor_authority_tier")
                if tier:
                    return str(tier)
        return None

    def _effective_verification_keyrings(
        self,
        *,
        auth: Mapping[str, Any],
        verification_public_keys: Optional[Mapping[str, Any]] = None,
        verification_hmac_keys: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, bytes]]:
        pub_ring: Dict[str, Any] = dict(self.verification_public_keys)
        hmac_ring: Dict[str, bytes] = dict(self.verification_hmac_keys)

        file_pubs, file_hmacs = _build_verification_keyrings(
            auth.get("verification_public_keys"),
            auth.get("verification_hmac_keys"),
        )
        pub_ring.update(file_pubs)
        hmac_ring.update(file_hmacs)

        active_key_id = self._key_id_override or auth.get("key_id") or auth.get("anchor_key_id")
        active_tier = str(auth.get("tier") or "")
        active_verify_key = auth.get("verify_key")
        if active_key_id:
            kid_clean = str(active_key_id).strip()
            if active_tier == "PROVISIONED_ED25519_ANCHOR" and active_verify_key is not None:
                pub_ring.setdefault(kid_clean, active_verify_key)
            elif active_tier in {"PROVISIONED_HMAC_ANCHOR_SECRET", "DEV_EPHEMERAL_ANCHOR_NONPROD"} and isinstance(
                active_verify_key, (bytes, bytearray)
            ):
                hmac_ring.setdefault(kid_clean, bytes(active_verify_key))

        call_pubs, call_hmacs = _build_verification_keyrings(
            verification_public_keys,
            verification_hmac_keys,
        )
        pub_ring.update(call_pubs)
        hmac_ring.update(call_hmacs)
        return pub_ring, hmac_ring

    def _verify_anchor_payload_signature(
        self,
        anchor: Mapping[str, Any],
        *,
        signing_tier: str,
        signing_body: Mapping[str, Any],
        verification_public_keys: Optional[Mapping[str, Any]] = None,
        verification_hmac_keys: Optional[Mapping[str, Any]] = None,
    ) -> None:
        canon_bytes = _canonical_json(signing_body).encode("utf-8")
        auth = _resolve_anchor_authority(require_production_anchor=False)
        pub_ring, hmac_ring = self._effective_verification_keyrings(
            auth=auth,
            verification_public_keys=verification_public_keys,
            verification_hmac_keys=verification_hmac_keys,
        )
        claimed_key_id = str(anchor.get("key_id") or anchor.get("anchor_key_id") or "").strip() or None

        if signing_tier == "DEV_EPHEMERAL_ANCHOR_NONPROD":
            stored_hmac = anchor.get("hmac_sha256")
            if not stored_hmac:
                raise IntegrityTamperError("External ledger anchor missing dev HMAC signature")
            if claimed_key_id is not None:
                if claimed_key_id in hmac_ring:
                    verify_key = hmac_ring[claimed_key_id]
                elif (
                    auth.get("tier") == "DEV_EPHEMERAL_ANCHOR_NONPROD"
                    and (self._key_id_override or auth.get("key_id") or auth.get("anchor_key_id")) == claimed_key_id
                ):
                    verify_key = _DEV_ANCHOR_SECRET.encode("utf-8")
                else:
                    raise IntegrityTamperError(f"External ledger anchor unknown key_id: {claimed_key_id}")
            else:
                verify_key = _DEV_ANCHOR_SECRET.encode("utf-8")
            expected = hmac.new(verify_key, canon_bytes, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(str(stored_hmac), expected):
                raise IntegrityTamperError("External ledger anchor HMAC verification failed")
            return

        if signing_tier == "PROVISIONED_HMAC_ANCHOR_SECRET":
            stored_hmac = anchor.get("hmac_sha256")
            if not stored_hmac:
                raise IntegrityTamperError("External ledger anchor missing provisioned HMAC signature")
            verify_key_bytes: Optional[bytes] = None
            if claimed_key_id is not None:
                verify_key_bytes = hmac_ring.get(claimed_key_id)
                if verify_key_bytes is None:
                    raise IntegrityTamperError(f"External ledger anchor unknown HMAC key_id: {claimed_key_id}")
            else:
                raw_vk = auth.get("verify_key")
                if auth.get("tier") == "PROVISIONED_HMAC_ANCHOR_SECRET" and isinstance(raw_vk, (bytes, bytearray)):
                    verify_key_bytes = bytes(raw_vk)
                else:
                    raise IntegrityTamperError("External ledger anchor HMAC verification key missing or mismatched")
            expected = hmac.new(verify_key_bytes, canon_bytes, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(str(stored_hmac), expected):
                raise IntegrityTamperError("External ledger anchor HMAC verification failed")
            return

        if signing_tier == "PROVISIONED_ED25519_ANCHOR":
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives import serialization

            stored_sig = str(anchor.get("ed25519_signature") or "").strip()
            if not stored_sig:
                raise IntegrityTamperError("External ledger anchor missing Ed25519 signature")
            sig_hex = stored_sig[len("ed25519:"):] if stored_sig.lower().startswith("ed25519:") else stored_sig
            try:
                sig_bytes = bytes.fromhex(sig_hex)
            except ValueError as exc:
                raise IntegrityTamperError(f"External ledger anchor malformed Ed25519 signature: {exc}") from exc

            verify_key_ed: Any = None
            if claimed_key_id is not None:
                verify_key_ed = pub_ring.get(claimed_key_id)
                if verify_key_ed is None:
                    raise IntegrityTamperError(f"External ledger anchor unknown Ed25519 key_id: {claimed_key_id}")
            else:
                if auth.get("tier") == "PROVISIONED_ED25519_ANCHOR" and auth.get("verify_key") is not None:
                    verify_key_ed = auth.get("verify_key")
                else:
                    raise IntegrityTamperError("External ledger anchor Ed25519 verification key missing or mismatched")

            expected_pub_hex = verify_key_ed.public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            ).hex()
            stored_pub_hex = str(anchor.get("ed25519_public_key_hex") or "").strip().lower()
            if stored_pub_hex and stored_pub_hex != expected_pub_hex:
                raise IntegrityTamperError("External ledger anchor Ed25519 public key mismatch")
            try:
                verify_key_ed.verify(sig_bytes, canon_bytes)
            except InvalidSignature as exc:
                raise IntegrityTamperError("External ledger anchor Ed25519 signature verification failed") from exc
            return

        raise IntegrityTamperError(f"Unknown external ledger anchor signing tier: {signing_tier}")

    def _write_external_anchor(
        self,
        *,
        scope: _ResolvedScope,
        issuance_count: int,
        issuance_head_sha256: Optional[str],
        score_count: int,
        score_head_sha256: Optional[str],
    ) -> None:
        auth = _resolve_anchor_authority(require_production_anchor=self.require_production_anchor)
        signing_key = auth.get("signing_key")
        current_tier = str(auth["tier"])
        if self.require_production_anchor and (signing_key is None or current_tier not in _PRODUCTION_ANCHOR_TIERS):
            raise IntegrityTamperError("production_ledger_anchor_secret_missing")
        if signing_key is None:
            raise IntegrityTamperError("ledger_anchor_signing_key_missing")

        prior_issuance_tier = self._resolve_existing_issuance_anchor_tier(scope)
        anchored_at_issuance_tier = prior_issuance_tier or current_tier
        effective_authority_tier = (
            "DEV_EPHEMERAL_ANCHOR_NONPROD"
            if anchored_at_issuance_tier == "DEV_EPHEMERAL_ANCHOR_NONPROD"
            else current_tier
        )

        receipts_path = self._anchor_receipts_path(scope)
        receipts_path.parent.mkdir(parents=True, exist_ok=True)
        existing_receipts = self._read_jsonl(receipts_path)
        prev_receipt_sha = (
            str(existing_receipts[-1].get("receipt_sha256") or self.GENESIS_HASH)
            if existing_receipts
            else self.GENESIS_HASH
        )
        if existing_receipts:
            last_r = existing_receipts[-1]
            prev_anchor_hash = str(last_r.get("anchor_hash") or "").strip()
            if not prev_anchor_hash:
                prev_anchor_doc = {
                    k: v
                    for k, v in last_r.items()
                    if k not in ("receipt_seq", "prev_receipt_sha256", "receipt_sha256")
                }
                prev_anchor_hash = _sha256_payload(prev_anchor_doc)
        else:
            prev_anchor_hash = self.GENESIS_HASH
        anchor_seq = len(existing_receipts) + 1

        mirror_anchor_path = self._mirror_anchor_path(scope)
        mirror_receipts_path = self._mirror_receipts_path(scope)
        if mirror_receipts_path is not None and mirror_receipts_path.is_file():
            mirror_existing = self._read_jsonl(mirror_receipts_path)
            if len(mirror_existing) != len(existing_receipts) or (
                existing_receipts
                and str(mirror_existing[-1].get("receipt_sha256") or "") != prev_receipt_sha
            ):
                raise IntegrityTamperError(
                    "External anchor mirror chain divergence detected prior to anchor write"
                )

        eff_key_id = self._key_id_override or auth.get("key_id") or auth.get("anchor_key_id")
        eff_prev_key_id = self._previous_key_id_override or auth.get("previous_key_id")
        eff_key_rotated_at = self._key_rotated_at_override or auth.get("key_rotated_at")

        body: Dict[str, Any] = {
            "anchor_schema_version": "asmae_prospective_anchor_v3",
            "plot_id": scope.plot_id,
            "tenant_id": scope.tenant_id,
            "farm_id": scope.farm_id,
            "geometry_hash": scope.geometry_hash,
            "namespace": scope.namespace,
            "anchor_seq": anchor_seq,
            "prev_anchor_hash": prev_anchor_hash,
            "issuance_count": int(issuance_count),
            "issuance_head_sha256": issuance_head_sha256,
            "score_count": int(score_count),
            "score_head_sha256": score_head_sha256,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "anchored_at_issuance_tier": anchored_at_issuance_tier,
            "anchor_authority_tier": effective_authority_tier,
            "anchor_signing_tier": current_tier,
            "anchor_key_id": eff_key_id,
            "key_id": eff_key_id,
            "previous_key_id": eff_prev_key_id,
            "key_rotated_at": eff_key_rotated_at,
            "signature_algorithm": auth.get("algorithm"),
        }

        if current_tier == "PROVISIONED_ED25519_ANCHOR":
            from cryptography.hazmat.primitives import serialization

            pub_raw = signing_key.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
            body["ed25519_public_key_hex"] = pub_raw.hex()
            sig_bytes = signing_key.sign(_canonical_json(body).encode("utf-8"))
            signed_payload = {
                **body,
                "ed25519_signature": "ed25519:" + sig_bytes.hex(),
                "hmac_sha256": None,
            }
        else:
            digest = hmac.new(
                bytes(signing_key),
                _canonical_json(body).encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            signed_payload = {
                **body,
                "hmac_sha256": digest,
                "ed25519_signature": None,
            }

        anchor_hash = _sha256_payload(signed_payload)
        payload = {**signed_payload, "anchor_hash": anchor_hash}

        anchor_json_text = json.dumps(payload, sort_keys=True, indent=2)
        _atomic_write_text(scope.anchor_path, anchor_json_text)

        receipt_body = {
            **payload,
            "receipt_seq": anchor_seq,
            "prev_receipt_sha256": prev_receipt_sha,
        }
        receipt_sha = _sha256_payload(receipt_body)
        receipt_row = {**receipt_body, "receipt_sha256": receipt_sha}
        canon_receipt_line = _canonical_json(receipt_row) + "\n"
        with receipts_path.open("a", encoding="utf-8") as fh:
            fh.write(canon_receipt_line)
            fh.flush()
            os.fsync(fh.fileno())

        if mirror_anchor_path is not None and mirror_receipts_path is not None:
            _atomic_write_text(mirror_anchor_path, anchor_json_text)
            mirror_receipts_path.parent.mkdir(parents=True, exist_ok=True)
            with mirror_receipts_path.open("a", encoding="utf-8") as mfh:
                mfh.write(canon_receipt_line)
                mfh.flush()
                os.fsync(mfh.fileno())

    def _verify_single_anchor_and_receipts(
        self,
        *,
        anchor_path: Path,
        receipts_path: Path,
        issuance_count: int,
        issuance_head_sha256: Optional[str],
        score_count: int,
        score_head_sha256: Optional[str],
        verification_public_keys: Optional[Mapping[str, Any]] = None,
        verification_hmac_keys: Optional[Mapping[str, Any]] = None,
        label: str = "primary",
    ) -> Dict[str, Any]:
        try:
            anchor = json.loads(anchor_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise IntegrityTamperError(f"Corrupt {label} external ledger anchor: {exc}") from exc
        if not isinstance(anchor, dict):
            raise IntegrityTamperError(f"{label.capitalize()} external ledger anchor is not a JSON object")

        is_v3_anchor = "anchor_signing_tier" in anchor
        if is_v3_anchor:
            signing_tier = str(anchor.get("anchor_signing_tier") or "").strip()
            anchored_at_issuance_tier = str(anchor.get("anchored_at_issuance_tier") or "").strip()
            effective_authority_tier = str(anchor.get("anchor_authority_tier") or "").strip()
            if (
                anchored_at_issuance_tier == "DEV_EPHEMERAL_ANCHOR_NONPROD"
                and effective_authority_tier != "DEV_EPHEMERAL_ANCHOR_NONPROD"
            ):
                raise IntegrityTamperError(
                    "External ledger anchor issuance tier tampered: DEV_EPHEMERAL_ANCHOR_NONPROD cannot be elevated"
                )
            if "anchor_hash" in anchor:
                signed_payload = {k: v for k, v in anchor.items() if k != "anchor_hash"}
                expected_anchor_hash = _sha256_payload(signed_payload)
                if str(anchor.get("anchor_hash") or "") != expected_anchor_hash:
                    raise IntegrityTamperError(f"{label.capitalize()} external ledger anchor anchor_hash tampered")
            signing_body = {
                k: v for k, v in anchor.items() if k not in ("hmac_sha256", "ed25519_signature", "anchor_hash")
            }
        else:
            effective_authority_tier = str(anchor.get("anchor_authority_tier") or "DEV_EPHEMERAL_ANCHOR_NONPROD")
            anchored_at_issuance_tier = str(anchor.get("anchored_at_issuance_tier") or effective_authority_tier)
            signing_tier = effective_authority_tier
            signing_body = {
                k: v
                for k, v in anchor.items()
                if k not in ("hmac_sha256", "ed25519_signature", "anchor_authority_tier")
            }

        self._verify_anchor_payload_signature(
            anchor,
            signing_tier=signing_tier,
            signing_body=signing_body,
            verification_public_keys=verification_public_keys,
            verification_hmac_keys=verification_hmac_keys,
        )

        if self.require_production_anchor and (
            anchored_at_issuance_tier not in _PRODUCTION_ANCHOR_TIERS
            or effective_authority_tier not in _PRODUCTION_ANCHOR_TIERS
            or signing_tier not in _PRODUCTION_ANCHOR_TIERS
        ):
            raise IntegrityTamperError("External ledger anchor lacks production trust")

        if (
            int(anchor.get("issuance_count", -1)) != int(issuance_count)
            or anchor.get("issuance_head_sha256") != issuance_head_sha256
            or int(anchor.get("score_count", -1)) != int(score_count)
            or anchor.get("score_head_sha256") != score_head_sha256
        ):
            raise IntegrityTamperError(
                f"External ledger anchor mismatch ({label}): anchor=({anchor.get('issuance_count')}, {anchor.get('score_count')}) "
                f"vs files=({issuance_count}, {score_count})"
            )

        receipt_count = 0
        tail_receipt_sha: Optional[str] = None
        verified_key_ids: List[str] = []
        head_key_id = str(anchor.get("key_id") or anchor.get("anchor_key_id") or "").strip()
        if head_key_id:
            verified_key_ids.append(head_key_id)

        requires_receipts_file = any(k in anchor for k in ("anchor_seq", "prev_anchor_hash", "anchor_hash"))
        if requires_receipts_file and not receipts_path.is_file():
            raise IntegrityTamperError(
                f"External {label} anchor_receipts.jsonl missing while chained anchor exists"
            )

        if receipts_path.is_file():
            receipt_rows = self._read_jsonl(receipts_path)
            receipt_count = len(receipt_rows)
            if not receipt_rows:
                raise IntegrityTamperError(f"External {label} anchor_receipts.jsonl is empty while anchor exists")
            prev_r_sha = self.GENESIS_HASH
            prev_a_hash = self.GENESIS_HASH
            saw_anchor_chain = False
            first_iss_tier: Optional[str] = None
            for idx, r_row in enumerate(receipt_rows):
                if int(r_row.get("receipt_seq", -1)) != idx + 1:
                    raise IntegrityTamperError(f"Anchor receipt sequence mismatch ({label}) at index {idx}")
                if str(r_row.get("prev_receipt_sha256") or "") != prev_r_sha:
                    raise IntegrityTamperError(f"Anchor receipt chain link mismatch ({label}) at index {idx}")
                r_body = {k: v for k, v in r_row.items() if k != "receipt_sha256"}
                expected_r_sha = _sha256_payload(r_body)
                if str(r_row.get("receipt_sha256") or "") != expected_r_sha:
                    raise IntegrityTamperError(f"Anchor receipt hash tampered ({label}) at index {idx}")
                r_iss_tier = str(r_row.get("anchored_at_issuance_tier") or "")
                if first_iss_tier is None:
                    first_iss_tier = r_iss_tier
                elif r_iss_tier != first_iss_tier:
                    raise IntegrityTamperError(
                        f"Anchor receipt issuance tier mutated ({label}) at index {idx}: {first_iss_tier} -> {r_iss_tier}"
                    )
                if first_iss_tier == "DEV_EPHEMERAL_ANCHOR_NONPROD" and (
                    str(r_row.get("anchor_authority_tier") or "") != "DEV_EPHEMERAL_ANCHOR_NONPROD"
                ):
                    raise IntegrityTamperError(
                        f"Anchor receipt authority tier elevated from DEV_EPHEMERAL_ANCHOR_NONPROD ({label}) at index {idx}"
                    )

                r_anchor_doc = {
                    k: v
                    for k, v in r_row.items()
                    if k not in ("receipt_seq", "prev_receipt_sha256", "receipt_sha256")
                }
                if "prev_anchor_hash" in r_anchor_doc or "anchor_hash" in r_anchor_doc or saw_anchor_chain:
                    saw_anchor_chain = True
                    if "prev_anchor_hash" not in r_anchor_doc or "anchor_hash" not in r_anchor_doc:
                        raise IntegrityTamperError(
                            f"Anchor receipt missing prev_anchor_hash/anchor_hash chain fields ({label}) at index {idx}"
                        )
                    if str(r_anchor_doc.get("prev_anchor_hash") or "") != prev_a_hash:
                        raise IntegrityTamperError(
                            f"Anchor receipt prev_anchor_hash chain broken ({label}) at index {idx}"
                        )
                    r_signed = {k: v for k, v in r_anchor_doc.items() if k != "anchor_hash"}
                    expected_a_hash = _sha256_payload(r_signed)
                    if str(r_anchor_doc.get("anchor_hash") or "") != expected_a_hash:
                        raise IntegrityTamperError(
                            f"Anchor receipt anchor_hash tampered ({label}) at index {idx}"
                        )
                    cur_a_hash = expected_a_hash
                else:
                    cur_a_hash = _sha256_payload(r_anchor_doc)

                r_signing_tier = str(
                    r_anchor_doc.get("anchor_signing_tier")
                    or r_anchor_doc.get("anchor_authority_tier")
                    or "DEV_EPHEMERAL_ANCHOR_NONPROD"
                ).strip()
                r_signing_body = {
                    k: v
                    for k, v in r_anchor_doc.items()
                    if k not in ("hmac_sha256", "ed25519_signature", "anchor_hash")
                }
                self._verify_anchor_payload_signature(
                    r_anchor_doc,
                    signing_tier=r_signing_tier,
                    signing_body=r_signing_body,
                    verification_public_keys=verification_public_keys,
                    verification_hmac_keys=verification_hmac_keys,
                )
                r_kid = str(r_anchor_doc.get("key_id") or r_anchor_doc.get("anchor_key_id") or "").strip()
                if r_kid and r_kid not in verified_key_ids:
                    verified_key_ids.append(r_kid)

                prev_r_sha = expected_r_sha
                prev_a_hash = cur_a_hash

            if first_iss_tier and first_iss_tier != anchored_at_issuance_tier:
                raise IntegrityTamperError(
                    f"Anchor issuance tier mismatch vs anchor_receipts.jsonl ({label}): {anchored_at_issuance_tier} != {first_iss_tier}"
                )
            if "anchor_seq" in anchor and int(anchor.get("anchor_seq") or 0) != receipt_count:
                raise IntegrityTamperError(
                    f"External anchor anchor_seq mismatch ({label}): {anchor.get('anchor_seq')} != {receipt_count}"
                )
            head_r = receipt_rows[-1]
            if (
                int(head_r.get("issuance_count", -1)) != int(issuance_count)
                or head_r.get("issuance_head_sha256") != issuance_head_sha256
                or int(head_r.get("score_count", -1)) != int(score_count)
                or head_r.get("score_head_sha256") != score_head_sha256
                or str(head_r.get("hmac_sha256") or "") != str(anchor.get("hmac_sha256") or "")
                or str(head_r.get("ed25519_signature") or "") != str(anchor.get("ed25519_signature") or "")
                or str(head_r.get("anchor_hash") or "") != str(anchor.get("anchor_hash") or "")
                or str(head_r.get("prev_anchor_hash") or "") != str(anchor.get("prev_anchor_hash") or "")
                or str(head_r.get("key_id") or head_r.get("anchor_key_id") or "")
                != str(anchor.get("key_id") or anchor.get("anchor_key_id") or "")
            ):
                raise IntegrityTamperError(f"External anchor head mismatch against anchor_receipts.jsonl tail ({label})")
            tail_receipt_sha = prev_r_sha

        anchor_hash_val = str(anchor.get("anchor_hash") or "").strip() or _sha256_payload(anchor)
        return {
            "anchor": anchor,
            "anchor_authority_tier": effective_authority_tier,
            "anchored_at_issuance_tier": anchored_at_issuance_tier,
            "anchor_signing_tier": signing_tier,
            "anchor_key_id": anchor.get("anchor_key_id") or anchor.get("key_id"),
            "key_id": anchor.get("key_id") or anchor.get("anchor_key_id"),
            "previous_key_id": anchor.get("previous_key_id"),
            "key_rotated_at": anchor.get("key_rotated_at"),
            "anchor_hash": anchor_hash_val,
            "prev_anchor_hash": anchor.get("prev_anchor_hash"),
            "anchor_receipt_count": receipt_count,
            "tail_receipt_sha256": tail_receipt_sha,
            "verified_key_ids": verified_key_ids,
        }

    def _verify_external_anchor(
        self,
        *,
        scope: _ResolvedScope,
        issuance_count: int,
        issuance_head_sha256: Optional[str],
        score_count: int,
        score_head_sha256: Optional[str],
        verification_public_keys: Optional[Mapping[str, Any]] = None,
        verification_hmac_keys: Optional[Mapping[str, Any]] = None,
        require_mirror: Optional[bool] = None,
    ) -> Dict[str, Any]:
        primary_receipts_path = self._anchor_receipts_path(scope)
        mirror_anchor_path = self._mirror_anchor_path(scope)
        mirror_receipts_path = self._mirror_receipts_path(scope)
        eff_require_mirror = (
            (self.external_anchor_mirror_root is not None)
            if require_mirror is None
            else bool(require_mirror)
        )
        if eff_require_mirror and mirror_anchor_path is None:
            raise IntegrityTamperError("External anchor mirror root is not configured")

        primary_exists = scope.anchor_path.is_file()
        mirror_exists = bool(mirror_anchor_path is not None and mirror_anchor_path.is_file())
        mirror_receipts_exists = bool(mirror_receipts_path is not None and mirror_receipts_path.is_file())

        if not primary_exists:
            if mirror_exists or mirror_receipts_exists:
                raise IntegrityTamperError(
                    "Primary external ledger anchor missing while external mirror exists"
                )
            if primary_receipts_path.is_file():
                raise IntegrityTamperError(
                    "Primary ledger_head_anchor.json missing while anchor_receipts.jsonl exists"
                )
            return {
                "external_anchor_present": False,
                "anchor_verified": False,
                "external_mirror_configured": self.external_anchor_mirror_root is not None,
                "external_mirror_verified": False,
                "anchor_authority_tier": "UNANCHORED_LEGACY_OR_EMPTY",
                "anchored_at_issuance_tier": "UNANCHORED_LEGACY_OR_EMPTY",
                "anchor_signing_tier": None,
                "anchor_key_id": None,
                "key_id": None,
                "previous_key_id": None,
                "key_rotated_at": None,
                "anchor_hash": None,
                "prev_anchor_hash": None,
                "anchor_receipt_count": 0,
                "mirror_receipt_count": 0,
                "verified_key_ids": [],
            }

        primary_res = self._verify_single_anchor_and_receipts(
            anchor_path=scope.anchor_path,
            receipts_path=primary_receipts_path,
            issuance_count=issuance_count,
            issuance_head_sha256=issuance_head_sha256,
            score_count=score_count,
            score_head_sha256=score_head_sha256,
            verification_public_keys=verification_public_keys,
            verification_hmac_keys=verification_hmac_keys,
            label="primary",
        )

        mirror_verified = False
        mirror_receipt_count = 0
        check_mirror = mirror_exists or mirror_receipts_exists or (
            eff_require_mirror and (not scope.is_legacy or bool(require_mirror))
        )
        if check_mirror:
            assert mirror_anchor_path is not None and mirror_receipts_path is not None
            if not mirror_anchor_path.is_file() or not mirror_receipts_path.is_file():
                raise IntegrityTamperError(
                    f"External anchor mirror missing anchor or receipts for scope: {mirror_anchor_path}"
                )
            mirror_res = self._verify_single_anchor_and_receipts(
                anchor_path=mirror_anchor_path,
                receipts_path=mirror_receipts_path,
                issuance_count=issuance_count,
                issuance_head_sha256=issuance_head_sha256,
                score_count=score_count,
                score_head_sha256=score_head_sha256,
                verification_public_keys=verification_public_keys,
                verification_hmac_keys=verification_hmac_keys,
                label="mirror",
            )
            if int(primary_res["anchor_receipt_count"]) != int(mirror_res["anchor_receipt_count"]):
                raise IntegrityTamperError(
                    f"External anchor mirror receipt count mismatch (truncation/rollback): "
                    f"primary={primary_res['anchor_receipt_count']} vs mirror={mirror_res['anchor_receipt_count']}"
                )
            if primary_res["anchor_hash"] != mirror_res["anchor_hash"]:
                raise IntegrityTamperError("External anchor mirror head anchor_hash mismatch")
            if primary_res["tail_receipt_sha256"] != mirror_res["tail_receipt_sha256"]:
                raise IntegrityTamperError("External anchor mirror receipt chain tail mismatch")
            mirror_verified = True
            mirror_receipt_count = int(mirror_res["anchor_receipt_count"])

        return {
            "external_anchor_present": True,
            "anchor_verified": True,
            "external_mirror_configured": self.external_anchor_mirror_root is not None,
            "external_mirror_verified": mirror_verified,
            "anchor_authority_tier": primary_res["anchor_authority_tier"],
            "anchored_at_issuance_tier": primary_res["anchored_at_issuance_tier"],
            "anchor_signing_tier": primary_res["anchor_signing_tier"],
            "anchor_key_id": primary_res["anchor_key_id"],
            "key_id": primary_res["key_id"],
            "previous_key_id": primary_res["previous_key_id"],
            "key_rotated_at": primary_res["key_rotated_at"],
            "anchor_hash": primary_res["anchor_hash"],
            "prev_anchor_hash": primary_res["prev_anchor_hash"],
            "anchor_receipt_count": primary_res["anchor_receipt_count"],
            "mirror_receipt_count": mirror_receipt_count,
            "verified_key_ids": primary_res["verified_key_ids"],
        }

    def verify_external_anchor_chain(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        namespace: str = "default",
        verification_public_keys: Optional[Mapping[str, Any]] = None,
        verification_hmac_keys: Optional[Mapping[str, Any]] = None,
        require_mirror: Optional[bool] = None,
        require_complete_scope: bool = False,
        issuance_count: Optional[int] = None,
        issuance_head_sha256: Optional[str] = None,
        score_count: Optional[int] = None,
        score_head_sha256: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Independently verify anchor signature, keyring, prev_anchor_hash receipt chain, and external mirror parity."""
        scope = self._resolve_scope(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            namespace=namespace,
            require_complete_scope=bool(require_complete_scope),
            allow_legacy_readonly=True,
        )

        def _run_verify() -> Dict[str, Any]:
            if issuance_count is not None or score_count is not None:
                eff_iss_n = int(issuance_count or 0)
                eff_iss_head = issuance_head_sha256
                eff_scr_n = int(score_count or 0)
                eff_scr_head = score_head_sha256
            else:
                iss_file = self._issuance_path(scope)
                scr_file = self._scores_path(scope)
                iss_rows = self._read_jsonl(iss_file, wal_path=None)
                scr_rows = self._read_jsonl(scr_file, wal_path=None)
                if not scope.is_legacy:
                    self._verify_sqlite_parity(scope=scope, iss_rows=iss_rows, scr_rows=scr_rows)
                eff_iss_n = len(iss_rows)
                eff_iss_head = str(iss_rows[-1].get("record_sha256") or "") if iss_rows else None
                eff_scr_n = len(scr_rows)
                eff_scr_head = str(scr_rows[-1].get("score_sha256") or "") if scr_rows else None

            anchor_info = self._verify_external_anchor(
                scope=scope,
                issuance_count=eff_iss_n,
                issuance_head_sha256=eff_iss_head,
                score_count=eff_scr_n,
                score_head_sha256=eff_scr_head,
                verification_public_keys=verification_public_keys,
                verification_hmac_keys=verification_hmac_keys,
                require_mirror=require_mirror,
            )
            return {
                "chain_valid": True,
                "issuance_count": eff_iss_n,
                "score_count": eff_scr_n,
                "issuance_head_sha256": eff_iss_head,
                "score_head_sha256": eff_scr_head,
                **anchor_info,
            }

        if scope.is_legacy or not scope.scope_dir.exists():
            return _run_verify()
        with _LedgerProcessLock(self._lock_path(scope)):
            return _run_verify()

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
            mirror_synced = False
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
                    mirror_anchor_path = self._mirror_anchor_path(scope)
                    mirror_receipts_path = self._mirror_receipts_path(scope)
                    primary_receipts_path = self._anchor_receipts_path(scope)
                    if mirror_anchor_path is not None and mirror_receipts_path is not None:
                        with contextlib.suppress(IntegrityTamperError):
                            self._verify_single_anchor_and_receipts(
                                anchor_path=scope.anchor_path,
                                receipts_path=primary_receipts_path,
                                issuance_count=len(iss_rows),
                                issuance_head_sha256=cur_iss_head,
                                score_count=len(scr_rows),
                                score_head_sha256=cur_scr_head,
                                label="primary",
                            )
                            primary_rows = self._read_jsonl(primary_receipts_path)
                            if len(db_iss) + len(db_scr) == 1 and not mirror_anchor_path.is_file():
                                _atomic_write_text(mirror_anchor_path, scope.anchor_path.read_text(encoding="utf-8"))
                                if primary_rows:
                                    mirror_receipts_path.parent.mkdir(parents=True, exist_ok=True)
                                    with mirror_receipts_path.open("a", encoding="utf-8") as mfh:
                                        mfh.write(_canonical_json(primary_rows[-1]) + "\n")
                                        mfh.flush()
                                        os.fsync(mfh.fileno())
                                mirror_synced = True
                            elif mirror_anchor_path.is_file() and mirror_receipts_path.is_file():
                                prev_iss_n = len(iss_rows) - 1 if target_rec_hash == cur_iss_head else len(iss_rows)
                                prev_iss_h = prev_iss_head if target_rec_hash == cur_iss_head else cur_iss_head
                                prev_scr_n = len(scr_rows) - 1 if target_rec_hash == cur_scr_head else len(scr_rows)
                                prev_scr_h = prev_scr_head if target_rec_hash == cur_scr_head else cur_scr_head
                                self._verify_single_anchor_and_receipts(
                                    anchor_path=mirror_anchor_path,
                                    receipts_path=mirror_receipts_path,
                                    issuance_count=prev_iss_n,
                                    issuance_head_sha256=prev_iss_h,
                                    score_count=prev_scr_n,
                                    score_head_sha256=prev_scr_h,
                                    label="mirror",
                                )
                                mirror_rows = self._read_jsonl(mirror_receipts_path)
                                if len(primary_rows) == len(mirror_rows) + 1 and primary_rows[:-1] == mirror_rows:
                                    _atomic_write_text(mirror_anchor_path, scope.anchor_path.read_text(encoding="utf-8"))
                                    with mirror_receipts_path.open("a", encoding="utf-8") as mfh:
                                        mfh.write(_canonical_json(primary_rows[-1]) + "\n")
                                        mfh.flush()
                                        os.fsync(mfh.fileno())
                                    mirror_synced = True
                    if not mirror_synced:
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
            if mirror_synced:
                self._last_recovery_events.append({
                    "scope_dir": str(scope.scope_dir),
                    "recovered_at": datetime.now(timezone.utc).isoformat(),
                    "action": "synced_interrupted_external_anchor_mirror",
                    "record_hash": target_rec_hash,
                })
            elif need_anchor_refresh:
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
        namespace: str = "default",
    ) -> Dict[str, Any]:
        """Verify SQLite parity, hash chains, and external anchor over stored issuances and scores."""
        scope = self._resolve_scope(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            namespace=namespace,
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
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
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

                eff_gen = _validate_ledger_fencing(scope, fencing_guard, fencing_generation)
                self._enforce_and_advance_fencing_watermark_unlocked(
                    conn, scope=scope, fencing_generation=eff_gen, now_iso=now_iso,
                )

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
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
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
                eff_gen = _validate_ledger_fencing(scope, fencing_guard, fencing_generation)
                self._enforce_and_advance_fencing_watermark_unlocked(
                    conn, scope=scope, fencing_generation=eff_gen,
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
        namespace: str = "default",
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
        fencing_generation: Optional[int] = None,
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
            namespace=namespace,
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
            auth = _resolve_anchor_authority(require_production_anchor=True)
            if auth.get("signing_key") is None or auth["tier"] not in _PRODUCTION_ANCHOR_TIERS:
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

                    # V42-P1-03 / V44-D: Commit-boundary fencing guard & generation watermark inside BEGIN IMMEDIATE prior to INSERT
                    eff_iss_gen = _validate_ledger_fencing(scope, fencing_guard, fencing_generation)
                    self._enforce_and_advance_fencing_watermark_unlocked(
                        conn, scope=scope, fencing_generation=eff_iss_gen, now_iso=now_iso,
                    )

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
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
    ) -> ProspectiveScoreReceipt:
        ch_key = str(channel or "").strip()
        if self.require_production_anchor:
            auth = _resolve_anchor_authority(require_production_anchor=True)
            if auth.get("signing_key") is None or auth["tier"] not in _PRODUCTION_ANCHOR_TIERS:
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

                # V43-P1-02 / V44-D: Commit-boundary fencing guard & generation watermark inside BEGIN IMMEDIATE prior to INSERT INTO scores
                eff_fencing_gen = _validate_ledger_fencing(scope, fencing_guard, fencing_generation)

                scored_iso = (
                    _norm_utc_iso(scored_at, field_name="scored_at") if scored_at else datetime.now(timezone.utc)
                ).isoformat()
                self._enforce_and_advance_fencing_watermark_unlocked(
                    conn, scope=scope, fencing_generation=eff_fencing_gen, now_iso=scored_iso,
                )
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
                    "fencing_generation": eff_fencing_gen,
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
        namespace: str = "default",
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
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
            namespace=namespace,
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
                fencing_guard=fencing_guard,
                fencing_generation=fencing_generation,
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

    @staticmethod
    def _select_scoped_worldline_observations(
        worldline: CanonicalWorldlineService,
        *,
        plot_id: str,
        cutoff_iso: str,
        tenant_id: str,
        namespace: str,
        farm_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        base_kwargs: Dict[str, Any] = {
            "plot_id": plot_id,
            "event_type": "OBSERVATION_QUALIFIED",
            "valid_time_T": cutoff_iso,
            "knowledge_cutoff_K": cutoff_iso,
            "tenant_id": tenant_id,
            "namespace": namespace,
            "fail_on_corrupt": True,
        }
        clean_farm = str(farm_id or "").strip() or None
        accepts_farm = False
        try:
            sig = inspect.signature(worldline.select_eligible_events)
            params = sig.parameters
            accepts_farm = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()) or ("farm_id" in params)
        except (TypeError, ValueError):
            accepts_farm = False

        if not accepts_farm or clean_farm is None:
            return list(worldline.select_eligible_events(**base_kwargs))

        scoped_events = list(worldline.select_eligible_events(**base_kwargs, farm_id=clean_farm))
        if _normalize_ledger_namespace(namespace) != "default":
            return scoped_events

        unscoped_events = list(worldline.select_eligible_events(**base_kwargs, farm_id=None))
        if not unscoped_events:
            return scoped_events
        seen_ids = {str(ev.get("event_id") or "") for ev in scoped_events if ev.get("event_id")}
        merged = list(scoped_events)
        for ev in unscoped_events:
            eid = str(ev.get("event_id") or "")
            if not eid or eid not in seen_ids:
                merged.append(ev)
                if eid:
                    seen_ids.add(eid)
        return merged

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
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
    ) -> ProspectiveScoreReceipt:
        """Score a pending prospective forecast strictly from a verified canonical worldline observation."""
        ch_key = str(channel or "").strip()
        cutoff_iso = str(as_of_time or datetime.now(timezone.utc).isoformat())
        events = self._select_scoped_worldline_observations(
            worldline,
            plot_id=plot_id,
            cutoff_iso=cutoff_iso,
            tenant_id=tenant_id,
            namespace=namespace,
            farm_id=farm_id,
        )

        scope = self._resolve_scope(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            namespace=namespace,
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
                fencing_guard=fencing_guard,
                fencing_generation=fencing_generation,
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
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Idempotently match and score all eligible pending forecasts against verified worldline observations."""
        as_of_dt = _norm_utc_iso(as_of_time, field_name="as_of_time") if as_of_time else datetime.now(timezone.utc)
        cutoff_iso = as_of_dt.isoformat()
        events = self._select_scoped_worldline_observations(
            worldline,
            plot_id=plot_id,
            cutoff_iso=cutoff_iso,
            tenant_id=tenant_id,
            namespace=namespace,
            farm_id=farm_id,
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
            namespace=namespace,
            allow_legacy_readonly=True,
        )
        if fencing_guard is not None or fencing_generation is not None:
            _validate_ledger_fencing(scope, fencing_guard, fencing_generation)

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
                namespace=namespace,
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
                        fencing_guard=fencing_guard,
                        fencing_generation=fencing_generation,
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
                state_obj: Dict[str, Any] = {
                    "reconciled_at": cutoff_iso,
                    "plot_id": scope.plot_id,
                    "tenant_id": scope.tenant_id,
                    "farm_id": scope.farm_id,
                    "geometry_hash": scope.geometry_hash,
                    "window_dispositions": window_dispositions,
                    "rejection_samples": rejection_samples,
                }
                db_path = self._sqlite_path(scope)
                if db_path.is_file():
                    should_write_state = True
                    with contextlib.closing(_open_sqlite(db_path)) as conn:
                        _ensure_sqlite_schema(conn)
                        conn.execute("BEGIN IMMEDIATE;")
                        try:
                            eff_rec_gen = _validate_ledger_fencing(scope, fencing_guard, fencing_generation)
                            if eff_rec_gen is None and not scored_now:
                                scope_key = self._watermark_scope_key(scope)
                                wm_row = conn.execute(
                                    "SELECT min_generation FROM scope_fencing_watermarks WHERE scope_key = ? LIMIT 1",
                                    (scope_key,),
                                ).fetchone()
                                if wm_row is not None and int(wm_row["min_generation"] or 0) > 0:
                                    # Unfenced 0-score reconcile must not overwrite a fenced scope's state.
                                    should_write_state = False
                            if should_write_state:
                                self._enforce_and_advance_fencing_watermark_unlocked(
                                    conn, scope=scope, fencing_generation=eff_rec_gen, now_iso=cutoff_iso,
                                )
                                if eff_rec_gen is not None:
                                    state_obj["fencing_generation"] = eff_rec_gen
                                conn.execute(
                                    "INSERT OR REPLACE INTO reconciliation_state (id, reconciled_at, state_json) VALUES (1, ?, ?)",
                                    (cutoff_iso, _canonical_json(state_obj)),
                                )
                                conn.commit()
                            else:
                                conn.rollback()
                        except BaseException:
                            conn.rollback()
                            raise
                    if should_write_state:
                        _atomic_write_text(
                            self._reconciliation_state_path(scope),
                            json.dumps(state_obj, sort_keys=True, indent=2),
                        )
                else:
                    eff_rec_gen = _validate_ledger_fencing(scope, fencing_guard, fencing_generation)
                    if eff_rec_gen is not None:
                        state_obj["fencing_generation"] = eff_rec_gen
                    _atomic_write_text(
                        self._reconciliation_state_path(scope),
                        json.dumps(state_obj, sort_keys=True, indent=2),
                    )
            elif (fencing_guard is not None or fencing_generation is not None) and self._sqlite_path(scope).is_file():
                with contextlib.closing(_open_sqlite(self._sqlite_path(scope))) as conn:
                    _ensure_sqlite_schema(conn)
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        eff_rec_gen = _validate_ledger_fencing(scope, fencing_guard, fencing_generation)
                        self._enforce_and_advance_fencing_watermark_unlocked(
                            conn, scope=scope, fencing_generation=eff_rec_gen, now_iso=cutoff_iso,
                        )
                        conn.commit()
                    except BaseException:
                        conn.rollback()
                        raise

        summary = self.summarize(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            namespace=namespace,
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
        namespace: str = "default",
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
            namespace=namespace,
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
            "external_mirror_configured": bool(chain_info.get("external_mirror_configured")),
            "external_mirror_verified": bool(chain_info.get("external_mirror_verified")),
            "anchor_authority_tier": chain_info.get("anchor_authority_tier"),
            "anchored_at_issuance_tier": chain_info.get("anchored_at_issuance_tier"),
            "anchor_signing_tier": chain_info.get("anchor_signing_tier"),
            "anchor_key_id": chain_info.get("anchor_key_id"),
            "key_id": chain_info.get("key_id"),
            "previous_key_id": chain_info.get("previous_key_id"),
            "key_rotated_at": chain_info.get("key_rotated_at"),
            "anchor_hash": chain_info.get("anchor_hash"),
            "prev_anchor_hash": chain_info.get("prev_anchor_hash"),
            "anchor_receipt_count": int(chain_info.get("anchor_receipt_count") or 0),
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
        namespace: str = "default",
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
            namespace=namespace,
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
        ns_val = str(sc.get("namespace") or "default")
        if not pid:
            continue
        s = ledger.summarize(
            plot_id=pid,
            tenant_id=tid,
            farm_id=str(fid) if fid else None,
            geometry_hash=str(ghash) if ghash else None,
            namespace=ns_val,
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
            namespace=ns_val,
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

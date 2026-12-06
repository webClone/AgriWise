"""Frozen schema contracts for ASMAE World Model V2 (W1-W5 + P1-1..P1-4)."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    from services.agribrain.common.plot_namespace import (
        PLACEHOLDER_SCOPE_IDENTIFIERS,
        DomainScopeKey,
        LeaseClaimToken,
        LeaseLostError,
        PlotNamespace,
        compute_domain_scope_hash,
        is_placeholder_identifier,
        resolve_and_validate_fencing_generation,
        validate_strict_scope,
        validate_strict_scope_identifier,
    )
except ImportError:
    from common.plot_namespace import (  # type: ignore[no-redef]
        PLACEHOLDER_SCOPE_IDENTIFIERS,
        DomainScopeKey,
        LeaseClaimToken,
        LeaseLostError,
        PlotNamespace,
        compute_domain_scope_hash,
        is_placeholder_identifier,
        resolve_and_validate_fencing_generation,
        validate_strict_scope,
        validate_strict_scope_identifier,
    )


WORLD_MODEL_CONTRACT_VERSION = "asmae_world_model_v2"

CONFIRMED_SCOUTING_STATUSES = frozenset({
    "CONFIRMED",
    "VERIFIED",
    "APPROVED",
    "VALIDATION_CONFIRMED",
})

CONFIRMED_CROP_AUTHORITIES = frozenset({
    "FARMER_CONFIRMED",
    "USER_CONFIRMED",
    "AGRONOMIST_CONFIRMED",
    "OFFICIAL_PARCEL_LABEL",
})

DECLARATION_ONLY_CROP_AUTHORITIES = frozenset({
    "REGISTRY_DECLARED",
})

FALLBACK_TENANT_TOKENS = frozenset({
    "",
    "default_tenant",
    "unknown",
    "none",
    "null",
    "unassigned",
    "dev",
    "isolated_dev",
    "sandbox",
})

ALLOWED_CALIBRATION_AUTHORITIES = frozenset({
    "calibrated",
    "verified",
    "factory_certified",
    "field_calibrated",
})

CALIBRATION_STATUS_VENDOR_UNVERIFIED = "vendor_known_unverified_calibration"

FAILURE_CAUSE_CODES = frozenset({
    "unverified_domain_identity",
    "unconfirmed_crop_declaration",
    "insufficient_observations",
    "regime_transition_mismatch",
    "wrong_physical_prior",
    "systematic_bias",
    "poor_uncertainty_calibration",
    "missing_field_validation",
    "model_skill_below_baseline",
})


def _to_json_safe(value: Any) -> Any:
    if isinstance(value, tuple):
        return [_to_json_safe(item) for item in value]
    if isinstance(value, list):
        return [_to_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _to_json_safe(v) for k, v in value.items()}
    return value


@dataclass(frozen=True)
class DomainIdentityContract:
    """Strict provenance and identity verification status for a plot."""

    plot_id: str
    tenant_id: Optional[str]
    farm_id: Optional[str]
    tenant_identity_verified: bool
    is_isolated_dev_fixture: bool
    tenant_resolution_source: str
    crop_identity_verified: bool
    synthetic_label_rejected: bool
    crop_resolution_source: str
    resolved_crop_code: str
    crop_variety: Optional[str] = None
    crop_architecture_class: Optional[str] = None
    crop_declaration_authority: str = "UNKNOWN"
    crop_registry_recognized: bool = False
    crop_declared_at: Optional[str] = None
    crop_declared_source: str = "unknown"
    soil_identity_verified: bool = False
    soil_texture: str = "loam"
    soil_resolution_source: str = "fallback_unverified"
    identity_block_reasons: Tuple[str, ...] = ()
    diagnostic_fallback_crop: Optional[str] = None
    plot_name: Optional[str] = None
    tenant_identity_fresh_db_verified: bool = False
    tenant_authority_tier: str = "UNVERIFIED_TENANT_IDENTITY"
    tenant_verified_at: Optional[str] = None

    def qualifies_for_crop_identity(self) -> bool:
        return bool(
            self.crop_identity_verified
            and self.crop_declaration_authority in CONFIRMED_CROP_AUTHORITIES
            and not self.synthetic_label_rejected
        )

    def qualifies_for_production_archive(self) -> bool:
        return bool(
            self.tenant_identity_verified
            and self.tenant_identity_fresh_db_verified
            and self.tenant_authority_tier == "LIVE_DB_OWNERSHIP_VERIFIED"
            and not self.is_isolated_dev_fixture
            and self.qualifies_for_crop_identity()
            and self.soil_identity_verified
            and not self.identity_block_reasons
        )

    def to_dict(self) -> Dict[str, Any]:
        return _to_json_safe(asdict(self))


@dataclass(frozen=True)
class CropIntervalRecord:
    """Bitemporal crop planting/harvest interval record with authority separation."""

    record_id: str
    crop_code: str
    variety: Optional[str]
    status: str
    valid_from: Optional[str]
    valid_to: Optional[str]
    known_from: Optional[str]
    source: str
    verified: bool
    synthetic_rejected: bool = False
    architecture_class: Optional[str] = None
    estimated_yield: Optional[float] = None
    notes: Optional[str] = None
    authority: str = "UNKNOWN"
    confirmed: bool = False
    registry_recognized: bool = False
    declared_at: Optional[str] = None
    confirmation_source: str = "unknown"

    @property
    def canonical_crop_cycle_id(self) -> str:
        return str(self.record_id or "").strip()

    @property
    def canonical_confirmed_at(self) -> Optional[str]:
        return self.known_from or self.declared_at

    def to_canonical_issuance_binding(self) -> Dict[str, Any]:
        """Return canonical issuance binding payload anchored to ``record_id``."""
        cycle_id = self.canonical_crop_cycle_id
        return {
            "crop_cycle_id": cycle_id,
            "crop_season_id": cycle_id,
            "record_id": self.record_id,
            "crop_code": self.crop_code,
            "crop_identity_verified": bool(self.verified and self.confirmed and not self.synthetic_rejected),
            "crop_confirmed_at": self.canonical_confirmed_at,
            "crop_cycle_start": self.valid_from,
            "crop_cycle_end": self.valid_to,
            "confirmation_source": self.confirmation_source,
        }

    def to_dict(self) -> Dict[str, Any]:
        return _to_json_safe(asdict(self))


@dataclass(frozen=True)
class SoilRevisionRecord:
    """Bitemporal soil analysis or baseline texture record."""

    record_id: str
    texture: Optional[str]
    ph: Optional[float]
    ec: Optional[float]
    organic_matter: Optional[float]
    nitrogen: Optional[float]
    phosphorus: Optional[float]
    potassium: Optional[float]
    depth_from_cm: Optional[float]
    depth_to_cm: Optional[float]
    valid_from: Optional[str]
    known_from: Optional[str]
    source: str
    verified: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return _to_json_safe(asdict(self))


@dataclass(frozen=True)
class ManagementLogRecord:
    """Bitemporal agronomic task or completed management execution record."""

    record_id: str
    task_type: str
    title: str
    completed: bool
    is_confirmed_execution: bool
    valid_from: Optional[str]
    known_from: Optional[str]
    source: str
    crop_cycle_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return _to_json_safe(asdict(self))


@dataclass(frozen=True)
class ScoutingRecord:
    """Bitemporal crop observation separating unconfirmed scouting vs verified confirmation (P1-3)."""

    record_id: str
    obs_type: str
    title: str
    severity: Optional[str]
    observed_at: Optional[str]
    created_at: Optional[str]
    is_confirmed: bool
    confirmation_status: str
    confirmation_evidence: Dict[str, Any] = field(default_factory=dict)
    description: Optional[str] = None
    crop_cycle_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return _to_json_safe(asdict(self))


@dataclass(frozen=True)
class ScientificFailureDiagnosis:
    """Structured root-cause scientific diagnosis for non-qualifying plots or horizons."""

    plot_id: str
    primary_cause: Optional[str]
    causes: Tuple[str, ...] = ()
    details: Dict[str, Any] = field(default_factory=dict)
    recommended_evidence_to_unblock: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return _to_json_safe(asdict(self))


def collision_safe_scope_token(prefix: str, value: Optional[str]) -> str:
    """Return a collision-resistant path token preserving legible prefix plus SHA-256 suffix."""
    raw = str(value or "")
    sanitized = "".join(ch if ch.isalnum() else "_" for ch in raw)[:24].strip("_") or prefix
    digest = hashlib.sha256(f"{prefix}:{raw}".encode("utf-8")).hexdigest()[:16]
    return f"{sanitized}__{digest}"


def canonical_domain_cache_path(
    artifacts_dir: Path,
    *,
    tenant_id: str,
    farm_id: str,
    plot_id: str,
    geometry_hash: str,
) -> Path:
    """Return full tenant/farm/plot/geometry-scoped path for local domain metadata caches."""
    return (
        Path(artifacts_dir)
        / "multiplot_meta"
        / collision_safe_scope_token("t", tenant_id)
        / collision_safe_scope_token("f", farm_id)
        / collision_safe_scope_token("p", plot_id)
        / f"{collision_safe_scope_token('g', geometry_hash)}_domain.json"
    )


def _finite_float_seq(values: Any, expected_len: int) -> Optional[List[float]]:
    if not isinstance(values, (list, tuple)) or len(values) != expected_len:
        return None
    out: List[float] = []
    for item in values:
        if isinstance(item, bool) or item is None:
            return None
        try:
            f = float(item)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(f):
            return None
        out.append(f)
    return out


def build_geographical_grid_identity(
    *,
    crs: Any,
    transform: Sequence[float],
    width: int,
    height: int,
    resolution_m: float,
    geometry_hash: str,
    bounds: Optional[Sequence[float]] = None,
    geometry_version: Optional[str] = None,
    valid_mask: Optional[Any] = None,
) -> Dict[str, Any]:
    """Build canonical geographical grid lineage identity for spatial rasters and forecasts (P2-01 / V4-D)."""
    crs_norm = str(crs or "").strip().upper() or "EPSG:4326"
    tf_vals = _finite_float_seq(list(transform) if transform is not None else None, 6)
    if tf_vals is None:
        raise ValueError(f"transform must contain exactly 6 finite floats, got: {transform!r}")
    w_i = int(width)
    h_i = int(height)
    if w_i <= 0 or h_i <= 0:
        raise ValueError(f"width and height must be positive integers, got: ({w_i}, {h_i})")
    res_m = float(resolution_m)
    if not math.isfinite(res_m) or res_m <= 0.0:
        raise ValueError(f"resolution_m must be a positive finite float, got: {resolution_m!r}")

    origin = [tf_vals[0], tf_vals[3]]
    bounds_vals = _finite_float_seq(list(bounds) if bounds is not None else None, 4)
    if bounds_vals is not None:
        extent = bounds_vals
    else:
        # GDAL 6-tuple order: [x0, a, b, y0, d, e]
        x0, a, b, y0, d, e = tf_vals
        corners = [
            (x0 + col * a + row * b, y0 + col * d + row * e)
            for col in (0, w_i)
            for row in (0, h_i)
        ]
        xs = [pt[0] for pt in corners]
        ys = [pt[1] for pt in corners]
        extent = [min(xs), min(ys), max(xs), max(ys)]

    geom_hash_str = str(geometry_hash or "").strip()
    geom_ver_str = (
        str(geometry_version).strip()
        if geometry_version is not None and str(geometry_version).strip()
        else (geom_hash_str[:32] if geom_hash_str else None)
    )

    valid_mask_sha256: Optional[str] = None
    if valid_mask is not None:
        import numpy as np

        mask_u8 = np.ascontiguousarray(np.asarray(valid_mask, dtype=bool), dtype=np.uint8)
        valid_mask_sha256 = hashlib.sha256(
            f"{mask_u8.shape}:".encode("utf-8") + mask_u8.tobytes()
        ).hexdigest()

    identity_core = {
        "crs": crs_norm,
        "affine_transform": [round(v, 9) for v in tf_vals],
        "width": w_i,
        "height": h_i,
        "geometry_hash": geom_hash_str,
    }
    grid_identity_hash = hashlib.sha256(
        json.dumps(identity_core, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()

    return {
        "crs": crs_norm,
        "affine_transform": tf_vals,
        "origin": origin,
        "extent": extent,
        "width": w_i,
        "height": h_i,
        "resolution_m": res_m,
        "geometry_hash": geom_hash_str,
        "geometry_version": geom_ver_str,
        "cell_footprint_area_m2": round(res_m * res_m, 4),
        "valid_mask_sha256": valid_mask_sha256,
        "grid_identity_hash": grid_identity_hash,
    }


def verify_geographical_grid_alignment(
    pred_grid_identity: Optional[Mapping[str, Any]],
    obs_grid_identity: Optional[Mapping[str, Any]],
    *,
    tol: float = 1e-6,
) -> Tuple[bool, Optional[str]]:
    """Verify strict CRS, geometry, shape, affine transform, and extent alignment between two grids."""
    if not isinstance(pred_grid_identity, Mapping) or not isinstance(obs_grid_identity, Mapping):
        return False, "withheld_grid_identity_missing"
    if not pred_grid_identity or not obs_grid_identity:
        return False, "withheld_grid_identity_missing"

    p_crs = str(pred_grid_identity.get("crs") or "").strip().upper()
    o_crs = str(obs_grid_identity.get("crs") or "").strip().upper()
    if not p_crs or not o_crs or p_crs != o_crs:
        return False, "withheld_crs_mismatch"

    p_gh = str(pred_grid_identity.get("geometry_hash") or "").strip()
    o_gh = str(obs_grid_identity.get("geometry_hash") or "").strip()
    if not p_gh or not o_gh or p_gh != o_gh:
        return False, "withheld_geometry_hash_mismatch"

    try:
        p_w, p_h = int(pred_grid_identity["width"]), int(pred_grid_identity["height"])
        o_w, o_h = int(obs_grid_identity["width"]), int(obs_grid_identity["height"])
    except (KeyError, TypeError, ValueError):
        return False, "withheld_grid_shape_mismatch"
    if p_w != o_w or p_h != o_h or p_w <= 0 or p_h <= 0:
        return False, "withheld_grid_shape_mismatch"

    p_tf = _finite_float_seq(pred_grid_identity.get("affine_transform"), 6)
    o_tf = _finite_float_seq(obs_grid_identity.get("affine_transform"), 6)
    if p_tf is None or o_tf is None or not all(abs(a - b) <= tol for a, b in zip(p_tf, o_tf)):
        return False, "withheld_affine_transform_mismatch"

    p_ext = _finite_float_seq(pred_grid_identity.get("extent"), 4)
    o_ext = _finite_float_seq(obs_grid_identity.get("extent"), 4)
    if p_ext is None or o_ext is None or not all(abs(a - b) <= tol for a, b in zip(p_ext, o_ext)):
        return False, "withheld_extent_mismatch"

    return True, None


__all__ = [
    "ALLOWED_CALIBRATION_AUTHORITIES",
    "CALIBRATION_STATUS_VENDOR_UNVERIFIED",
    "CONFIRMED_CROP_AUTHORITIES",
    "CONFIRMED_SCOUTING_STATUSES",
    "CropIntervalRecord",
    "DECLARATION_ONLY_CROP_AUTHORITIES",
    "DomainIdentityContract",
    "DomainScopeKey",
    "FAILURE_CAUSE_CODES",
    "FALLBACK_TENANT_TOKENS",
    "LeaseClaimToken",
    "LeaseLostError",
    "ManagementLogRecord",
    "PLACEHOLDER_SCOPE_IDENTIFIERS",
    "PlotNamespace",
    "ScoutingRecord",
    "ScientificFailureDiagnosis",
    "SoilRevisionRecord",
    "WORLD_MODEL_CONTRACT_VERSION",
    "build_geographical_grid_identity",
    "canonical_domain_cache_path",
    "collision_safe_scope_token",
    "compute_domain_scope_hash",
    "is_placeholder_identifier",
    "resolve_and_validate_fencing_generation",
    "validate_strict_scope",
    "validate_strict_scope_identifier",
    "verify_geographical_grid_alignment",
]

"""
Historical scene manifest and serialization logic.
"""
import os
import json
import hashlib
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import List, Optional, Dict, Any

from .archive_policy import (
    ARCHIVE_POLICY_VERSION,
    QUALITY_POLICY_VERSION,
    HARMONIZATION_POLICY_VERSION,
    OPERATOR_POLICY_VERSION,
    RETROVALIDATION_POLICY_VERSION
)

@dataclass(frozen=True)
class HistoricalSceneRecord:
    scene_id: str
    plot_id: str
    geometry_hash: str

    source: str                  # sentinel2, sentinel1
    mission: str                 # S2A, S2B, S1A, S1B
    product_level: str           # L1C, L2A, GRD, RTC, etc.
    collection: Optional[str]

    acquisition_time: str
    orbit_number: Optional[str]
    relative_orbit: Optional[str]
    tile_id: Optional[str]

    native_resolution_m: float
    crs: str
    transform_hash: str
    footprint_hash: str

    cloud_score: Optional[float]
    valid_pixel_fraction: float
    quality_status: str          # candidate, accepted, rejected
    source_content_hash: str
    rejection_reasons: List[str] = field(default_factory=list)

    bands_available: List[str] = field(default_factory=list)
    masks_available: List[str] = field(default_factory=list)

    remote_asset_refs: Dict[str, Any] = field(default_factory=dict)
    local_cache_refs: Dict[str, Any] = field(default_factory=dict)

    manifest_record_hash: str = ""

    # Policy versions to prevent stale cache reuse
    archive_policy_version: str = ARCHIVE_POLICY_VERSION
    quality_policy_version: str = QUALITY_POLICY_VERSION
    harmonization_policy_version: str = HARMONIZATION_POLICY_VERSION
    operator_policy_version: str = OPERATOR_POLICY_VERSION
    retrovalidation_policy_version: str = RETROVALIDATION_POLICY_VERSION

    def calculate_manifest_hash(self) -> str:
        """Calculate a hash of the content fields."""
        hasher = hashlib.sha256()
        hasher.update(str(self.scene_id).encode("utf-8"))
        hasher.update(str(self.plot_id).encode("utf-8"))
        hasher.update(str(self.geometry_hash).encode("utf-8"))
        hasher.update(str(self.acquisition_time).encode("utf-8"))
        hasher.update(str(self.cloud_score).encode("utf-8"))
        hasher.update(str(self.valid_pixel_fraction).encode("utf-8"))
        hasher.update(str(self.source_content_hash).encode("utf-8"))
        hasher.update(str(self.archive_policy_version).encode("utf-8"))
        return hasher.hexdigest()

def validate_scene_for_asmae(record: HistoricalSceneRecord) -> bool:
    """Enforces manifest entry rules before the scene can enter ASMAE."""
    if not record.plot_id:
        return False
    if not record.geometry_hash:
        return False
    if not record.source_content_hash:
        return False
    if not record.acquisition_time:
        return False
    if record.native_resolution_m <= 0:
        return False
    if record.valid_pixel_fraction < 0.0 or record.valid_pixel_fraction > 1.0:
        return False
    if record.quality_status != "accepted":
        return False
    if not record.source:
        return False
    if not record.product_level:
        return False
    if not record.crs or not record.transform_hash:
        return False
    return True

_INVALID_WINDOWS_CHARS = frozenset('<>:"/\\|?*')
_COLLIDING_UNSCOPED_SEGMENTS = frozenset({"scoped", "__unscoped__"})


def _validate_path_segment(
    value: Optional[str],
    field_name: str,
    *,
    allow_empty: bool = False,
) -> str:
    clean = str(value if value is not None else "").strip()
    if not clean:
        if allow_empty:
            return ""
        raise ValueError(f"{field_name} must not be empty")
    if (
        clean in (".", "..")
        or ".." in clean
        or any(ord(ch) < 32 or ch in _INVALID_WINDOWS_CHARS for ch in clean)
    ):
        raise ValueError(f"Invalid characters in {field_name}: {value}")
    return clean


def _sanitize_geometry_hash_segment(geometry_hash: Optional[str]) -> str:
    clean = str(geometry_hash if geometry_hash is not None else "").strip()
    if clean:
        # Windows forbids ':' in directory names (e.g. 'sha256:<hex>').
        clean = clean.replace(":", "_")
    return _validate_path_segment(clean, "geometry_hash")


def _default_scene_manifest_artifacts_dir() -> str:
    base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(base, "artifacts", "archive_manifest")


def resolve_scene_manifest_dir(
    plot_id: str,
    geometry_hash: str,
    artifacts_dir: Optional[str] = None,
    tenant_id: Optional[str] = None,
    farm_id: Optional[str] = None,
) -> str:
    """Resolve scoped or legacy unscoped manifest directory, sanitizing ':' on Windows."""
    root_dir = artifacts_dir or _default_scene_manifest_artifacts_dir()
    p_clean = _validate_path_segment(plot_id, "plot_id")
    g_clean = _sanitize_geometry_hash_segment(geometry_hash)
    t_clean = _validate_path_segment(tenant_id, "tenant_id", allow_empty=True) if tenant_id is not None else ""
    f_clean = _validate_path_segment(farm_id, "farm_id", allow_empty=True) if farm_id is not None else ""

    if t_clean or f_clean:
        manifest_dir = os.path.join(
            root_dir,
            "scoped",
            t_clean or "_unscoped_tenant",
            f_clean or "_unscoped_farm",
            p_clean,
            g_clean,
        )
    elif p_clean.lower() in _COLLIDING_UNSCOPED_SEGMENTS:
        manifest_dir = os.path.join(root_dir, "__unscoped__", p_clean, g_clean)
    else:
        manifest_dir = os.path.join(root_dir, p_clean, g_clean)

    root_resolved = Path(root_dir).resolve()
    target_resolved = Path(manifest_dir).resolve()
    if not target_resolved.is_relative_to(root_resolved):
        raise ValueError(f"Path traversal detected outside artifacts_dir: {manifest_dir}")
    return manifest_dir


def save_scene_manifest(
    plot_id: str,
    geometry_hash: str,
    records: List[HistoricalSceneRecord],
    artifacts_dir: Optional[str] = None,
    tenant_id: Optional[str] = None,
    farm_id: Optional[str] = None,
) -> None:
    if not artifacts_dir:
        artifacts_dir = _default_scene_manifest_artifacts_dir()

    t_clean = _validate_path_segment(tenant_id, "tenant_id", allow_empty=True) if tenant_id is not None else ""
    f_clean = _validate_path_segment(farm_id, "farm_id", allow_empty=True) if farm_id is not None else ""
    manifest_dir = resolve_scene_manifest_dir(
        plot_id=plot_id,
        geometry_hash=geometry_hash,
        artifacts_dir=artifacts_dir,
        tenant_id=t_clean or None,
        farm_id=f_clean or None,
    )
    os.makedirs(manifest_dir, exist_ok=True)
    
    # Save jsonl
    manifest_path = os.path.join(manifest_dir, "scene_manifest.jsonl")
    fd, temp_path = tempfile_write_helper(manifest_path)
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            for rec in records:
                h = rec.calculate_manifest_hash()
                # construct copy with updated hash
                d = asdict(rec)
                d["manifest_record_hash"] = h
                f.write(json.dumps(d) + "\n")
        import time
        for attempt in range(10):
            try:
                os.replace(temp_path, manifest_path)
                break
            except PermissionError as pe:
                if attempt == 9:
                    raise pe
                time.sleep(0.05)
    except Exception as e:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise e

    # Save index
    index_path = os.path.join(manifest_dir, "scene_manifest_index.json")
    fd_idx, temp_idx_path = tempfile_write_helper(index_path)
    try:
        index_data: Dict[str, Any] = {
            "plot_id": plot_id,
            "geometry_hash": geometry_hash,
            "scene_count": len(records),
            "archive_policy_version": ARCHIVE_POLICY_VERSION,
            "quality_policy_version": QUALITY_POLICY_VERSION,
            "scenes": [rec.scene_id for rec in records]
        }
        if t_clean:
            index_data["tenant_id"] = t_clean
        if f_clean:
            index_data["farm_id"] = f_clean
        with open(temp_idx_path, "w", encoding="utf-8") as f:
            json.dump(index_data, f, indent=2)
        import time
        for attempt in range(10):
            try:
                os.replace(temp_idx_path, index_path)
                break
            except PermissionError as pe:
                if attempt == 9:
                    raise pe
                time.sleep(0.05)
    except Exception as e:
        if os.path.exists(temp_idx_path):
            os.remove(temp_idx_path)
        raise e


def load_scene_manifest(
    plot_id: str,
    geometry_hash: str,
    artifacts_dir: Optional[str] = None,
    tenant_id: Optional[str] = None,
    farm_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Load scoped or legacy unscoped scene manifest index and JSONL records."""
    manifest_dir = resolve_scene_manifest_dir(
        plot_id=plot_id,
        geometry_hash=geometry_hash,
        artifacts_dir=artifacts_dir,
        tenant_id=tenant_id,
        farm_id=farm_id,
    )
    manifest_path = os.path.join(manifest_dir, "scene_manifest.jsonl")
    index_path = os.path.join(manifest_dir, "scene_manifest_index.json")
    if not os.path.isfile(manifest_path):
        return None
    records: List[Dict[str, Any]] = []
    with open(manifest_path, "r", encoding="utf-8") as f:
        for line in f:
            raw = line.strip()
            if raw:
                records.append(json.loads(raw))
    index_data: Optional[Dict[str, Any]] = None
    if os.path.isfile(index_path):
        with open(index_path, "r", encoding="utf-8") as f:
            parsed = json.load(f)
            if isinstance(parsed, dict):
                index_data = parsed
    return {
        "manifest_dir": manifest_dir,
        "index": index_data,
        "records": records,
    }

def tempfile_write_helper(target_path: str):
    import tempfile
    dir_name = os.path.dirname(target_path)
    fd, temp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
    os.close(fd)
    return fd, temp_path

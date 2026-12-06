"""Real-Time Prospective Observation-to-Score Pipeline, Canonical Issuance & Continuous Qualification (V4-A / V4-D).

Bridges live physical satellite/sensor arrivals in ``SceneProductStore`` and
``CanonicalWorldlineService`` to the immutable V4 ``ProspectiveForecastLedger``:
  1. Authoritative on-disk metadata & mask qualification (P1-03): derives sensor,
     acquisition time, cloud score, valid pixel fraction, and quality score strictly
     from ``metadata.json`` + on-disk masks (``SCL.npz``/``CLM.npz``/``DATAMASK.npz``)
     and fails closed on missing mandatory metadata or caller contradictions.
  2. Cryptographic SHA-256 verification over on-disk ``.npz`` band arrays (P1-02),
     reused identically at ingestion and pre-scoring reconciliation.
  3. Server-authoritative canonical forecast issuance (P1-01 / P1-04 / P2-02):
     single canonical context loader + server UTC clock + strict causal weather
     availability (`available_at` mandatory) + 2D grid lineage (`grid_identity`).
  4. Bitemporal & statistically independent continuous scientific qualification
     (P1-05 / P1-06): enforces strict ``as_of_time`` cutoffs, quarantines historical
     simulations, counts temporally separated unique observation events, evaluates
     unpooled per-channel skill vs frozen persistence, and enforces multi-season
     and verified crop identity gates.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import numpy as np

from services.agribrain.geometry_contract import compute_geometry_hash

try:
    from services.agribrain.common.plot_namespace import (
        resolve_and_validate_fencing_generation,
    )
except ImportError:  # pragma: no cover - short PYTHONPATH fallback
    from common.plot_namespace import (  # type: ignore[no-redef]
        resolve_and_validate_fencing_generation,
    )
from services.agribrain.world_model.canonical_worldline import (
    CanonicalWorldlineService,
    WorldlineEventProposal,
    _parse_utc_iso,
)

from .historical_state_reconstructor import (
    HistoricalStateReconstructor,
    _load_scene_raster_observations,
    _resolve_safe_dir,
    build_canonical_parcel_grid,
)
from .prospective_forecast_ledger import (
    _ADMITTED_PHYSICAL_SOURCES,
    _DISALLOWED_SYNTHETIC_SOURCES,
    ImmutableIssuanceError,
    ObservationQualificationError,
    ProspectiveForecastLedger,
    ProspectiveLedgerError,
    _AtomicPreloadedSceneStore,
    _finite_float_or_none,
    _is_valid_sha256_hex,
    _LedgerProcessLock,
    _norm_utc_iso,
    _strip_sha256_prefix,
    compute_scene_raster_content_hash,
    load_and_hash_scene_rasters_atomic,
)
from .world_model_contracts import canonical_domain_cache_path


def _supports_kwarg(fn: Callable[..., Any], kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg_name:
            return True
    return False


def _compute_expected_scope_hash(
    *,
    tenant_id: str,
    farm_id: Optional[str],
    plot_id: str,
    geometry_hash: Optional[str],
    namespace: str,
) -> Optional[str]:
    t_id = str(tenant_id or "").strip()
    f_id = str(farm_id or "").strip()
    p_id = str(plot_id or "").strip()
    g_hash = str(geometry_hash or "").strip()
    ns = str(namespace or "default").strip() or "default"
    if not (t_id and f_id and p_id and g_hash):
        return None
    canonical = json.dumps(
        [t_id, f_id, p_id, g_hash, ns],
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sensor_family(source_raw: str) -> str:
    s = str(source_raw or "").strip().lower()
    if any(tok in s for tok in ("sentinel2", "sentinel-2", "s2")):
        return "sentinel2"
    if any(tok in s for tok in ("sentinel1", "sentinel-1", "s1")):
        return "sentinel1"
    return s


def _is_optical_source(source_raw: str) -> bool:
    fam = _sensor_family(source_raw)
    return fam in {"sentinel2", "landsat", "planet"} or any(
        tok in fam for tok in ("sentinel2", "landsat", "planet")
    )


def _resolve_authoritative_scene_metadata(
    safe_dir: Path,
    scene_store: Any,
    qualified_scene: Mapping[str, Any],
    *,
    preloaded_bands: Optional[Mapping[str, np.ndarray]] = None,
) -> Dict[str, Any]:
    """Derive authoritative product metadata and quality masks directly from disk/preloaded arrays (P1-03).

    NEVER defaults missing ``cloud_score`` to ``0.0``, ``quality_score`` to ``1.0``,
    or ``valid_pixel_fraction`` to ``1.0``. Rejects missing mandatory fields and any
    caller-supplied ``source`` / ``acquisition_time`` / ``scene_id`` that contradicts
    authoritative on-disk ``metadata.json``. When ``preloaded_bands`` is supplied from
    ``load_and_hash_scene_rasters_atomic``, derives all masks from those exact verified
    in-memory arrays without a second racy disk read.
    """
    meta_path = safe_dir / "metadata.json"
    if not meta_path.is_file():
        raise ObservationQualificationError(
            f"missing_mandatory_authoritative_qualification_metadata:metadata_json:{safe_dir.name}"
        )
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ObservationQualificationError(
            f"corrupt_authoritative_metadata_json:{safe_dir.name}:{exc}"
        ) from exc
    if not isinstance(meta, dict):
        raise ObservationQualificationError(
            f"corrupt_authoritative_metadata_json:{safe_dir.name}:not_a_json_object"
        )

    # 1. Authoritative scene_id
    auth_scene_id = str(meta.get("scene_id") or "").strip()
    caller_scene_id = str(qualified_scene.get("scene_id") or "").strip()
    if not auth_scene_id:
        raise ObservationQualificationError(
            "missing_mandatory_authoritative_qualification_metadata:scene_id"
        )
    if caller_scene_id and caller_scene_id != auth_scene_id:
        raise ObservationQualificationError(
            f"caller_metadata_contradicts_authoritative_product_metadata:scene_id:{caller_scene_id}!={auth_scene_id}"
        )

    # 2. Authoritative physical source / sensor
    auth_source_raw = str(meta.get("sensor") or meta.get("source") or "").strip().lower()
    if not auth_source_raw:
        raise ObservationQualificationError(
            "missing_mandatory_authoritative_qualification_metadata:source"
        )
    caller_source_raw = str(qualified_scene.get("source") or "").strip().lower()
    if caller_source_raw:
        if any(bad in caller_source_raw for bad in _DISALLOWED_SYNTHETIC_SOURCES):
            raise ObservationQualificationError(f"synthetic_or_disallowed_source:{caller_source_raw}")
        if _sensor_family(caller_source_raw) != _sensor_family(auth_source_raw):
            raise ObservationQualificationError(
                f"caller_metadata_contradicts_authoritative_product_metadata:source:{caller_source_raw}!={auth_source_raw}"
            )
    source_norm = _sensor_family(auth_source_raw)

    # 3. Authoritative acquisition_time
    auth_acq_raw = meta.get("acquisition_datetime") or meta.get("acquisition_time")
    if auth_acq_raw is None or str(auth_acq_raw).strip() == "":
        raise ObservationQualificationError(
            "missing_mandatory_authoritative_qualification_metadata:acquisition_time"
        )
    auth_acq_dt = _norm_utc_iso(auth_acq_raw, field_name="metadata.acquisition_datetime")
    caller_acq_raw = qualified_scene.get("acquisition_time") or qualified_scene.get("acquisition_datetime")
    if caller_acq_raw is not None and str(caller_acq_raw).strip() != "":
        caller_acq_dt = _norm_utc_iso(caller_acq_raw, field_name="qualified_scene.acquisition_time")
        if abs((caller_acq_dt - auth_acq_dt).total_seconds()) > 60.0:
            raise ObservationQualificationError(
                f"caller_metadata_contradicts_authoritative_product_metadata:"
                f"acquisition_time:{caller_acq_dt.isoformat()}!={auth_acq_dt.isoformat()}"
            )

    # 4. Compute valid_pixel_fraction affirmatively from verified preloaded or on-disk band arrays + DATAMASK + SCL
    rs = getattr(scene_store, "raster_store", None)
    if preloaded_bands is None and rs is None:
        raise ObservationQualificationError("scene_store_with_raster_store_required_for_qualified_scene")

    def _has_band(fname: str) -> bool:
        if preloaded_bands is not None:
            return fname in preloaded_bands
        return (safe_dir / fname).is_file()

    def _get_band(fname: str) -> np.ndarray:
        if preloaded_bands is not None:
            return np.asarray(preloaded_bands[fname], dtype=np.float64)
        return np.asarray(rs.load_band(str(safe_dir / fname)), dtype=np.float64)

    band_valid: Optional[np.ndarray] = None
    if source_norm == "sentinel2":
        if not _has_band("B04.npz") or not _has_band("B08.npz"):
            raise ObservationQualificationError(f"missing_required_s2_npz_bands:{auth_scene_id}")
        b04 = _get_band("B04.npz")
        b08 = _get_band("B08.npz")
        if b04.shape != b08.shape or b04.size == 0:
            raise ObservationQualificationError(f"invalid_s2_band_shape:{auth_scene_id}")
        band_valid = np.isfinite(b04) & np.isfinite(b08) & ((b08 + b04) > 1e-6)
    elif source_norm == "sentinel1":
        if not _has_band("VV.npz"):
            raise ObservationQualificationError(f"missing_required_s1_vv_npz_band:{auth_scene_id}")
        vv = _get_band("VV.npz")
        if vv.size == 0:
            raise ObservationQualificationError(f"invalid_s1_band_shape:{auth_scene_id}")
        band_valid = np.isfinite(vv)
    else:
        if preloaded_bands is not None:
            band_names = sorted(preloaded_bands.keys())
            if not band_names:
                raise ObservationQualificationError(f"no_npz_band_files_found_in_scene_store:{auth_scene_id}")
            first_name = band_names[0]
            first_arr = _get_band(first_name)
        else:
            npz_cands = sorted(safe_dir.glob("*.npz"), key=lambda p: p.name)
            if not npz_cands:
                raise ObservationQualificationError(f"no_npz_band_files_found_in_scene_store:{auth_scene_id}")
            first_name = npz_cands[0].name
            first_arr = _get_band(first_name)
        if first_arr.size == 0:
            raise ObservationQualificationError(f"empty_or_all_nan_npz_band:{first_name}")
        band_valid = np.isfinite(first_arr)

    dm_name = "DATAMASK.npz" if _has_band("DATAMASK.npz") else ("dataMask.npz" if _has_band("dataMask.npz") else None)
    if dm_name is not None:
        dm_arr = _get_band(dm_name)
        if dm_arr.shape == band_valid.shape:
            band_valid = band_valid & (dm_arr > 0)

    auth_cloud: Optional[float] = None
    clear_valid = band_valid.copy()
    if _has_band("SCL.npz"):
        scl_arr = np.rint(_get_band("SCL.npz")).astype(np.int32)
        if scl_arr.shape == band_valid.shape:
            non_nodata = band_valid & (~np.isin(scl_arr, [-9999, 0, 1]))
            cloud_mask = np.isin(scl_arr, [3, 8, 9, 10])
            clear_valid = non_nodata & (~cloud_mask) & (scl_arr != 11)
            denom_mask = band_valid & (~np.isin(scl_arr, [-9999, 0]))
            auth_cloud = round(
                float(np.mean(cloud_mask[denom_mask])) if np.any(denom_mask) else 1.0,
                6,
            )
    if auth_cloud is None and _has_band("CLM.npz"):
        clm_arr = _get_band("CLM.npz")
        if clm_arr.shape == band_valid.shape:
            clm_cloud = np.isfinite(clm_arr) & (clm_arr > 0)
            clear_valid = clear_valid & (~clm_cloud)
            auth_cloud = round(
                float(np.mean(clm_cloud[band_valid])) if np.any(band_valid) else 1.0,
                6,
            )

    meta_cloud = _finite_float_or_none(meta.get("cloud_score"))
    if meta_cloud is not None:
        clamped_meta_cloud = round(max(0.0, min(1.0, meta_cloud)), 6)
        if auth_cloud is None:
            auth_cloud = clamped_meta_cloud
        elif _is_optical_source(source_norm):
            # Conservative fail-closed fusion: retain higher cloud contamination signal from either mask or metadata.json
            auth_cloud = max(auth_cloud, clamped_meta_cloud)

    if auth_cloud is None:
        if _is_optical_source(source_norm):
            raise ObservationQualificationError(
                "missing_mandatory_authoritative_qualification_metadata:optical_cloud_score_or_scl_clm_mask"
            )
        # Active microwave SAR penetrates cloud cover; radar scenes carry zero optical cloud occlusion.
        auth_cloud = 0.0

    disk_valid_frac = round(float(np.mean(clear_valid)), 6)
    meta_valid_frac = _finite_float_or_none(meta.get("valid_pixel_fraction"))
    auth_valid_frac = min(disk_valid_frac, meta_valid_frac) if meta_valid_frac is not None else disk_valid_frac

    derived_qual = round(max(0.0, min(1.0, (1.0 - float(auth_cloud)) * float(auth_valid_frac))), 6)
    meta_qual = _finite_float_or_none(meta.get("quality_score"))
    auth_qual = min(meta_qual, derived_qual) if meta_qual is not None else derived_qual

    res_m = _finite_float_or_none(
        meta.get("resolution_m")
        or meta.get("raw_resolution_m")
        or qualified_scene.get("resolution_m")
        or qualified_scene.get("raw_resolution_m")
    )
    if res_m is None:
        res_m = 10.0 if source_norm == "sentinel2" else 20.0

    return {
        "scene_id": auth_scene_id,
        "source": source_norm,
        "acquisition_time": auth_acq_dt.isoformat(),
        "geometry_hash": str(meta.get("geometry_hash") or "").strip() or None,
        "observation_role": str(meta.get("observation_role") or "").strip() or None,
        "crs": str(meta.get("crs") or qualified_scene.get("crs") or "EPSG:4326"),
        "transform": meta.get("transform"),
        "width": meta.get("width") if meta.get("width") is not None else int(band_valid.shape[1]),
        "height": meta.get("height") if meta.get("height") is not None else int(band_valid.shape[0]),
        "resolution_m": float(res_m),
        "cloud_score": float(auth_cloud),
        "valid_pixel_fraction": float(auth_valid_frac),
        "quality_score": float(auth_qual),
        "product_level": str(
            meta.get("product_level")
            or qualified_scene.get("product_level")
            or ("L2A" if source_norm == "sentinel2" else "GRD")
        ),
        "provider_product_id": meta.get("provider_product_id") or qualified_scene.get("provider_product_id"),
        "catalog_item_id": meta.get("catalog_item_id") or qualified_scene.get("catalog_item_id"),
        "authoritative_metadata_verified": True,
    }


def _record_visible_at_dt(
    rec: Mapping[str, Any],
    *,
    cutoff_dt: datetime,
    valid_keys: Tuple[str, ...],
    known_keys: Tuple[str, ...],
) -> bool:
    v_dt: Optional[datetime] = None
    for k in valid_keys:
        if rec.get(k) not in (None, ""):
            try:
                parsed = _parse_utc_iso(rec[k])
                v_dt = parsed.astimezone(timezone.utc) if parsed is not None else None
                break
            except Exception:
                return False
    k_dt: Optional[datetime] = None
    for k in known_keys:
        if rec.get(k) not in (None, ""):
            try:
                parsed = _parse_utc_iso(rec[k])
                k_dt = parsed.astimezone(timezone.utc) if parsed is not None else None
                break
            except Exception:
                return False
    if v_dt is not None and v_dt > cutoff_dt:
        return False
    eff_known = k_dt or v_dt
    if eff_known is not None and eff_known > cutoff_dt:
        return False
    return True


def load_canonical_plot_domain_context(
    artifacts_dir: Path,
    *,
    tenant_id: str,
    farm_id: str,
    plot_id: str,
    geometry_hash: str,
    as_of_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Load scoped weather, domain chronology, crop fusion, soil/crop/management & polygon identically (P2-02)."""
    from .domain_chronology import (
        build_domain_chronology,
        filter_domain_chronology_as_of,
        validate_domain_cache_scope,
    )
    from .independent_field_validation import build_soil_and_crop_context_from_domain

    base_dir = Path(artifacts_dir)
    t_id = str(tenant_id or "").strip()
    f_id = str(farm_id or "").strip()
    p_id = str(plot_id or "").strip()
    g_hash = str(geometry_hash or "").strip()
    eff_dt = (as_of_dt.astimezone(timezone.utc) if as_of_dt is not None else datetime.now(timezone.utc))

    scoped_report_dir = base_dir / "archive_pilot_reports" / t_id / f_id / p_id
    summary_path = scoped_report_dir / "historical_state_intelligence_summary.json"
    summary_data: Dict[str, Any] = {}
    if summary_path.is_file():
        try:
            loaded_sum = json.loads(summary_path.read_text(encoding="utf-8"))
            if (
                isinstance(loaded_sum, dict)
                and str(loaded_sum.get("tenant_id") or "").strip() == t_id
                and str(loaded_sum.get("farm_id") or "").strip() == f_id
                and str(loaded_sum.get("plot_id") or "").strip() == p_id
                and (
                    not loaded_sum.get("geometry_hash")
                    or str(loaded_sum.get("geometry_hash")).strip() == g_hash
                )
            ):
                summary_data = loaded_sum
        except Exception:
            summary_data = {}

    polygon_geojson: Optional[Dict[str, Any]] = (
        summary_data.get("polygon_geojson")
        if isinstance(summary_data.get("polygon_geojson"), dict)
        else None
    )
    crop_fusion: Optional[Dict[str, Any]] = (
        summary_data.get("crop_fusion")
        if isinstance(summary_data.get("crop_fusion"), dict)
        else None
    )

    daily_weather: Dict[str, Dict[str, Any]] = {}
    wx_path_used: Optional[Path] = None
    geom_wx_name = f"historical_weather_cache_{g_hash.replace(':', '_')}.json"
    for cand_wx in (scoped_report_dir / geom_wx_name, scoped_report_dir / "historical_weather_cache.json"):
        if not cand_wx.is_file():
            continue
        try:
            wc = json.loads(cand_wx.read_text(encoding="utf-8"))
            if not isinstance(wc, dict):
                continue
            if wc.get("tenant_id") and str(wc.get("tenant_id")).strip() != t_id:
                continue
            if wc.get("farm_id") and str(wc.get("farm_id")).strip() != f_id:
                continue
            if wc.get("plot_id") and str(wc.get("plot_id")).strip() != p_id:
                continue
            if wc.get("geometry_hash") and str(wc.get("geometry_hash")).strip() != g_hash:
                continue
            dw = wc.get("daily_weather")
            if isinstance(dw, dict) and dw:
                daily_weather = dict(dw)
                wx_path_used = cand_wx
                break
        except Exception:
            continue

    scoped_dom_path = canonical_domain_cache_path(
        base_dir,
        tenant_id=t_id,
        farm_id=f_id,
        plot_id=p_id,
        geometry_hash=g_hash,
    )
    dom_scope_ok = False
    dom_scope_reason = "domain_cache_absent"
    domain_chronology = None
    soil_context: Dict[str, Any] = {}
    crop_context: Dict[str, Any] = {
        "crop": "unknown",
        "crop_type": "unknown",
        "crop_identity_verified": False,
        "crop_coefficient": 0.80,
        "max_root_depth_cm": 75.0,
    }
    confirmed_management: List[Dict[str, Any]] = []
    crop_identity_verified = False
    crop_confirmed_at: Optional[str] = None
    crop_cycle_id: Optional[str] = None
    crop_season_id: Optional[str] = None
    crop_cycle_start: Optional[str] = None
    crop_cycle_end: Optional[str] = None

    if scoped_dom_path.is_file():
        try:
            raw_dom = json.loads(scoped_dom_path.read_text(encoding="utf-8"))
            dom_scope_ok, dom_scope_reason = validate_domain_cache_scope(
                raw_dom,
                expected_tenant_id=t_id,
                expected_farm_id=f_id,
                expected_plot_id=p_id,
                expected_geometry_hash=g_hash,
                geometry_hash_fn=compute_geometry_hash,
            )
            if dom_scope_ok and isinstance(raw_dom, dict):
                if polygon_geojson is None and isinstance((raw_dom.get("plot_doc") or {}).get("geoJson"), dict):
                    polygon_geojson = raw_dom["plot_doc"]["geoJson"]
                sa_tk = [
                    r for r in (raw_dom.get("soil_analyses") or [])
                    if isinstance(r, dict)
                    and _record_visible_at_dt(
                        r,
                        cutoff_dt=eff_dt,
                        valid_keys=("validFrom", "date", "sampledAt", "createdAt"),
                        known_keys=("knownFrom", "createdAt", "updatedAt"),
                    )
                ]
                _, dom_full = build_domain_chronology(
                    plot_id=p_id,
                    plot_doc=raw_dom.get("plot_doc"),
                    farm_doc=raw_dom.get("farm_doc"),
                    crop_cycles=raw_dom.get("crop_cycles"),
                    confirmed_crop_labels=raw_dom.get("confirmed_crop_labels"),
                    soil_analyses=sa_tk,
                    crop_tasks=raw_dom.get("crop_tasks"),
                    crop_observations=raw_dom.get("crop_observations"),
                    explicit_tenant_id=t_id,
                    tenant_provenance="local_domain_metadata_cache",
                    tenant_verified_at=raw_dom.get("tenant_verified_at"),
                )
                domain_chronology = filter_domain_chronology_as_of(
                    dom_full,
                    valid_time_T=eff_dt,
                    knowledge_cutoff_K=eff_dt,
                )
                dom_as_of = domain_chronology.as_of(eff_dt, knowledge_cutoff_K=eff_dt)

                def _sa_key(sa: Mapping[str, Any]) -> Tuple[float, float]:
                    v_raw = sa.get("validFrom") or sa.get("date") or sa.get("sampledAt") or sa.get("createdAt")
                    k_raw = sa.get("knownFrom") or sa.get("createdAt") or v_raw
                    v_ts = _parse_utc_iso(v_raw).timestamp() if v_raw and _parse_utc_iso(v_raw) else 0.0
                    k_ts = _parse_utc_iso(k_raw).timestamp() if k_raw and _parse_utc_iso(k_raw) else v_ts
                    return (v_ts, k_ts)

                latest_sa = sorted(sa_tk, key=_sa_key, reverse=True)[0] if sa_tk else None
                active_cycle = dom_as_of.get("active_crop_cycle")
                verified_crop = dom_as_of.get("verified_crop_code") if dom_as_of.get("crop_verified_as_of_k") else None
                soil_context, base_crop = build_soil_and_crop_context_from_domain(
                    plot_doc=raw_dom.get("plot_doc"),
                    soil_analysis=latest_sa,
                    crop_cycle=(
                        {
                            "cropCode": verified_crop,
                            "variety": (active_cycle or {}).get("variety"),
                            "stage": (active_cycle or {}).get("status"),
                        }
                        if verified_crop
                        else None
                    ),
                    fallback_crop="unknown",
                )
                if verified_crop:
                    crop_identity_verified = True
                    crop_confirmed_at = (
                        (active_cycle or {}).get("known_from")
                        or (active_cycle or {}).get("declared_at")
                        or getattr(domain_chronology.identity, "crop_declared_at", None)
                    )
                    active_cycle_id = str(
                        (active_cycle or {}).get("record_id")
                        or (active_cycle or {}).get("crop_cycle_id")
                        or (active_cycle or {}).get("cycle_id")
                        or (active_cycle or {}).get("crop_season_id")
                        or ""
                    ).strip()
                    crop_cycle_start = (active_cycle or {}).get("valid_from") or (active_cycle or {}).get("crop_cycle_start")
                    crop_cycle_end = (active_cycle or {}).get("valid_to") or (active_cycle or {}).get("crop_cycle_end")
                    crop_cycle_id = active_cycle_id or None
                    crop_season_id = active_cycle_id or None
                    crop_context = {
                        **base_crop,
                        "crop": verified_crop,
                        "crop_type": verified_crop,
                        "crop_identity_verified": True,
                        "crop_confirmed_at": crop_confirmed_at,
                        **(
                            {
                                "record_id": active_cycle_id,
                                "crop_cycle_id": active_cycle_id,
                                "crop_season_id": active_cycle_id,
                            }
                            if active_cycle_id
                            else {}
                        ),
                        **({"crop_cycle_start": crop_cycle_start} if crop_cycle_start is not None else {}),
                        **({"crop_cycle_end": crop_cycle_end} if crop_cycle_end is not None else {}),
                    }
                for m_rec in getattr(domain_chronology, "management_records", ()) or ():
                    m_dict = m_rec.to_dict() if hasattr(m_rec, "to_dict") else dict(m_rec)
                    if bool(m_dict.get("is_confirmed_execution")) and bool(m_dict.get("completed")):
                        confirmed_management.append({
                            "record_id": m_dict.get("record_id"),
                            "task_type": m_dict.get("task_type"),
                            "title": m_dict.get("title"),
                            "effective_start": m_dict.get("valid_from"),
                            "known_from": m_dict.get("known_from"),
                            "source": m_dict.get("source"),
                            "completed": True,
                            "is_confirmed_execution": True,
                        })
        except Exception:
            dom_scope_ok = False
            dom_scope_reason = "domain_cache_parse_error"

    return {
        "tenant_id": t_id,
        "farm_id": f_id,
        "plot_id": p_id,
        "geometry_hash": g_hash,
        "polygon_geojson": polygon_geojson,
        "daily_weather": daily_weather,
        "weather_cache_path": str(wx_path_used) if wx_path_used else None,
        "domain_cache_path": str(scoped_dom_path) if scoped_dom_path.is_file() else None,
        "domain_cache_scope_verified": dom_scope_ok,
        "domain_cache_scope_reason": dom_scope_reason,
        "domain_chronology": domain_chronology,
        "crop_fusion": crop_fusion,
        "crop_context": crop_context,
        "soil_context": soil_context,
        "confirmed_management": confirmed_management,
        "crop_identity_verified": crop_identity_verified,
        "crop_confirmed_at": crop_confirmed_at,
        "crop_cycle_id": crop_cycle_id,
        "crop_season_id": crop_season_id,
        "crop_cycle_start": crop_cycle_start,
        "crop_cycle_end": crop_cycle_end,
    }


class CanonicalForecastIssuanceService:
    """Single canonical V4 prospective forecast issuance service shared by API and archive pilot (P2-02)."""

    def __init__(
        self,
        *,
        artifacts_dir: Path,
        worldline: CanonicalWorldlineService,
        ledger: Optional[ProspectiveForecastLedger] = None,
        reconstructor: Optional[HistoricalStateReconstructor] = None,
        scene_store: Any = None,
    ) -> None:
        self.artifacts_dir = Path(artifacts_dir)
        self.worldline = worldline
        self.scene_store = scene_store
        if ledger is not None:
            if not bool(ledger.require_worldline_proof):
                raise ObservationQualificationError(
                    "CanonicalForecastIssuanceService requires ledger.require_worldline_proof=True"
                )
            self.ledger = ledger
        else:
            self.ledger = ProspectiveForecastLedger(
                self.artifacts_dir / "prospective_forecast_ledger",
                require_worldline_proof=True,
                enforce_server_issuance_clock=True,
            )
        self.reconstructor = reconstructor or HistoricalStateReconstructor(
            worldline=self.worldline,
            checkpoint_root=self.artifacts_dir / "historical_intelligence_checkpoints",
            scene_store=self.scene_store,
        )

    def issue_canonical_prospective_forecasts(
        self,
        *,
        tenant_id: str,
        farm_id: str,
        plot_id: str,
        geometry_hash: str,
        namespace: str = "default",
        forecast_horizons_days: Sequence[int] = (7, 14, 30),
        polygon_geojson: Optional[Dict[str, Any]] = None,
        daily_weather: Optional[Dict[str, Dict[str, Any]]] = None,
        crop_context: Optional[Dict[str, Any]] = None,
        soil_context: Optional[Dict[str, Any]] = None,
        management_events: Optional[List[Any]] = None,
        crop_fusion: Optional[Dict[str, Any]] = None,
        domain_chronology: Optional[Any] = None,
        server_now_override: Optional[datetime] = None,
        strict_weather_availability: bool = True,
        enforce_weather_publication_lag: bool = True,
        forecast_id_prefix: str = "canon",
        skip_reconstruct_if_fresh: bool = False,
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Load canonical scoped context, run strict-causal reconstruction, and record V4 issuances."""
        p_id = str(plot_id or "").strip()
        t_id = str(tenant_id or "").strip()
        f_id = str(farm_id or "").strip()
        g_hash = str(geometry_hash or "").strip()
        if not p_id or not t_id or not f_id or not g_hash:
            raise ProspectiveLedgerError(
                f"complete_4part_scope_required:tenant_id={t_id},farm_id={f_id},plot_id={p_id},geometry_hash={g_hash}"
            )

        # P1-01: ALWAYS derive issuance timestamp from server UTC clock (never caller as_of_time)
        issue_dt = (
            server_now_override.astimezone(timezone.utc)
            if server_now_override is not None
            else datetime.now(timezone.utc)
        )
        issue_iso = issue_dt.isoformat()

        canon_ctx = load_canonical_plot_domain_context(
            self.artifacts_dir,
            tenant_id=t_id,
            farm_id=f_id,
            plot_id=p_id,
            geometry_hash=g_hash,
            as_of_dt=issue_dt,
        )
        eff_poly = polygon_geojson if polygon_geojson is not None else canon_ctx["polygon_geojson"]
        eff_weather = daily_weather if daily_weather is not None else canon_ctx["daily_weather"]
        eff_crop = crop_context if crop_context is not None else canon_ctx["crop_context"]
        eff_soil = soil_context if soil_context is not None else canon_ctx["soil_context"]
        eff_mgmt = management_events if management_events is not None else canon_ctx["confirmed_management"]
        eff_fusion = crop_fusion if crop_fusion is not None else canon_ctx["crop_fusion"]
        eff_chron = domain_chronology if domain_chronology is not None else canon_ctx["domain_chronology"]

        # P1-04 / V4-P1-03: Live prospective forecasts enforce both publication lag and strict `available_at`
        if not skip_reconstruct_if_fresh:
            recon_fn = self.reconstructor.reconstruct
            recon_kwargs: Dict[str, Any] = {
                "plot_id": p_id,
                "geometry_hash": g_hash,
                "tenant_id": t_id,
                "namespace": namespace,
                "valid_time_T": issue_iso,
                "knowledge_cutoff_K": issue_iso,
                "daily_weather": eff_weather,
                "crop_context": eff_crop,
                "soil_context": eff_soil,
                "management_events": eff_mgmt,
                "polygon_geojson": eff_poly,
                "emit_worldline_posterior": False,
                "crop_fusion": eff_fusion,
                "domain_chronology": eff_chron,
                "enforce_weather_publication_lag": bool(enforce_weather_publication_lag),
                "strict_weather_availability": bool(strict_weather_availability),
            }
            if _supports_kwarg(recon_fn, "farm_id"):
                recon_kwargs["farm_id"] = f_id
            if fencing_guard is not None:
                if _supports_kwarg(recon_fn, "fencing_guard"):
                    recon_kwargs["fencing_guard"] = fencing_guard
                else:
                    resolve_and_validate_fencing_generation(
                        fencing_guard=fencing_guard,
                        fencing_generation=fencing_generation,
                        expected_scope_hash=_compute_expected_scope_hash(
                            tenant_id=t_id,
                            farm_id=f_id,
                            plot_id=p_id,
                            geometry_hash=g_hash,
                            namespace=namespace,
                        ),
                    )
            if fencing_generation is not None and _supports_kwarg(recon_fn, "fencing_generation"):
                recon_kwargs["fencing_generation"] = fencing_generation
            recon_fn(**recon_kwargs)
        query_fn = self.reconstructor.query_as_of
        query_kwargs: Dict[str, Any] = {
            "plot_id": p_id,
            "geometry_hash": g_hash,
            "valid_time_T": issue_iso,
            "knowledge_cutoff_K": issue_iso,
            "tenant_id": t_id,
            "namespace": namespace,
            "daily_weather": eff_weather,
            "crop_context": eff_crop,
            "soil_context": eff_soil,
            "management_events": eff_mgmt,
            "polygon_geojson": eff_poly,
            "forecast_horizons_days": forecast_horizons_days,
            "crop_fusion": eff_fusion,
            "domain_chronology": eff_chron,
            "enforce_weather_publication_lag": bool(enforce_weather_publication_lag),
            "strict_weather_availability": bool(strict_weather_availability),
        }
        if _supports_kwarg(query_fn, "farm_id"):
            query_kwargs["farm_id"] = f_id
        q_out = query_fn(**query_kwargs)

        cycle_id = f"{p_id}_{issue_dt.strftime('%Y%m%dT%H%M%SZ')}"
        prefix_clean = str(forecast_id_prefix or "canon").strip() or "canon"
        issued_ids: List[str] = []
        duplicate_ids: List[str] = []
        crop_post_payload = dict(q_out.get("crop_context_as_of") or {})

        # V44-B: Embed canonical crop-cycle binding (record_id -> crop_cycle_id == crop_season_id,
        # crop_confirmed_at, crop_cycle_start, crop_cycle_end, crop_identity_verified) frozen at issuance.
        chron_binding: Dict[str, Any] = {}
        if eff_chron is not None and hasattr(eff_chron, "as_of"):
            try:
                dom_as_of_iss = eff_chron.as_of(issue_dt, knowledge_cutoff_K=issue_dt)
            except Exception:
                dom_as_of_iss = {}
            active_cyc = dom_as_of_iss.get("active_crop_cycle") if isinstance(dom_as_of_iss, Mapping) else None
            if isinstance(active_cyc, Mapping):
                active_rec_id = str(
                    active_cyc.get("record_id")
                    or active_cyc.get("crop_cycle_id")
                    or active_cyc.get("cycle_id")
                    or active_cyc.get("crop_season_id")
                    or ""
                ).strip()
                matched_iv = next(
                    (
                        iv
                        for iv in (getattr(eff_chron, "crop_intervals", ()) or ())
                        if hasattr(iv, "to_canonical_issuance_binding")
                        and str(getattr(iv, "record_id", "") or "").strip() == active_rec_id
                    ),
                    None,
                )
                if matched_iv is not None:
                    chron_binding = dict(matched_iv.to_canonical_issuance_binding())
                else:
                    chron_binding = {
                        "record_id": active_rec_id,
                        "crop_cycle_id": active_rec_id,
                        "crop_season_id": active_rec_id,
                        "crop_identity_verified": bool(
                            dom_as_of_iss.get("crop_verified_as_of_k")
                            and active_cyc.get("verified")
                            and active_cyc.get("confirmed")
                            and not active_cyc.get("synthetic_rejected")
                        ),
                        "crop_confirmed_at": (
                            active_cyc.get("known_from")
                            or active_cyc.get("declared_at")
                            or getattr(getattr(eff_chron, "identity", None), "crop_declared_at", None)
                        ),
                        "crop_cycle_start": active_cyc.get("valid_from") or active_cyc.get("crop_cycle_start"),
                        "crop_cycle_end": active_cyc.get("valid_to") or active_cyc.get("crop_cycle_end"),
                    }

        eff_crop_map = eff_crop if isinstance(eff_crop, Mapping) else {}
        resolved_cycle_id = str(
            crop_post_payload.get("record_id")
            or crop_post_payload.get("crop_cycle_id")
            or crop_post_payload.get("crop_season_id")
            or crop_post_payload.get("cycle_id")
            or chron_binding.get("record_id")
            or chron_binding.get("crop_cycle_id")
            or eff_crop_map.get("record_id")
            or eff_crop_map.get("crop_cycle_id")
            or eff_crop_map.get("cycle_id")
            or eff_crop_map.get("crop_season_id")
            or canon_ctx.get("crop_cycle_id")
            or canon_ctx.get("crop_season_id")
            or ""
        ).strip()
        if resolved_cycle_id:
            crop_post_payload.setdefault("record_id", resolved_cycle_id)
            crop_post_payload["crop_cycle_id"] = resolved_cycle_id
            crop_post_payload["crop_season_id"] = resolved_cycle_id

        resolved_confirmed_at = (
            crop_post_payload.get("crop_confirmed_at")
            or chron_binding.get("crop_confirmed_at")
            or eff_crop_map.get("crop_confirmed_at")
            or eff_crop_map.get("known_from")
            or eff_crop_map.get("declared_at")
            or canon_ctx.get("crop_confirmed_at")
        )
        if resolved_confirmed_at is not None and str(resolved_confirmed_at).strip() != "":
            crop_post_payload["crop_confirmed_at"] = resolved_confirmed_at

        resolved_cycle_start = (
            crop_post_payload.get("crop_cycle_start")
            or chron_binding.get("crop_cycle_start")
            or eff_crop_map.get("crop_cycle_start")
            or eff_crop_map.get("valid_from")
            or eff_crop_map.get("season_start")
            or canon_ctx.get("crop_cycle_start")
        )
        if resolved_cycle_start is not None and str(resolved_cycle_start).strip() != "":
            crop_post_payload["crop_cycle_start"] = resolved_cycle_start

        resolved_cycle_end = (
            crop_post_payload.get("crop_cycle_end")
            or chron_binding.get("crop_cycle_end")
            or eff_crop_map.get("crop_cycle_end")
            or eff_crop_map.get("valid_to")
            or eff_crop_map.get("season_end")
            or canon_ctx.get("crop_cycle_end")
        )
        if resolved_cycle_end is not None and str(resolved_cycle_end).strip() != "":
            crop_post_payload["crop_cycle_end"] = resolved_cycle_end

        if "crop_identity_verified" not in crop_post_payload:
            if "crop_identity_verified" in chron_binding:
                crop_post_payload["crop_identity_verified"] = bool(chron_binding["crop_identity_verified"])
            elif "crop_identity_verified" in eff_crop_map:
                crop_post_payload["crop_identity_verified"] = bool(eff_crop_map["crop_identity_verified"])
            else:
                crop_post_payload["crop_identity_verified"] = bool(canon_ctx.get("crop_identity_verified", False))
        elif eff_chron is None and not crop_post_payload.get("crop_identity_verified") and eff_crop_map.get("crop_identity_verified"):
            crop_post_payload["crop_identity_verified"] = True

        for fc_entry in q_out.get("causal_forecasts") or []:
            h_days = int(fc_entry.get("horizon_days") or 0)
            target_iso = str(fc_entry.get("target_valid_time") or "")
            if h_days < 1 or not target_iso:
                continue
            fid = f"{prefix_clean}_{p_id}_{issue_dt.strftime('%Y%m%dT%H%M%SZ')}_h{h_days}"
            try:
                self.ledger.record_forecast_issuance(
                    forecast_id=fid,
                    plot_id=p_id,
                    tenant_id=t_id,
                    farm_id=f_id,
                    geometry_hash=g_hash,
                    issued_at=issue_iso,
                    knowledge_cutoff_time=str(q_out.get("knowledge_cutoff_K") or issue_iso),
                    target_valid_time=target_iso,
                    target_window_start=fc_entry.get("target_window_start"),
                    target_window_end=fc_entry.get("target_window_end"),
                    issuance_cycle_id=cycle_id,
                    horizon_days=h_days,
                    model_version=str(q_out.get("model_version") or ""),
                    calibration_version=str(q_out.get("calibration_version") or ""),
                    state_schema_version="asmae_state_v1_13",
                    input_manifest_hash=str(q_out.get("input_manifest_hash") or ""),
                    observation_lineage_hash=str(q_out.get("observation_lineage_hash") or ""),
                    crop_chronology_hash=str(q_out.get("crop_chronology_hash") or ""),
                    weather_lineage_hash=str(q_out.get("weather_lineage_hash") or ""),
                    specialist_config_hash=str(q_out.get("specialist_config_hash") or ""),
                    complete_model_state={
                        "state_means": q_out.get("state_means") or {},
                        "state_stds": q_out.get("state_stds") or {},
                        "predicted_states": fc_entry.get("predicted_states") or {},
                        "predicted_state_stds": fc_entry.get("predicted_state_stds") or {},
                        "spatial_forecast_surfaces": fc_entry.get("spatial_forecast_surfaces") or [],
                    },
                    crop_posterior=crop_post_payload,
                    weather_forecast=fc_entry.get("weather_forecast") or {},
                    channel_calibration=q_out.get("channel_calibration") or {},
                    specialist_outputs=q_out.get("cross_layer_pre_priors") or {},
                    bma_weights=fc_entry.get("bma_weights") or {"asmae_causal_calibrated": 1.0},
                    predicted_channels=fc_entry.get("predicted_channels") or {},
                    allow_historical_backtest=False,
                    enforce_server_clock=True,
                    server_now_override=issue_dt,
                    fencing_guard=fencing_guard,
                    fencing_generation=fencing_generation,
                )
                issued_ids.append(fid)
            except ImmutableIssuanceError:
                duplicate_ids.append(fid)

        return {
            "issued_at": issue_iso,
            "issuance_cycle_id": cycle_id,
            "issued_forecast_ids": issued_ids,
            "duplicate_skipped_ids": duplicate_ids,
            "weather_provenance_summary": q_out.get("weather_provenance_summary") or {},
            "domain_context_summary": {
                "weather_cache_path": canon_ctx["weather_cache_path"],
                "domain_cache_path": canon_ctx["domain_cache_path"],
                "domain_cache_scope_verified": canon_ctx["domain_cache_scope_verified"],
                "weather_day_count": len(eff_weather or {}),
                "confirmed_management_count": len(eff_mgmt or []),
                "crop_identity_verified": bool(crop_post_payload.get("crop_identity_verified")),
            },
        }


class ProspectiveObservationScoringPipeline:
    """End-to-end prospective observation ingestion, scoring, and qualification pipeline."""

    def __init__(
        self,
        *,
        worldline: CanonicalWorldlineService,
        ledger: Optional[ProspectiveForecastLedger] = None,
        ledger_root: Optional[Path] = None,
        scene_store: Any = None,
        reconstructor: Optional[HistoricalStateReconstructor] = None,
        artifacts_dir: Optional[Path] = None,
    ) -> None:
        if worldline is None:
            raise ValueError("worldline is required for ProspectiveObservationScoringPipeline")
        self.worldline = worldline
        self.artifacts_dir = (
            Path(artifacts_dir)
            if artifacts_dir is not None
            else self.worldline.root.parent
        )
        if ledger is not None:
            if not bool(ledger.require_worldline_proof):
                raise ObservationQualificationError(
                    "ProspectiveObservationScoringPipeline requires ledger.require_worldline_proof=True"
                )
            self.ledger = ledger
        else:
            eff_root = Path(ledger_root) if ledger_root is not None else (self.artifacts_dir / "prospective_forecast_ledger")
            self.ledger = ProspectiveForecastLedger(
                eff_root,
                require_worldline_proof=True,
                enforce_server_issuance_clock=True,
            )
        self.scene_store = scene_store
        self.reconstructor = reconstructor

    @staticmethod
    def _validate_physical_source_and_quality(
        meta: Mapping[str, Any],
        *,
        authority_fallback: str = "",
        require_mandatory_metrics: bool = True,
    ) -> Tuple[str, Optional[float], Optional[float], Optional[float]]:
        source_raw = str(meta.get("source") or authority_fallback or "").strip().lower()
        role_raw = str(meta.get("observation_role") or "").strip().lower()
        if not source_raw:
            raise ObservationQualificationError("missing_physical_observation_source")
        if any(bad in source_raw for bad in _DISALLOWED_SYNTHETIC_SOURCES) or any(
            bad in role_raw for bad in _DISALLOWED_SYNTHETIC_SOURCES
        ):
            raise ObservationQualificationError(f"synthetic_or_disallowed_source:{source_raw}")
        if not any(src in source_raw for src in _ADMITTED_PHYSICAL_SOURCES):
            raise ObservationQualificationError(f"unrecognized_physical_source:{source_raw}")

        is_probe = any(k in source_raw for k in ("probe", "sensor"))
        cloud = _finite_float_or_none(meta.get("cloud_score"))
        valid_frac = _finite_float_or_none(meta.get("valid_pixel_fraction"))
        qual = _finite_float_or_none(meta.get("quality_score"))
        if not is_probe:
            if require_mandatory_metrics:
                if valid_frac is None:
                    raise ObservationQualificationError(
                        "missing_mandatory_authoritative_qualification_metadata:valid_pixel_fraction"
                    )
                if qual is None:
                    raise ObservationQualificationError(
                        "missing_mandatory_authoritative_qualification_metadata:quality_score"
                    )
                if _is_optical_source(source_raw) and cloud is None:
                    raise ObservationQualificationError(
                        "missing_mandatory_authoritative_qualification_metadata:cloud_score"
                    )
            if cloud is not None and cloud > 0.35:
                raise ObservationQualificationError(f"cloud_score_exceeded:{cloud}")
            if valid_frac is not None and valid_frac < 0.50:
                raise ObservationQualificationError(f"valid_pixel_fraction_too_low:{valid_frac}")
            if qual is not None and qual < 0.40:
                raise ObservationQualificationError(f"quality_score_below_gate:{qual}")
        return source_raw, cloud, valid_frac, qual

    @staticmethod
    def _verify_and_hash_scene_rasters(
        *,
        qualified_scene: Mapping[str, Any],
        scene_store: Any,
        plot_id: str,
        source_raw: str,
    ) -> Tuple[str, Path]:
        """Compute canonical sha256:<hex> directly over decoded .npz raster band arrays on disk."""
        caller_hash_raw = str(
            qualified_scene.get("source_content_hash")
            or qualified_scene.get("content_hash")
            or ""
        ).strip()
        if caller_hash_raw:
            lower_h = caller_hash_raw.lower()
            if lower_h in {"hash_mock", "mock", "unverified"} or "mock" in lower_h:
                raise ObservationQualificationError(f"rejected_mock_source_content_hash:{caller_hash_raw}")
            if not _is_valid_sha256_hex(_strip_sha256_prefix(caller_hash_raw)):
                raise ObservationQualificationError(f"malformed_source_content_hash:{caller_hash_raw}")

        computed_hash, safe_dir, _ = load_and_hash_scene_rasters_atomic(
            scene_store, plot_id, qualified_scene, source_raw=source_raw,
        )
        computed_hex = _strip_sha256_prefix(computed_hash)
        if caller_hash_raw and _strip_sha256_prefix(caller_hash_raw) != computed_hex:
            raise ObservationQualificationError(
                f"source_content_hash_mismatch_against_on_disk_rasters:{caller_hash_raw}!={computed_hash}"
            )
        return computed_hash, safe_dir

    def admit_verified_scene_to_worldline(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        geometry_hash: str,
        qualified_scene: Mapping[str, Any],
        polygon_geojson: Optional[Dict[str, Any]] = None,
        namespace: str = "default",
        farm_id: Optional[str] = None,
        scene_store: Any = None,
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Single canonical physical observation qualification, atomic raster binding, and worldline commit (V4-P1-02)."""
        forbidden_caller_keys = {"y_obs", "forged_y_obs", "obs_committed_at", "committed_at"}
        if not isinstance(qualified_scene, Mapping):
            raise ObservationQualificationError("qualified_scene_must_be_mapping")
        bad_scene_keys = forbidden_caller_keys.intersection(qualified_scene.keys())
        if bad_scene_keys:
            raise ObservationQualificationError(
                f"caller_forged_y_obs_or_commit_time_rejected:{sorted(bad_scene_keys)}"
            )

        p_id = str(plot_id or "").strip()
        t_id = str(tenant_id or "").strip()
        f_id = str(farm_id or "").strip() or None
        g_hash = str(geometry_hash or "").strip()
        if not p_id or not t_id or not g_hash:
            raise ProspectiveLedgerError(
                f"complete_scope_required_for_admission:tenant_id={t_id},plot_id={p_id},geometry_hash={g_hash}"
            )

        if polygon_geojson is not None and g_hash.startswith("sha256:") and _is_valid_sha256_hex(g_hash[7:]):
            computed_geom = compute_geometry_hash(polygon_geojson)
            if computed_geom != g_hash:
                raise ObservationQualificationError(
                    f"polygon_geojson_hash_mismatch:{computed_geom}!={g_hash}"
                )

        sc_geom = str(qualified_scene.get("geometry_hash") or "").strip()
        if sc_geom and sc_geom != g_hash:
            raise ObservationQualificationError(f"geometry_hash_mismatch:{sc_geom}!={g_hash}")

        caller_sid = str(qualified_scene.get("scene_id") or "").strip()
        if not caller_sid:
            raise ObservationQualificationError("qualified_scene_missing_scene_id")

        # Reject synthetic/mock sources or roles immediately
        caller_src_raw = str(qualified_scene.get("source") or qualified_scene.get("sensor") or "").strip().lower()
        caller_role_raw = str(qualified_scene.get("observation_role") or "").strip().lower()
        if any(bad in caller_src_raw for bad in _DISALLOWED_SYNTHETIC_SOURCES) or any(
            bad in caller_role_raw for bad in _DISALLOWED_SYNTHETIC_SOURCES
        ):
            raise ObservationQualificationError(
                f"synthetic_or_disallowed_source:{caller_src_raw or caller_role_raw}"
            )

        # Reject mock / malformed caller hash immediately
        caller_hash_raw = str(
            qualified_scene.get("source_content_hash")
            or qualified_scene.get("content_hash")
            or ""
        ).strip()
        if caller_hash_raw:
            lower_h = caller_hash_raw.lower()
            if lower_h in {"hash_mock", "mock", "unverified"} or "mock" in lower_h:
                raise ObservationQualificationError(f"rejected_mock_source_content_hash:{caller_hash_raw}")
            if not _is_valid_sha256_hex(_strip_sha256_prefix(caller_hash_raw)):
                raise ObservationQualificationError(f"malformed_source_content_hash:{caller_hash_raw}")

        eff_scene_store = scene_store if scene_store is not None else self.scene_store
        if eff_scene_store is None and self.reconstructor is not None:
            eff_scene_store = self.reconstructor.scene_store
        if (
            eff_scene_store is None
            or not hasattr(eff_scene_store, "base_dir")
            or not hasattr(eff_scene_store, "raster_store")
        ):
            raise ObservationQualificationError("scene_store_with_raster_store_required_for_qualified_scene")

        # P1-02 / V4.1: Atomically load & hash all on-disk .npz bands ONCE (zero TOCTOU)
        computed_hash, safe_dir, loaded_bands = load_and_hash_scene_rasters_atomic(
            eff_scene_store,
            p_id,
            dict(qualified_scene),
        )
        computed_hex = _strip_sha256_prefix(computed_hash)
        if caller_hash_raw and _strip_sha256_prefix(caller_hash_raw) != computed_hex:
            raise ObservationQualificationError(
                f"source_content_hash_mismatch_against_on_disk_rasters:{caller_hash_raw}!={computed_hash}"
            )

        # P1-03: Derive authoritative metadata & masks directly from metadata.json + verified in-memory bands
        auth_meta = _resolve_authoritative_scene_metadata(
            safe_dir,
            eff_scene_store,
            qualified_scene,
            preloaded_bands=loaded_bands,
        )
        disk_geom = str(auth_meta.get("geometry_hash") or "").strip()
        if disk_geom and disk_geom != g_hash:
            raise ObservationQualificationError(f"geometry_hash_mismatch:{disk_geom}!={g_hash}")

        source_raw, cloud, valid_frac, qual = self._validate_physical_source_and_quality(
            auth_meta,
            require_mandatory_metrics=True,
        )
        acq_iso = auth_meta["acquisition_time"]
        scene_id = auth_meta["scene_id"]

        # Re-verify required physical sensor bands are present in the atomically hashed band map
        if _sensor_family(source_raw) == "sentinel2":
            if "B04.npz" not in loaded_bands or "B08.npz" not in loaded_bands:
                raise ObservationQualificationError(f"missing_required_s2_npz_bands:{scene_id}")
        elif _sensor_family(source_raw) == "sentinel1":
            if "VV.npz" not in loaded_bands:
                raise ObservationQualificationError(f"missing_required_s1_vv_npz_band:{scene_id}")

        # Extract physical channel values strictly from the verified in-memory band arrays (metrics={})
        can_grid = build_canonical_parcel_grid(polygon_geojson) if polygon_geojson else None
        atomic_store = _AtomicPreloadedSceneStore(
            base_dir=eff_scene_store.base_dir,
            loaded_bands=loaded_bands,
            safe_dir=safe_dir,
        )
        raster_probe_record = {
            "scene_id": scene_id,
            "provider_product_id": auth_meta.get("provider_product_id") or safe_dir.name,
            "catalog_item_id": auth_meta.get("catalog_item_id"),
            "source": source_raw,
            "acquisition_time": acq_iso,
            "source_content_hash": computed_hash,
            "metrics": {},
        }
        extracted_raw, _ = _load_scene_raster_observations(
            raster_probe_record,
            atomic_store,
            p_id,
            polygon_geojson,
            canonical_grid=can_grid,
            return_grids=True,
        )
        extracted_channels = {
            str(k): float(v)
            for k, v in (extracted_raw or {}).items()
            if _finite_float_or_none(v) is not None
        }
        if not extracted_channels:
            raise ObservationQualificationError(
                f"no_valid_physical_raster_observations_extracted:{scene_id}"
            )

        # Worldline idempotency on (scene_id, geometry_hash, source_content_hash) + conflict detection
        existing_events = self.worldline.load_all_events(
            plot_id=p_id,
            tenant_id=t_id,
            namespace=namespace,
            fail_on_corrupt=True,
        )
        matched_existing: Optional[Dict[str, Any]] = None
        for ev in existing_events:
            if str(ev.get("event_type") or "") != "OBSERVATION_QUALIFIED":
                continue
            oq_ev = (ev.get("payload") or {}).get("observation_qualified") or {}
            ev_sid = str(oq_ev.get("scene_id") or "").strip()
            ev_gh = str(oq_ev.get("geometry_hash") or "").strip()
            if ev_sid == scene_id and ev_gh == g_hash:
                ev_ch_raw = str(oq_ev.get("source_content_hash") or ev.get("evidence_set_hash") or "").strip()
                ev_ch_hex = _strip_sha256_prefix(ev_ch_raw)
                if ev_ch_hex and ev_ch_hex != computed_hex:
                    raise ObservationQualificationError(
                        f"conflicting_source_content_hash_for_committed_scene:{scene_id}:"
                        f"existing={ev_ch_raw},new={computed_hash}"
                    )
                matched_existing = ev
                break

        expected_scope_hash = _compute_expected_scope_hash(
            tenant_id=t_id,
            farm_id=f_id,
            plot_id=p_id,
            geometry_hash=g_hash,
            namespace=namespace,
        )
        if matched_existing is not None:
            if fencing_guard is not None or fencing_generation is not None:
                resolve_and_validate_fencing_generation(
                    fencing_guard=fencing_guard,
                    fencing_generation=fencing_generation,
                    expected_scope_hash=expected_scope_hash,
                )
            already_committed = True
            committed_event = matched_existing
        else:
            already_committed = False
            assert cloud is not None and qual is not None and valid_frac is not None
            verified_metrics = {f"{ch}_mean": round(val, 6) for ch, val in sorted(extracted_channels.items())}
            oq_payload = {
                "schema_version": "observation_qualified_v1",
                "observation_role": "qualified_satellite_observation",
                "geometry_hash": g_hash,
                "scene_id": scene_id,
                "source": source_raw,
                "product_level": str(auth_meta["product_level"]),
                "acquisition_time": acq_iso,
                "cloud_score": float(cloud),
                "quality_score": float(qual),
                "valid_pixel_fraction": float(valid_frac),
                "raw_resolution_m": float(auth_meta["resolution_m"]),
                "crs": str(auth_meta["crs"]),
                "authoritative_metadata_verified": True,
                "source_content_hash": computed_hash,
                "metrics": verified_metrics,
            }
            proposal = WorldlineEventProposal(
                event_type="OBSERVATION_QUALIFIED",
                geometry_version=g_hash,
                evidence_set_hash=computed_hash,
                payload={"observation_qualified": oq_payload},
                model_version="asmae_archive_observation_v1",
                calibration_version="unassimilated_observation_v1",
                authority_contract_version="auth_prospective_pipeline_v4",
                authority_ref=f"verified_scene_store:{source_raw}",
                state_schema_version="observation_qualified_v1",
                observation_or_valid_time=acq_iso,
            )
            # V42-P1-03 / V45-D: Commit-boundary fencing guard & 5-tuple scope forwarded into worldline commit
            commit_fn = self.worldline.commit_proposal
            commit_kwargs: Dict[str, Any] = {
                "plot_id": p_id,
                "proposal": proposal,
                "tenant_id": t_id,
                "namespace": namespace,
                "effective_at": acq_iso,
            }
            if f_id is not None and _supports_kwarg(commit_fn, "farm_id"):
                commit_kwargs["farm_id"] = f_id
            if _supports_kwarg(commit_fn, "geometry_hash"):
                commit_kwargs["geometry_hash"] = g_hash
            supports_guard = _supports_kwarg(commit_fn, "fencing_guard")
            supports_gen = _supports_kwarg(commit_fn, "fencing_generation")
            if fencing_guard is not None and supports_guard:
                commit_kwargs["fencing_guard"] = fencing_guard
            if fencing_generation is not None and supports_gen:
                commit_kwargs["fencing_generation"] = fencing_generation
            if (fencing_guard is not None and not supports_guard) or (
                fencing_generation is not None and not supports_gen
            ):
                resolve_and_validate_fencing_generation(
                    fencing_guard=fencing_guard,
                    fencing_generation=fencing_generation,
                    expected_scope_hash=expected_scope_hash,
                )
            committed_event = commit_fn(**commit_kwargs)

        return {
            "event_id": str(committed_event.get("event_id") or ""),
            "committed_event": committed_event,
            "committed_at": str(committed_event.get("committed_at") or ""),
            "already_committed": already_committed,
            "scene_id": scene_id,
            "source": source_raw,
            "acquisition_time": acq_iso,
            "source_content_hash": computed_hash,
            "extracted_channels": extracted_channels,
            "authoritative_metadata": auth_meta,
        }

    def commit_verified_observation(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        geometry_hash: str,
        qualified_scene: Mapping[str, Any],
        polygon_geojson: Optional[Dict[str, Any]] = None,
        namespace: str = "default",
        farm_id: Optional[str] = None,
        scene_store: Any = None,
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Delegate verified observation admission to the single canonical admit_verified_scene_to_worldline path."""
        return self.admit_verified_scene_to_worldline(
            plot_id=plot_id,
            tenant_id=tenant_id,
            geometry_hash=geometry_hash,
            qualified_scene=qualified_scene,
            polygon_geojson=polygon_geojson,
            namespace=namespace,
            farm_id=farm_id,
            scene_store=scene_store,
            fencing_guard=fencing_guard,
            fencing_generation=fencing_generation,
        )

    def ingest_and_score_observation(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: str,
        geometry_hash: str,
        polygon_geojson: Optional[Dict[str, Any]] = None,
        namespace: str = "default",
        observation_event_id: Optional[str] = None,
        qualified_scene: Optional[Mapping[str, Any]] = None,
        scene_store: Any = None,
        as_of_time: Optional[str] = None,
        prediction_source: str = "calibrated",
        issue_next_forecasts: bool = False,
        reconstructor: Optional[HistoricalStateReconstructor] = None,
        daily_weather: Optional[Dict[str, Dict[str, Any]]] = None,
        crop_context: Optional[Dict[str, Any]] = None,
        soil_context: Optional[Dict[str, Any]] = None,
        management_events: Optional[List[Any]] = None,
        crop_fusion: Optional[Dict[str, Any]] = None,
        domain_chronology: Optional[Any] = None,
        forecast_horizons_days: Sequence[int] = (7, 14, 30),
        crop_identity_verified: Optional[bool] = None,
        crop_confirmed_at: Optional[str] = None,
        strict_weather_availability: bool = True,
        enforce_weather_publication_lag: bool = True,
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
        **extra_kwargs: Any,
    ) -> Dict[str, Any]:
        """Authoritatively ingest/verify a physical observation, score matching forecasts, and update qualification."""
        forbidden_caller_keys = {"y_obs", "forged_y_obs", "obs_committed_at", "committed_at"}
        bad_extra = forbidden_caller_keys.intersection(extra_kwargs.keys())
        if bad_extra:
            raise ObservationQualificationError(
                f"caller_forged_observation_fields_rejected:{sorted(bad_extra)}"
            )
        if extra_kwargs:
            raise TypeError(f"Unexpected keyword arguments: {sorted(extra_kwargs.keys())}")

        p_id = str(plot_id or "").strip()
        t_id = str(tenant_id or "").strip()
        f_id = str(farm_id or "").strip()
        g_hash = str(geometry_hash or "").strip()
        if not p_id or not t_id or not f_id or not g_hash:
            raise ProspectiveLedgerError(
                f"complete_4part_scope_required:tenant_id={t_id},farm_id={f_id},plot_id={p_id},geometry_hash={g_hash}"
            )

        if polygon_geojson is not None and g_hash.startswith("sha256:") and _is_valid_sha256_hex(g_hash[7:]):
            computed_geom = compute_geometry_hash(polygon_geojson)
            if computed_geom != g_hash:
                raise ObservationQualificationError(
                    f"polygon_geojson_hash_mismatch:{computed_geom}!={g_hash}"
                )

        if (observation_event_id is None and qualified_scene is None) or (
            observation_event_id is not None and qualified_scene is not None
        ):
            raise ObservationQualificationError(
                "provide_exactly_one_of_observation_event_id_or_qualified_scene"
            )

        eff_scene_store = scene_store if scene_store is not None else self.scene_store
        if eff_scene_store is None and self.reconstructor is not None:
            eff_scene_store = self.reconstructor.scene_store

        already_committed = False
        extracted_channels: Dict[str, float] = {}

        if qualified_scene is not None:
            admitted = self.admit_verified_scene_to_worldline(
                plot_id=p_id,
                tenant_id=t_id,
                geometry_hash=g_hash,
                qualified_scene=qualified_scene,
                polygon_geojson=polygon_geojson,
                namespace=namespace,
                farm_id=f_id,
                scene_store=eff_scene_store,
                fencing_guard=fencing_guard,
                fencing_generation=fencing_generation,
            )
            already_committed = bool(admitted["already_committed"])
            committed_event = admitted["committed_event"]
            extracted_channels = dict(admitted["extracted_channels"])
            content_hash_out = str(admitted["source_content_hash"])
        else:
            ev_id_clean = str(observation_event_id or "").strip()
            if not ev_id_clean:
                raise ObservationQualificationError("empty_observation_event_id")
            all_events = self.worldline.load_all_events(
                plot_id=p_id,
                tenant_id=t_id,
                namespace=namespace,
                fail_on_corrupt=True,
            )
            found_ev = next((e for e in all_events if str(e.get("event_id") or "") == ev_id_clean), None)
            if found_ev is None:
                raise ObservationQualificationError(f"unknown_worldline_observation_event_id:{ev_id_clean}")
            if str(found_ev.get("event_type") or "") != "OBSERVATION_QUALIFIED":
                raise ObservationQualificationError(f"non_observation_worldline_event:{ev_id_clean}")
            oq_ev = (found_ev.get("payload") or {}).get("observation_qualified") or {}
            if str(oq_ev.get("geometry_hash") or "").strip() != g_hash:
                raise ObservationQualificationError(
                    f"geometry_hash_mismatch:{oq_ev.get('geometry_hash')}!={g_hash}"
                )
            self._validate_physical_source_and_quality(
                oq_ev,
                authority_fallback=str(found_ev.get("authority_ref") or ""),
                require_mandatory_metrics=True,
            )
            content_hash_out = str(
                oq_ev.get("source_content_hash") or found_ev.get("evidence_set_hash") or ""
            ).strip()
            if not content_hash_out or "mock" in content_hash_out.lower():
                raise ObservationQualificationError("missing_or_mock_observation_content_hash")
            already_committed = True
            committed_event = found_ev
            can_grid = build_canonical_parcel_grid(polygon_geojson) if polygon_geojson else None
            ext_ev, _ = _load_scene_raster_observations(
                dict(oq_ev),
                eff_scene_store,
                p_id,
                polygon_geojson,
                canonical_grid=can_grid,
                return_grids=True,
            )
            extracted_channels = {
                str(k): float(v) for k, v in (ext_ev or {}).items() if _finite_float_or_none(v) is not None
            }

        comm_dt = _norm_utc_iso(committed_event.get("committed_at"), field_name="committed_at")
        obs_valid_dt = _norm_utc_iso(
            committed_event.get("observation_or_valid_time") or committed_event.get("effective_at"),
            field_name="observation_or_valid_time",
        )
        default_as_of = max(comm_dt, obs_valid_dt, datetime.now(timezone.utc)).isoformat()
        eff_as_of = as_of_time or default_as_of

        reconcile_out = self.reconcile_plot_prospective_scores(
            plot_id=p_id,
            tenant_id=t_id,
            farm_id=f_id,
            geometry_hash=g_hash,
            polygon_geojson=polygon_geojson,
            namespace=namespace,
            scene_store=eff_scene_store,
            as_of_time=eff_as_of,
            prediction_source=prediction_source,
            issue_next_forecasts=issue_next_forecasts,
            reconstructor=reconstructor,
            daily_weather=daily_weather,
            crop_context=crop_context,
            soil_context=soil_context,
            management_events=management_events,
            crop_fusion=crop_fusion,
            domain_chronology=domain_chronology,
            forecast_horizons_days=forecast_horizons_days,
            strict_weather_availability=strict_weather_availability,
            enforce_weather_publication_lag=enforce_weather_publication_lag,
            fencing_guard=fencing_guard,
            fencing_generation=fencing_generation,
        )

        qualification = self.evaluate_continuous_qualification(
            plot_id=p_id,
            tenant_id=t_id,
            farm_id=f_id,
            geometry_hash=g_hash,
            crop_identity_verified=crop_identity_verified,
            crop_confirmed_at=crop_confirmed_at,
            as_of_time=as_of_time,
        )

        return {
            "observation_event_id": str(committed_event.get("event_id") or ""),
            "observation_committed_at": str(committed_event.get("committed_at") or ""),
            "observation_already_committed": already_committed,
            "source_content_hash": content_hash_out,
            "extracted_channels": extracted_channels,
            "scored_now_count": int(reconcile_out["scored_now_count"]),
            "already_scored_skipped": int(reconcile_out["already_scored_skipped"]),
            "scored_receipts": reconcile_out["scored_receipts"],
            "window_dispositions": reconcile_out["window_dispositions"],
            "next_cycle_issuances": reconcile_out.get("next_cycle_issuances", []),
            "reconciliation": reconcile_out,
            "qualification": qualification,
        }

    def issue_canonical_prospective_forecasts(
        self,
        *,
        tenant_id: str,
        farm_id: str,
        plot_id: str,
        geometry_hash: str,
        namespace: str = "default",
        forecast_horizons_days: Sequence[int] = (7, 14, 30),
        polygon_geojson: Optional[Dict[str, Any]] = None,
        daily_weather: Optional[Dict[str, Dict[str, Any]]] = None,
        crop_context: Optional[Dict[str, Any]] = None,
        soil_context: Optional[Dict[str, Any]] = None,
        management_events: Optional[List[Any]] = None,
        crop_fusion: Optional[Dict[str, Any]] = None,
        domain_chronology: Optional[Any] = None,
        reconstructor: Optional[HistoricalStateReconstructor] = None,
        server_now_override: Optional[datetime] = None,
        strict_weather_availability: bool = True,
        enforce_weather_publication_lag: bool = True,
        forecast_id_prefix: str = "canon",
        skip_reconstruct_if_fresh: bool = False,
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Delegate live prospective forecast issuance to CanonicalForecastIssuanceService (P2-02 / V4-P1-03)."""
        eff_recon = reconstructor or self.reconstructor
        if eff_recon is None:
            raise ProspectiveLedgerError("reconstructor_required_when_issue_next_forecasts_is_true")
        svc = CanonicalForecastIssuanceService(
            artifacts_dir=self.artifacts_dir,
            worldline=self.worldline,
            ledger=self.ledger,
            reconstructor=eff_recon,
            scene_store=self.scene_store or eff_recon.scene_store,
        )
        return svc.issue_canonical_prospective_forecasts(
            tenant_id=tenant_id,
            farm_id=farm_id,
            plot_id=plot_id,
            geometry_hash=geometry_hash,
            namespace=namespace,
            forecast_horizons_days=forecast_horizons_days,
            polygon_geojson=polygon_geojson,
            daily_weather=daily_weather,
            crop_context=crop_context,
            soil_context=soil_context,
            management_events=management_events,
            crop_fusion=crop_fusion,
            domain_chronology=domain_chronology,
            server_now_override=server_now_override,
            strict_weather_availability=strict_weather_availability,
            enforce_weather_publication_lag=enforce_weather_publication_lag,
            forecast_id_prefix=forecast_id_prefix,
            skip_reconstruct_if_fresh=skip_reconstruct_if_fresh,
            fencing_guard=fencing_guard,
            fencing_generation=fencing_generation,
        )

    def reconcile_plot_prospective_scores(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: str,
        geometry_hash: str,
        polygon_geojson: Optional[Dict[str, Any]] = None,
        namespace: str = "default",
        scene_store: Any = None,
        as_of_time: Optional[str] = None,
        prediction_source: str = "calibrated",
        issue_next_forecasts: bool = False,
        reconstructor: Optional[HistoricalStateReconstructor] = None,
        daily_weather: Optional[Dict[str, Dict[str, Any]]] = None,
        crop_context: Optional[Dict[str, Any]] = None,
        soil_context: Optional[Dict[str, Any]] = None,
        management_events: Optional[List[Any]] = None,
        crop_fusion: Optional[Dict[str, Any]] = None,
        domain_chronology: Optional[Any] = None,
        forecast_horizons_days: Sequence[int] = (7, 14, 30),
        strict_weather_availability: bool = True,
        enforce_weather_publication_lag: bool = True,
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Idempotently match & score pending forecasts in the 4-part scope, optionally issuing the next cycle."""
        p_id = str(plot_id or "").strip()
        t_id = str(tenant_id or "").strip()
        f_id = str(farm_id or "").strip()
        g_hash = str(geometry_hash or "").strip()
        if not p_id or not t_id or not f_id or not g_hash:
            raise ProspectiveLedgerError(
                f"complete_4part_scope_required:tenant_id={t_id},farm_id={f_id},plot_id={p_id},geometry_hash={g_hash}"
            )

        eff_scene_store = scene_store if scene_store is not None else self.scene_store
        if eff_scene_store is None and (reconstructor or self.reconstructor) is not None:
            eff_scene_store = (reconstructor or self.reconstructor).scene_store

        rec = self.ledger.reconcile_with_worldline(
            plot_id=p_id,
            tenant_id=t_id,
            farm_id=f_id,
            geometry_hash=g_hash,
            worldline=self.worldline,
            namespace=namespace,
            scene_store=eff_scene_store,
            polygon_geojson=polygon_geojson,
            as_of_time=as_of_time,
            prediction_source=prediction_source,
            fencing_guard=fencing_guard,
            fencing_generation=fencing_generation,
        )

        next_cycle_ids: List[str] = []
        if issue_next_forecasts:
            # P1-01 / P1-04 / P2-02: Always issue under server UTC clock & strict causal weather availability!
            issue_out = self.issue_canonical_prospective_forecasts(
                tenant_id=t_id,
                farm_id=f_id,
                plot_id=p_id,
                geometry_hash=g_hash,
                namespace=namespace,
                forecast_horizons_days=forecast_horizons_days,
                polygon_geojson=polygon_geojson,
                daily_weather=daily_weather,
                crop_context=crop_context,
                soil_context=soil_context,
                management_events=management_events,
                crop_fusion=crop_fusion,
                domain_chronology=domain_chronology,
                reconstructor=reconstructor,
                strict_weather_availability=strict_weather_availability,
                enforce_weather_publication_lag=enforce_weather_publication_lag,
                fencing_guard=fencing_guard,
                fencing_generation=fencing_generation,
            )
            next_cycle_ids = list(issue_out.get("issued_forecast_ids") or [])

        return {
            **rec,
            "next_cycle_issuances": next_cycle_ids,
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
        """Delegate verified score-to-issuance learning projections to the canonical immutable ledger."""
        return self.ledger.build_verified_learning_projections(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            as_of_time=as_of_time,
            valid_time_T=valid_time_T,
            knowledge_cutoff_K=knowledge_cutoff_K,
            crop_season_resolver=crop_season_resolver,
        )

    def evaluate_continuous_qualification(
        self,
        *,
        plot_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        plot_scopes: Optional[Sequence[Mapping[str, Any]]] = None,
        crop_identity_verified: Optional[bool] = None,
        crop_confirmed_at: Optional[str] = None,
        authoritative_crop_cycles: Optional[Sequence[Mapping[str, Any]]] = None,
        as_of_time: Optional[str] = None,
        valid_time_T: Optional[str] = None,
        knowledge_cutoff_K: Optional[str] = None,
        allow_simulation_audit: bool = False,
        min_observation_separation_days: float = 5.0,
    ) -> Dict[str, Any]:
        """Evaluate scientific world-model qualification with bitemporal (T, K) cutoffs & independent samples (P1-05 / P1-06 / V4-P1-04)."""
        scopes_list: List[Dict[str, Any]] = []
        if plot_scopes is not None:
            for sc in plot_scopes:
                if sc.get("plot_id") and sc.get("tenant_id"):
                    scopes_list.append(dict(sc))
        elif plot_id and tenant_id:
            scopes_list.append({
                "plot_id": plot_id,
                "tenant_id": tenant_id,
                "farm_id": farm_id,
                "geometry_hash": geometry_hash,
            })
        else:
            raise ProspectiveLedgerError("Either (plot_id, tenant_id) or plot_scopes must be provided")

        as_of_dt: Optional[datetime] = (
            _norm_utc_iso(as_of_time, field_name="as_of_time")
            if as_of_time is not None and str(as_of_time).strip() != ""
            else None
        )
        t_param_dt: Optional[datetime] = (
            _norm_utc_iso(valid_time_T, field_name="valid_time_T")
            if valid_time_T is not None and str(valid_time_T).strip() != ""
            else None
        )
        k_param_dt: Optional[datetime] = (
            _norm_utc_iso(knowledge_cutoff_K, field_name="knowledge_cutoff_K")
            if knowledge_cutoff_K is not None and str(knowledge_cutoff_K).strip() != ""
            else None
        )
        explicit_bitemporal = (t_param_dt is not None) or (k_param_dt is not None)
        if explicit_bitemporal:
            t_cutoff: Optional[datetime] = t_param_dt or k_param_dt or as_of_dt
            k_cutoff: Optional[datetime] = k_param_dt or t_param_dt or as_of_dt
            assert t_cutoff is not None and k_cutoff is not None
            eff_valid_cutoff: Optional[datetime] = min(t_cutoff, k_cutoff)
            eff_knowledge_cutoff: Optional[datetime] = k_cutoff
            qualification_scope = "historical_bitemporal_cutoff"
        elif as_of_dt is not None:
            t_cutoff = as_of_dt
            k_cutoff = as_of_dt
            eff_valid_cutoff = as_of_dt
            eff_knowledge_cutoff = as_of_dt
            qualification_scope = "historical_as_of_cutoff"
        else:
            t_cutoff = None
            k_cutoff = None
            eff_valid_cutoff = None
            eff_knowledge_cutoff = None
            qualification_scope = "current_live_qualification"

        visible_verified_count = 0
        excluded_future_as_of_count = 0
        excluded_historical_simulation_count = 0
        qualifying_receipts: List[Tuple[str, str, Dict[str, Any], Dict[str, Any]]] = []
        legacy_preserved_readonly_count = 0
        all_chains_valid = True

        for sc in scopes_list:
            pid = str(sc["plot_id"])
            tid = str(sc["tenant_id"])
            fid = str(sc["farm_id"]) if sc.get("farm_id") else None
            gh = str(sc["geometry_hash"]) if sc.get("geometry_hash") else None

            resolved = self.ledger._resolve_scope(
                plot_id=pid,
                tenant_id=tid,
                farm_id=fid,
                geometry_hash=gh,
                allow_legacy_readonly=True,
            )
            if resolved.is_legacy or not resolved.scope_dir.exists():
                chain_info = self.ledger._verify_chain_unlocked(resolved)
            else:
                with _LedgerProcessLock(self.ledger._lock_path(resolved)):
                    chain_info = self.ledger._verify_chain_unlocked(resolved)

            all_chains_valid = all_chains_valid and bool(chain_info.get("chain_valid"))
            issuances = chain_info.get("issuances") or []
            scores = chain_info.get("scores") or []

            if resolved.is_legacy:
                legacy_preserved_readonly_count += len(issuances)
                continue

            eligible_iss_by_id: Dict[str, Dict[str, Any]] = {}
            for iss_r in issuances:
                if str(iss_r.get("ledger_schema_version") or "") == "asmae_prospective_issuance_v1":
                    legacy_preserved_readonly_count += 1
                if eff_knowledge_cutoff is not None:
                    iss_dt_raw = _parse_utc_iso(str(iss_r.get("issued_at") or ""))
                    if iss_dt_raw is not None and iss_dt_raw.astimezone(timezone.utc) > eff_knowledge_cutoff:
                        continue
                    srv_rec_raw = iss_r.get("server_recorded_at")
                    if srv_rec_raw:
                        srv_dt = _parse_utc_iso(str(srv_rec_raw))
                        if srv_dt is not None and srv_dt.astimezone(timezone.utc) > eff_knowledge_cutoff:
                            continue
                eligible_iss_by_id[str(iss_r.get("forecast_id"))] = iss_r

            scope_prefix = f"{tid}:{fid or ''}:{pid}:{gh or ''}"
            for s in scores:
                if not bool(s.get("worldline_verified")):
                    continue
                frozen_flag = s.get("baseline_frozen_at_issuance")
                has_frozen_pers = (
                    bool(frozen_flag) if frozen_flag is not None else (s.get("y_pers") is not None)
                )
                if not has_frozen_pers or s.get("persistence_squared_error") is None:
                    continue

                iss_match = eligible_iss_by_id.get(str(s.get("forecast_id") or ""))
                if iss_match is None:
                    if eff_knowledge_cutoff is not None or eff_valid_cutoff is not None:
                        excluded_future_as_of_count += 1
                    continue

                # P1-05 / V4-P1-04: Strict bitemporal cutoff separating physical valid time (<= min(T, K)) and knowledge time (<= K)
                if eff_valid_cutoff is not None and eff_knowledge_cutoff is not None:
                    is_future_score = False
                    # Physical/target/observed timestamps must satisfy <= eff_valid_cutoff = min(T, K)
                    for valid_ts_val in (
                        s.get("observed_at"),
                        s.get("acquisition_time"),
                        iss_match.get("target_valid_time"),
                    ):
                        if valid_ts_val:
                            v_dt = _parse_utc_iso(str(valid_ts_val))
                            if v_dt is not None and v_dt.astimezone(timezone.utc) > eff_valid_cutoff:
                                is_future_score = True
                                break
                    # Knowledge timestamps must satisfy <= eff_knowledge_cutoff = K
                    if not is_future_score:
                        for know_ts_field in ("obs_committed_at", "scored_at"):
                            ts_val = s.get(know_ts_field)
                            if ts_val:
                                ts_dt = _parse_utc_iso(str(ts_val))
                                if ts_dt is not None and ts_dt.astimezone(timezone.utc) > eff_knowledge_cutoff:
                                    is_future_score = True
                                    break
                    if is_future_score:
                        excluded_future_as_of_count += 1
                        continue

                visible_verified_count += 1

                # P1-01: Exclude historical backtest / non-server-clock simulations from live qualification
                is_hist_sim = (
                    iss_match.get("prospective_qualification_eligible") is False
                    or str(iss_match.get("issuance_authority_mode") or "") == "HISTORICAL_SIMULATION_NON_PROSPECTIVE"
                )
                if is_hist_sim and not allow_simulation_audit:
                    excluded_historical_simulation_count += 1
                    continue

                qualifying_receipts.append((scope_prefix, pid, s, iss_match))

        live_prospective_score_count = len(qualifying_receipts)
        cycle_keys: Set[str] = set()
        horizons_with_verified_scores: Dict[str, int] = {}
        horizon_unique_obs: Dict[str, Set[Tuple[str, str]]] = {}
        unique_obs_by_scope: Dict[str, Dict[str, datetime]] = {}
        channel_rows: Dict[str, List[Tuple[str, str, Dict[str, Any]]]] = {}
        crop_season_ch_h_rows: Dict[str, Dict[str, Dict[str, List[Tuple[str, str, Dict[str, Any]]]]]] = {}
        season_tags: Set[str] = set()
        verified_crop_season_tags: Set[str] = set()
        distinct_plot_ids: Set[str] = set()
        cov1_hits = 0
        cov2_hits = 0
        spatial_rmses: List[float] = []
        inferred_crop_verified_flags: List[bool] = []
        issuance_crop_confirmed_dts: List[datetime] = []
        any_iss_crop_after_iss_cutoff = False

        param_crop_confirmed_after_cutoff = False
        if (
            eff_knowledge_cutoff is not None
            and crop_confirmed_at is not None
            and str(crop_confirmed_at).strip() != ""
        ):
            cc_param_check_dt = _norm_utc_iso(crop_confirmed_at, field_name="crop_confirmed_at")
            if cc_param_check_dt > eff_knowledge_cutoff:
                param_crop_confirmed_after_cutoff = True

        auth_cycles_by_id: Dict[str, Mapping[str, Any]] = {}
        for cyc_item in (authoritative_crop_cycles or ()):
            if not isinstance(cyc_item, Mapping):
                continue
            cid_val = str(
                cyc_item.get("crop_cycle_id")
                or cyc_item.get("crop_season_id")
                or cyc_item.get("record_id")
                or cyc_item.get("cycle_id")
                or cyc_item.get("id")
                or ""
            ).strip()
            if cid_val:
                auth_cycles_by_id[cid_val] = cyc_item

        def _parse_cycle_bound_utc(raw_val: Any, *, is_end: bool) -> Optional[datetime]:
            if raw_val is None or str(raw_val).strip() == "":
                return None
            txt = str(raw_val).strip()
            if not is_end and len(txt) == 10 and txt[4] == "-" and txt[7] == "-":
                parsed = _parse_utc_iso(f"{txt}T00:00:00+00:00")
            else:
                parsed = _parse_utc_iso(txt)
            return parsed.astimezone(timezone.utc) if parsed is not None else None

        for scope_prefix, pid, s, iss_match in qualifying_receipts:
            distinct_plot_ids.add(pid)
            cyc = str(
                s.get("issuance_cycle_id")
                or iss_match.get("issuance_cycle_id")
                or f"{s.get('plot_id')}_{str(iss_match.get('issued_at') or s.get('observed_at') or '')[:10]}"
            )
            cycle_keys.add(f"{scope_prefix}:{cyc}")

            obs_key = str(
                s.get("matched_observation_event_id")
                or s.get("observation_content_hash")
                or f"{s.get('observed_at')}:{s.get('matched_scene_id') or ''}"
            )
            obs_dt_parsed = _parse_utc_iso(str(s.get("observed_at") or ""))
            obs_dt_utc = obs_dt_parsed.astimezone(timezone.utc) if obs_dt_parsed is not None else datetime(1970, 1, 1, tzinfo=timezone.utc)
            scope_obs_map = unique_obs_by_scope.setdefault(scope_prefix, {})
            if obs_key not in scope_obs_map or obs_dt_utc < scope_obs_map[obs_key]:
                scope_obs_map[obs_key] = obs_dt_utc

            q_num = (obs_dt_utc.month - 1) // 3 + 1
            if obs_dt_parsed is not None:
                season_tags.add(f"{obs_dt_utc.year}-Q{q_num}")

            h = int(iss_match.get("horizon_days") or 0)
            bucket = (
                "short_1_7d" if h <= 7
                else "medium_8_16d" if h <= 16
                else "extended_17_35d" if h <= 35
                else "exploratory_gt35d"
            )
            horizons_with_verified_scores[bucket] = horizons_with_verified_scores.get(bucket, 0) + 1
            horizon_unique_obs.setdefault(bucket, set()).add((scope_prefix, obs_key))

            ch_key = str(s.get("channel") or "unknown")
            channel_rows.setdefault(ch_key, []).append((scope_prefix, obs_key, s))

            if bool(s.get("within_1sigma")):
                cov1_hits += 1
            if bool(s.get("within_2sigma")):
                cov2_hits += 1

            sp_ver = s.get("spatial_verification")
            if isinstance(sp_ver, Mapping) and bool(sp_ver.get("evaluated")) and sp_ver.get("spatial_rmse") is not None:
                rm_v = _finite_float_or_none(sp_ver.get("spatial_rmse"))
                if rm_v is not None:
                    spatial_rmses.append(rm_v)

            crop_post = iss_match.get("crop_posterior") or {}
            iss_crop_verified = bool(crop_post.get("crop_identity_verified"))
            inferred_crop_verified_flags.append(iss_crop_verified)

            # V42-P1-06 / V43-P1-05 / V44-B: Track ONLY explicit authoritative verified crop-cycle IDs
            # with strict per-issuance bitemporal chronology (NEVER let scoring-time crop_identity_verified=True promote!).
            explicit_cs = str(
                crop_post.get("crop_cycle_id")
                or crop_post.get("crop_season_id")
                or crop_post.get("record_id")
                or crop_post.get("cycle_id")
                or ""
            ).strip()
            explicit_cs_low = explicit_cs.lower()
            is_authoritative_cs = bool(
                explicit_cs
                and not explicit_cs_low.startswith("unverified")
                and not explicit_cs_low.startswith("unknown")
            )
            matched_auth_cycle = auth_cycles_by_id.get(explicit_cs) if explicit_cs else None

            cc_raw = crop_post.get("crop_confirmed_at")
            if (cc_raw is None or str(cc_raw).strip() == "") and matched_auth_cycle is not None:
                cc_raw = matched_auth_cycle.get("crop_confirmed_at") or matched_auth_cycle.get("confirmed_at")
            cc_utc: Optional[datetime] = None
            iss_crop_after_cutoff = param_crop_confirmed_after_cutoff
            iss_k_raw = (
                iss_match.get("knowledge_cutoff_at")
                or iss_match.get("knowledge_cutoff_time")
                or iss_match.get("issued_at")
            )
            iss_k_parsed = _parse_utc_iso(str(iss_k_raw)) if iss_k_raw else None
            iss_k_utc = iss_k_parsed.astimezone(timezone.utc) if iss_k_parsed is not None else None
            if cc_raw is not None and str(cc_raw).strip() != "":
                cc_p = _parse_utc_iso(str(cc_raw))
                if cc_p is not None:
                    cc_utc = cc_p.astimezone(timezone.utc)
                    issuance_crop_confirmed_dts.append(cc_utc)
                    if iss_k_utc is not None and cc_utc > iss_k_utc:
                        iss_crop_after_cutoff = True
                        any_iss_crop_after_iss_cutoff = True
                    if eff_knowledge_cutoff is not None and cc_utc > eff_knowledge_cutoff:
                        iss_crop_after_cutoff = True
                    elif eff_knowledge_cutoff is None and cc_utc > obs_dt_utc:
                        iss_crop_after_cutoff = True

            cycle_bounds_ok = True
            raw_cycle_start = (
                crop_post.get("crop_cycle_start")
                or crop_post.get("season_start")
                or (
                    (matched_auth_cycle.get("crop_cycle_start") or matched_auth_cycle.get("season_start"))
                    if matched_auth_cycle is not None
                    else None
                )
            )
            raw_cycle_end = (
                crop_post.get("crop_cycle_end")
                or crop_post.get("season_end")
                or (
                    (matched_auth_cycle.get("crop_cycle_end") or matched_auth_cycle.get("season_end"))
                    if matched_auth_cycle is not None
                    else None
                )
            )
            if raw_cycle_start is not None and str(raw_cycle_start).strip() != "":
                cs_dt = _parse_cycle_bound_utc(raw_cycle_start, is_end=False)
                if cs_dt is None or obs_dt_utc < cs_dt:
                    cycle_bounds_ok = False
            if raw_cycle_end is not None and str(raw_cycle_end).strip() != "":
                ce_dt = _parse_cycle_bound_utc(raw_cycle_end, is_end=True)
                if ce_dt is None or obs_dt_utc > ce_dt:
                    cycle_bounds_ok = False

            eff_iss_crop_verified = (iss_crop_verified is True) and (crop_identity_verified is not False)
            if (
                eff_iss_crop_verified
                and is_authoritative_cs
                and cc_utc is not None
                and not iss_crop_after_cutoff
                and cycle_bounds_ok
            ):
                cs_label = explicit_cs
                verified_crop_season_tags.add(cs_label)
            else:
                cs_label = f"unverified_crop_{obs_dt_utc.year}_Q{q_num}"

            (
                crop_season_ch_h_rows
                .setdefault(cs_label, {})
                .setdefault(ch_key, {})
                .setdefault(bucket, [])
                .append((scope_prefix, obs_key, s))
            )

        # P1-06: Unique observation events & greedy temporally separated independent observations (>= 5.0 days per plot)
        unique_observation_event_count = sum(len(m) for m in unique_obs_by_scope.values())
        effective_independent_observation_count = 0
        min_sep_s = max(0.0, float(min_observation_separation_days)) * 86400.0
        for scope_obs_map in unique_obs_by_scope.values():
            sorted_dts = sorted(scope_obs_map.values())
            last_kept: Optional[datetime] = None
            for dt_o in sorted_dts:
                if last_kept is None or (dt_o - last_kept).total_seconds() >= min_sep_s:
                    effective_independent_observation_count += 1
                    last_kept = dt_o

        def _summarize_score_group(
            rows_grp: Sequence[Tuple[str, str, Dict[str, Any]]],
        ) -> Dict[str, Any]:
            n_g = len(rows_grp)
            uniq_g = len({(sp, ok) for sp, ok, _ in rows_grp})
            sq_g = [float(r["squared_error"]) for _, _, r in rows_grp]
            ae_g = [abs(float(r.get("abs_error") if r.get("abs_error") is not None else r["error"])) for _, _, r in rows_grp]
            pers_g = [float(r["persistence_squared_error"]) for _, _, r in rows_grp]
            clim_pairs_g = [
                (float(r["squared_error"]), float(r["clim_squared_error"]))
                for _, _, r in rows_grp
                if r.get("clim_squared_error") is not None
            ]
            c1_g = sum(1 for _, _, r in rows_grp if bool(r.get("within_1sigma")))
            c2_g = sum(1 for _, _, r in rows_grp if bool(r.get("within_2sigma")))
            crps_g = [float(r["crps"]) for _, _, r in rows_grp if _finite_float_or_none(r.get("crps")) is not None]
            g_skill_pers = round(1.0 - (sum(sq_g) / max(1e-12, sum(pers_g))), 6)
            g_skill_clim = (
                round(1.0 - (sum(p[0] for p in clim_pairs_g) / max(1e-12, sum(p[1] for p in clim_pairs_g))), 6)
                if clim_pairs_g
                else None
            )
            return {
                "n": n_g,
                "unique_observation_events": uniq_g,
                "rmse": round(math.sqrt(sum(sq_g) / n_g), 6),
                "mae": round(sum(ae_g) / n_g, 6),
                "mse_skill_vs_frozen_persistence": g_skill_pers,
                "mse_skill_vs_frozen_climatology": g_skill_clim,
                "coverage_1sigma": round(c1_g / n_g, 4),
                "coverage_2sigma": round(c2_g / n_g, 4),
                "mean_crps": round(sum(crps_g) / len(crps_g), 6) if crps_g else None,
            }

        # P1-06: Unpooled per-channel skill & error metrics
        by_channel: Dict[str, Dict[str, Any]] = {}
        channel_pers_skills: List[float] = []
        channel_clim_skills: List[float] = []
        failing_channels: List[str] = []
        for ch_key, rows_ch in sorted(channel_rows.items()):
            ch_metrics = _summarize_score_group(rows_ch)
            ch_skill_pers = float(ch_metrics["mse_skill_vs_frozen_persistence"])
            ch_skill_clim = ch_metrics["mse_skill_vs_frozen_climatology"]
            channel_pers_skills.append(ch_skill_pers)
            if ch_skill_clim is not None:
                channel_clim_skills.append(float(ch_skill_clim))
            if ch_skill_pers <= 0.0:
                failing_channels.append(f"{ch_key}={ch_skill_pers}")
            by_channel[ch_key] = ch_metrics

        by_crop_season_channel_horizon: Dict[str, Dict[str, Dict[str, Dict[str, Any]]]] = {}
        for cs_key, ch_map in sorted(crop_season_ch_h_rows.items()):
            by_crop_season_channel_horizon[cs_key] = {}
            for ch_key, h_map in sorted(ch_map.items()):
                by_crop_season_channel_horizon[cs_key][ch_key] = {
                    h_bucket: _summarize_score_group(h_rows)
                    for h_bucket, h_rows in sorted(h_map.items())
                }

        eff_cycle_count = len(cycle_keys)
        # Never pool heterogeneous physical channels into an unnormalized MSE sum; use conservative min per-channel skill
        mse_skill_pers: Optional[float] = min(channel_pers_skills) if channel_pers_skills else None
        mse_skill_clim: Optional[float] = min(channel_clim_skills) if channel_clim_skills else None

        coverage_1sigma = round(cov1_hits / live_prospective_score_count, 4) if live_prospective_score_count > 0 else None
        coverage_2sigma = round(cov2_hits / live_prospective_score_count, 4) if live_prospective_score_count > 0 else None
        spatial_verified_score_count = len(spatial_rmses)
        mean_spatial_rmse = round(sum(spatial_rmses) / len(spatial_rmses), 6) if spatial_rmses else None

        # P1-05 / V4-P1-04 / V43-P1-05: Crop identity verification strictly from historical issuances as of `eff_knowledge_cutoff` (K).
        # Caller-supplied crop_identity_verified=False may restrict/deny, never promote unverified issuances.
        if crop_identity_verified is False:
            crop_verified_bool = False
        else:
            crop_verified_bool = bool(inferred_crop_verified_flags) and all(inferred_crop_verified_flags)

        resolved_crop_confirmed_iso: Optional[str] = None
        if crop_confirmed_at is not None and str(crop_confirmed_at).strip() != "":
            resolved_crop_confirmed_iso = _norm_utc_iso(
                crop_confirmed_at, field_name="crop_confirmed_at"
            ).isoformat()
        elif issuance_crop_confirmed_dts:
            resolved_crop_confirmed_iso = max(issuance_crop_confirmed_dts).isoformat()

        crop_confirmed_after_cutoff = False
        if any_iss_crop_after_iss_cutoff and crop_verified_bool:
            crop_verified_bool = False
            crop_confirmed_after_cutoff = True
        if eff_knowledge_cutoff is not None and crop_verified_bool:
            if crop_confirmed_at is not None and str(crop_confirmed_at).strip() != "":
                cc_param_dt = _norm_utc_iso(crop_confirmed_at, field_name="crop_confirmed_at")
                if cc_param_dt > eff_knowledge_cutoff:
                    crop_verified_bool = False
                    crop_confirmed_after_cutoff = True
            if any(cc_dt > eff_knowledge_cutoff for cc_dt in issuance_crop_confirmed_dts):
                crop_verified_bool = False
                crop_confirmed_after_cutoff = True

        horizons_with_unique_observations = {
            b: len(ev_set) for b, ev_set in sorted(horizon_unique_obs.items())
        }
        deep_horizon_buckets = [b for b, cnt in horizons_with_unique_observations.items() if cnt >= 5]
        distinct_calendar_quarters_evaluated = len(season_tags)
        distinct_verified_crop_seasons_evaluated = len(verified_crop_season_tags)
        distinct_seasons_evaluated = distinct_verified_crop_seasons_evaluated
        distinct_plots_evaluated = len(distinct_plot_ids)

        block_reasons: List[str] = []
        if not all_chains_valid:
            block_reasons.append("ledger_chain_integrity_invalid")
        if live_prospective_score_count == 0:
            block_reasons.append("no_worldline_verified_prospective_scores")
            if excluded_historical_simulation_count > 0:
                block_reasons.append(
                    f"historical_simulation_issuances_excluded_from_prospective_qualification:{excluded_historical_simulation_count}"
                )
        if effective_independent_observation_count < 12:
            block_reasons.append(
                f"insufficient_independent_observations:{effective_independent_observation_count}<12"
            )
        if len(deep_horizon_buckets) < 2:
            block_reasons.append(
                f"insufficient_multi_horizon_depth:{len(deep_horizon_buckets)}<2_buckets_with_5_unique_observations"
            )
        if not by_channel or failing_channels or mse_skill_pers is None or mse_skill_pers <= 0.0:
            if failing_channels:
                block_reasons.append(
                    f"per_channel_skill_below_frozen_persistence:{','.join(failing_channels)}"
                )
            else:
                block_reasons.append(f"mse_skill_vs_frozen_persistence_not_positive:{mse_skill_pers}")
        if coverage_1sigma is None or not (0.50 <= coverage_1sigma <= 0.90):
            block_reasons.append(f"coverage_1sigma_outside_0.50_0.90:{coverage_1sigma}")
        if coverage_2sigma is None or coverage_2sigma < 0.80:
            block_reasons.append(f"coverage_2sigma_below_0.80:{coverage_2sigma}")
        if distinct_verified_crop_seasons_evaluated < 2:
            block_reasons.append(
                f"insufficient_verified_crop_seasons:{distinct_verified_crop_seasons_evaluated}<2_verified_crop_cycles"
            )
        if not crop_verified_bool:
            if crop_confirmed_after_cutoff:
                block_reasons.append("crop_confirmation_after_knowledge_cutoff")
                block_reasons.append("crop_confirmed_after_as_of_cutoff")
            else:
                block_reasons.append("unverified_crop_identity")

        qualification_passed = len(block_reasons) == 0
        if qualification_passed:
            qualification_status = "QUALIFIED_PROSPECTIVE_WORLD_MODEL"
        elif not all_chains_valid:
            qualification_status = "HOLD_LEDGER_INTEGRITY_ERROR"
        elif live_prospective_score_count == 0:
            qualification_status = "HOLD_AWAITING_PROSPECTIVE_OBSERVATIONS"
        elif effective_independent_observation_count < 12 or len(deep_horizon_buckets) < 2:
            qualification_status = "HOLD_INSUFFICIENT_INDEPENDENT_CYCLES"
        elif not by_channel or failing_channels or mse_skill_pers is None or mse_skill_pers <= 0.0:
            qualification_status = "HOLD_SKILL_BELOW_FROZEN_PERSISTENCE"
        elif (
            coverage_1sigma is None
            or not (0.50 <= coverage_1sigma <= 0.90)
            or coverage_2sigma is None
            or coverage_2sigma < 0.80
        ):
            qualification_status = "HOLD_MISCALIBRATED_UNCERTAINTY"
        elif not crop_verified_bool:
            qualification_status = "HOLD_UNVERIFIED_CROP_IDENTITY"
        elif distinct_verified_crop_seasons_evaluated < 2:
            qualification_status = "HOLD_INSUFFICIENT_SEASONAL_DIVERSITY"
        else:
            qualification_status = "HOLD_QUALIFICATION_GATES_UNMET"

        return {
            "qualification_passed": qualification_passed,
            "qualification_status": qualification_status,
            "qualification_scope": qualification_scope,
            "as_of_time": (
                as_of_dt.isoformat()
                if as_of_dt is not None
                else (eff_valid_cutoff.isoformat() if eff_valid_cutoff is not None else None)
            ),
            "valid_time_T": t_cutoff.isoformat() if t_cutoff is not None else None,
            "knowledge_cutoff_K": k_cutoff.isoformat() if k_cutoff is not None else None,
            "effective_cutoff": (
                {
                    "valid_cutoff": eff_valid_cutoff.isoformat(),
                    "knowledge_cutoff": eff_knowledge_cutoff.isoformat(),
                }
                if eff_valid_cutoff is not None and eff_knowledge_cutoff is not None
                else None
            ),
            "crop_confirmed_at": resolved_crop_confirmed_iso,
            "block_reasons": block_reasons,
            "verified_score_count": visible_verified_count,
            "live_prospective_score_count": live_prospective_score_count,
            "excluded_historical_simulation_count": excluded_historical_simulation_count,
            "excluded_future_as_of_count": excluded_future_as_of_count,
            "effective_independent_cycle_count": eff_cycle_count,
            "unique_observation_event_count": unique_observation_event_count,
            "effective_independent_observation_count": effective_independent_observation_count,
            "horizons_with_verified_scores": dict(sorted(horizons_with_verified_scores.items())),
            "horizons_with_unique_observations": horizons_with_unique_observations,
            "by_channel": by_channel,
            "mse_skill_vs_frozen_persistence": mse_skill_pers,
            "mse_skill_vs_frozen_climatology": mse_skill_clim,
            "coverage_1sigma": coverage_1sigma,
            "coverage_2sigma": coverage_2sigma,
            "distinct_seasons_evaluated": distinct_seasons_evaluated,
            "seasons_evaluated": sorted(verified_crop_season_tags),
            "seasonal_qualification_basis": "verified_crop_cycles_only",
            "distinct_calendar_quarters_evaluated": distinct_calendar_quarters_evaluated,
            "calendar_quarters_evaluated": sorted(season_tags),
            "distinct_verified_crop_seasons_evaluated": distinct_verified_crop_seasons_evaluated,
            "verified_crop_seasons_evaluated": sorted(verified_crop_season_tags),
            "by_crop_season_channel_horizon": by_crop_season_channel_horizon,
            "distinct_plots_evaluated": distinct_plots_evaluated,
            "crop_identity_verified": crop_verified_bool,
            "crop_identity_verified_as_of": crop_verified_bool,
            "crop_confirmed_after_as_of_cutoff": crop_confirmed_after_cutoff,
            "per_issuance_bitemporal_chronology_enforced": True,
            "spatial_verified_score_count": spatial_verified_score_count,
            "mean_spatial_rmse": mean_spatial_rmse,
            "legacy_preserved_readonly_count": legacy_preserved_readonly_count,
        }


__all__ = [
    "CanonicalForecastIssuanceService",
    "ProspectiveObservationScoringPipeline",
    "load_canonical_plot_domain_context",
]

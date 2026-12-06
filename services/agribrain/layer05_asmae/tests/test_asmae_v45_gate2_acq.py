"""V45-Gate2-Wave2A Comprehensive Unit & Adversarial Qualification Tests.

Covers V45-A, V45-B, V45-C, and ``resolve_publication_authority`` regression:
  (a) Old vs Cmara sharing the same Sentinel ``provider_product_id`` produce
      distinct physical ``extraction_id``s and extracts when bboxes/extents
      differ, while compatible identical extractions reuse safely;
  (b) conflicting content for an identical ``extraction_id`` is rejected;
  (c) corrupted existing ``dest_dir`` materialization is detected/rejected and
      immutable source blobs cannot be mutated via hardlink;
  (d) incremental discovery queries external catalogue when a frozen manifest is
      stale, lacks temporal interval coverage, or mismatches geometry/scope,
      discovering a product absent from the frozen manifest;
  (e) ``PersistentAcquisitionQueue`` concurrent claim, lease renewal, expired
      lease takeover, stale-worker ``mark_downloaded``/``mark_admitted``/
      ``mark_failed`` rejection via ``LeaseLostError``, downloaded-but-not-
      admitted recovery, and quota/auth/quality failure handling;
  (f) ``plot_snapshot_store.resolve_publication_authority`` rejects
      ``numerical_authority_claimed=False`` and nested
      ``scientific_result.asmae.claims_numerical_authority=False`` with
      ``CERTIFIED_NUMERICAL`` or numerical digest evidence.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import tarfile
import threading
import time
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import numpy as np
import pytest
import tifffile

from services.agribrain.common.plot_namespace import LeaseLostError
from services.agribrain.layer0.archive.raster_store import RasterStore
from services.agribrain.layer05_asmae import plot_snapshot_store
from services.agribrain.layer05_asmae.history.acquisition_queue import (
    CDSEProcessBandDownloader,
    PermanentDownloadError,
    PersistentAcquisitionQueue,
    QualityRejectedDownloadError,
    RetryableDownloadError,
    STATUS_ADMITTED,
    STATUS_DOWNLOADED,
    STATUS_FAILED_RETRYABLE,
    STATUS_FAILED_TERMINAL,
    STATUS_IN_PROGRESS,
    STATUS_MATERIALIZED,
    STATUS_PENDING,
    STATUS_REJECTED_QUALITY,
    STATUS_VERIFIED,
)
from services.agribrain.layer05_asmae.history.archive_completeness import (
    CopernicusCDSECatalogueClient,
    MANIFEST_KIND_INCREMENTAL_DISCOVERY,
    SatelliteCatalogueAcquisitionAdapter,
    build_frozen_backfill_manifest,
    save_catalogue_manifest,
)
from services.agribrain.layer05_asmae.history.physical_observation_store import (
    ContentAddressedObservationStore,
    ContentIntegrityError,
    StorageQuotaExceededError,
    compute_extraction_id,
    compute_parcel_observation_id,
)


# ---------------------------------------------------------------------------
# Local Helpers (test-only, no shared harness edits)
# ---------------------------------------------------------------------------


def _polygon(lon_min: float, lat_min: float, lon_max: float, lat_max: float, name: str) -> Dict[str, Any]:
    return {
        "type": "Feature",
        "properties": {"name": name},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[
                [lon_min, lat_min],
                [lon_max, lat_min],
                [lon_max, lat_max],
                [lon_min, lat_max],
                [lon_min, lat_min],
            ]],
        },
    }


def _old_polygon() -> Dict[str, Any]:
    return _polygon(2.6550, 36.5070, 2.6600, 36.5120, "old")


def _cmara_polygon() -> Dict[str, Any]:
    # Distinct extent/bbox within the same Sentinel-2 tile footprint
    return _polygon(2.6700, 36.5200, 2.6780, 36.5260, "cmara")


class _DummySceneStore:
    def __init__(self, base_dir: Path) -> None:
        self.base_dir = str(base_dir)
        base_dir.mkdir(parents=True, exist_ok=True)


class _MockHTTPResponse:
    def __init__(self, status_code: int, content: bytes, req_id: str = "req-gate2") -> None:
        self.status_code = int(status_code)
        self.content = content
        self.headers = {"x-request-id": req_id}


def _build_mock_cdse_tar_bytes(
    *,
    sensor: str,
    provider_product_id: str,
    width: int = 12,
    height: int = 12,
    b04_val: float = 0.08,
    b08_val: float = 0.42,
    vv_val: float = 0.14,
    scl_val: int = 4,
    datamask_val: int = 1,
    include_b04_b08: bool = True,
    include_scl_datamask: bool = True,
    exact_binding: bool = True,
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        if sensor == "S2":
            band_arrays: Dict[str, np.ndarray] = {
                "B02.tif": np.full((height, width), 0.05, dtype=np.float32),
                "B03.tif": np.full((height, width), 0.07, dtype=np.float32),
                "B05.tif": np.full((height, width), 0.12, dtype=np.float32),
                "B11.tif": np.full((height, width), 0.18, dtype=np.float32),
                "B12.tif": np.full((height, width), 0.11, dtype=np.float32),
            }
            if include_b04_b08:
                band_arrays["B04.tif"] = np.full((height, width), b04_val, dtype=np.float32)
                band_arrays["B08.tif"] = np.full((height, width), b08_val, dtype=np.float32)
            if include_scl_datamask:
                band_arrays["SCL.tif"] = np.full((height, width), scl_val, dtype=np.uint8)
                band_arrays["dataMask.tif"] = np.full((height, width), datamask_val, dtype=np.uint8)
            id_key = "sentinel2ProductId"
        else:
            band_arrays = {
                "VV.tif": np.full((height, width), vv_val, dtype=np.float32),
                "VH.tif": np.full((height, width), 0.03, dtype=np.float32),
                "dataMask.tif": np.full((height, width), datamask_val, dtype=np.uint8),
            }
            id_key = "sentinel1ProductId"

        for fname, arr in band_arrays.items():
            tbuf = io.BytesIO()
            tifffile.imwrite(tbuf, arr)
            raw = tbuf.getvalue()
            ti = tarfile.TarInfo(name=fname)
            ti.size = len(raw)
            tar.addfile(ti, io.BytesIO(raw))

        returned_pid = provider_product_id if exact_binding else "WRONG_PRODUCT_ID"
        userdata = {
            "expectedProductId": provider_product_id,
            "unidentifiedTileCount": 0,
            "tiles": [
                {
                    id_key: returned_pid,
                    "productId": returned_pid,
                    "tileId": "31SDA",
                    "orbitId": 108,
                    "relativeOrbitNumber": 108,
                    "orbitDirection": "DESCENDING",
                }
            ],
        }
        ud_bytes = json.dumps(userdata).encode("utf-8")
        ui = tarfile.TarInfo(name="userdata.json")
        ui.size = len(ud_bytes)
        tar.addfile(ui, io.BytesIO(ud_bytes))
    return buf.getvalue()


def _make_stac_feature(
    scene_id: str,
    acq_iso: str,
    *,
    collection: str = "sentinel-2-l2a",
    platform: str = "sentinel-2a",
    cloud_cover: float = 4.0,
    published_iso: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "id": scene_id,
        "collection": collection,
        "properties": {
            "datetime": acq_iso,
            "platform": platform,
            "productIdentifier": scene_id,
            "eo:cloud_cover": cloud_cover,
            "published": published_iso or acq_iso,
        },
    }


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_s2_bands(b04_val: float, b08_val: float, shape: Tuple[int, int] = (8, 8)) -> Dict[str, np.ndarray]:
    return {
        "B04": np.full(shape, b04_val, dtype=np.float32),
        "B08": np.full(shape, b08_val, dtype=np.float32),
        "SCL": np.full(shape, 4, dtype=np.uint8),
        "DATAMASK": np.ones(shape, dtype=np.uint8),
    }


# ===========================================================================
# (a) V45-A: Extraction-Qualified Physical Identity (Old vs Cmara) & Safe Reuse
# ===========================================================================


def test_v45a_old_vs_cmara_same_product_distinct_extractions_and_safe_compatible_reuse(tmp_path: Path):
    """Same provider_product_id with differing bboxes/extents produces distinct extraction_ids & extracts;
    identical physical extractions reuse safely with distinct parcel_observation_ids."""
    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_store",
        max_storage_bytes=100_000_000,
        min_free_disk_gb=0.0,
    )
    pid = "S2A_MSIL2A_20150704T103026_N0204_R108_T31SDA"
    acq = "2015-07-04T10:30:26Z"

    old_params = {
        "acquisition_datetime": acq,
        "crs": "EPSG:4326",
        "transform": [2.6548, 0.0001, 0.0, 36.5122, 0.0, -0.0001],
        "width": 10,
        "height": 10,
        "bbox": [2.6548, 36.5068, 2.6602, 36.5122],
        "pixel_resolution_m": 10.0,
        "band_units": {"B04": "reflectance", "B08": "reflectance", "SCL": "classification", "DATAMASK": "binary_mask"},
        "resampling_method": "nearest",
        "operator_version": "cdse_evalscript_v4",
        "qa_policy": {"min_valid_fraction": 0.05},
    }
    cmara_params = {
        "acquisition_datetime": acq,
        "crs": "EPSG:4326",
        "transform": [2.6698, 0.0001, 0.0, 36.5262, 0.0, -0.0001],
        "width": 14,
        "height": 12,
        "bbox": [2.6698, 36.5198, 2.6782, 36.5262],
        "pixel_resolution_m": 10.0,
        "band_units": {"B04": "reflectance", "B08": "reflectance", "SCL": "classification", "DATAMASK": "binary_mask"},
        "resampling_method": "nearest",
        "operator_version": "cdse_evalscript_v4",
        "qa_policy": {"min_valid_fraction": 0.05},
    }

    put_old = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=_make_s2_bands(0.09, 0.25, shape=(10, 10)),
        metadata={"scene_id": pid, "source": "sentinel2"},
        **old_params,
    )
    put_cmara = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=_make_s2_bands(0.18, 0.62, shape=(12, 14)),
        metadata={"scene_id": pid, "source": "sentinel2"},
        **cmara_params,
    )

    assert put_old["deduplicated_hit"] is False
    assert put_cmara["deduplicated_hit"] is False
    assert put_old["extraction_id"] != put_cmara["extraction_id"]
    assert put_old["extraction_request_hash"] != put_cmara["extraction_request_hash"]
    assert put_old["blob_dir"] != put_cmara["blob_dir"]

    # Ambiguous lookup without physical extraction criteria MUST fail closed (never guess)
    assert obs_store.get_product("S2", pid) is None
    with pytest.raises(ContentIntegrityError, match="ambiguous_product_extractions_require_extraction_id"):
        obs_store.materialize_for_plot("old", "gh_old", "S2", pid, tmp_path / "ambig_old")

    # Cross-plot parameter mismatch (Old extraction_id + Cmara bbox) MUST fail closed
    with pytest.raises(ContentIntegrityError, match="incompatible_extraction_parameters"):
        obs_store.materialize_for_plot(
            "old",
            "gh_old",
            "S2",
            pid,
            tmp_path / "mismatch_old",
            extraction_id=put_old["extraction_id"],
            bbox=cmara_params["bbox"],
        )

    # Materialize each plot's true physical extract and verify distinct arrays/shapes
    old_dir = obs_store.materialize_for_plot(
        "old", "gh_old", "S2", pid, tmp_path / "mat_old", tenant_id="t1", farm_id="f1", **old_params
    )
    cmara_dir = obs_store.materialize_for_plot(
        "cmara", "gh_cmara", "S2", pid, tmp_path / "mat_cmara", tenant_id="t1", farm_id="f1", **cmara_params
    )
    rs = RasterStore()
    b08_old = rs.load_band(str(old_dir / "B08.npz"))
    b08_cmara = rs.load_band(str(cmara_dir / "B08.npz"))
    assert b08_old.shape == (10, 10)
    assert b08_cmara.shape == (12, 14)
    assert np.allclose(b08_old, 0.25)
    assert np.allclose(b08_cmara, 0.62)

    # Identical physical extraction reuses safely with distinct parcel_observation_ids
    put_cmara_again = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=_make_s2_bands(0.18, 0.62, shape=(12, 14)),
        metadata={"scene_id": pid, "source": "sentinel2"},
        **cmara_params,
    )
    assert put_cmara_again["deduplicated_hit"] is True
    assert put_cmara_again["extraction_id"] == put_cmara["extraction_id"]
    assert put_cmara_again["blob_dir"] == put_cmara["blob_dir"]

    pobs_old = compute_parcel_observation_id(
        tenant_id="t1", farm_id="f1", plot_id="old", geometry_hash="gh_old",
        extraction_id=put_old["extraction_id"], content_sha256=put_old["content_sha256"],
    )
    pobs_cmara = compute_parcel_observation_id(
        tenant_id="t1", farm_id="f1", plot_id="cmara", geometry_hash="gh_cmara",
        extraction_id=put_cmara["extraction_id"], content_sha256=put_cmara["content_sha256"],
    )
    pobs_cmara_clone = compute_parcel_observation_id(
        tenant_id="t1", farm_id="f1", plot_id="cmara_sub", geometry_hash="gh_cmara_sub",
        extraction_id=put_cmara["extraction_id"], content_sha256=put_cmara["content_sha256"],
    )
    assert len({pobs_old, pobs_cmara, pobs_cmara_clone}) == 3

    # End-to-end verification through CDSEProcessBandDownloader
    dl_store = ContentAddressedObservationStore(
        tmp_path / "dl_obs_store",
        max_storage_bytes=100_000_000,
        min_free_disk_gb=0.0,
    )
    http_bboxes: List[List[float]] = []

    def _mock_post(_url: str, *, json: Dict[str, Any], headers: Dict[str, Any], timeout: float):
        req_bbox = list(json["input"]["bounds"]["bbox"])
        http_bboxes.append(req_bbox)
        is_old_req = req_bbox[0] < 2.665
        tar_bytes = _build_mock_cdse_tar_bytes(
            sensor="S2",
            provider_product_id=pid,
            width=int(json["output"]["width"]),
            height=int(json["output"]["height"]),
            b04_val=0.07 if is_old_req else 0.19,
            b08_val=0.31 if is_old_req else 0.74,
        )
        return _MockHTTPResponse(200, tar_bytes)

    downloader = CDSEProcessBandDownloader(
        dl_store,
        token_fn=lambda: "tok-v45a",
        http_post_fn=_mock_post,
    )
    scene_item = {
        "scene_id": pid,
        "provider_product_id": pid,
        "sensor": "sentinel2",
        "acquisition_datetime": acq,
    }

    res_old = downloader.download_item(
        scene_item,
        tmp_path / "dl_scenes" / "old",
        polygon_geojson=_old_polygon(),
        plot_id="old",
        geometry_hash="gh_old",
        tenant_id="t1",
        farm_id="f1",
    )
    res_cmara = downloader.download_item(
        scene_item,
        tmp_path / "dl_scenes" / "cmara",
        polygon_geojson=_cmara_polygon(),
        plot_id="cmara",
        geometry_hash="gh_cmara",
        tenant_id="t1",
        farm_id="f1",
    )
    # Different bbox/extent MUST trigger a second HTTP fetch and produce distinct extraction_id + rasters
    assert res_old["http_request_performed"] is True
    assert res_old["deduplicated_hit"] is False
    assert res_cmara["http_request_performed"] is True
    assert res_cmara["deduplicated_hit"] is False
    assert len(http_bboxes) == 2
    assert res_old["extraction_id"] != res_cmara["extraction_id"]
    assert np.allclose(rs.load_band(str(Path(res_old["materialized_dir"]) / "B08.npz")), 0.31)
    assert np.allclose(rs.load_band(str(Path(res_cmara["materialized_dir"]) / "B08.npz")), 0.74)

    # Identical physical extraction on a different plot/geometry reuses safely without HTTP call
    res_cmara_reuse = downloader.download_item(
        scene_item,
        tmp_path / "dl_scenes" / "cmara_dup",
        polygon_geojson=_cmara_polygon(),
        plot_id="cmara_dup",
        geometry_hash="gh_cmara_dup",
        tenant_id="t1",
        farm_id="f1",
    )
    assert res_cmara_reuse["deduplicated_hit"] is True
    assert res_cmara_reuse["http_request_performed"] is False
    assert len(http_bboxes) == 2
    assert res_cmara_reuse["extraction_id"] == res_cmara["extraction_id"]
    assert res_cmara_reuse["parcel_observation_id"] != res_cmara["parcel_observation_id"]

    # Differing pixel_resolution_m or operator_version also produces a distinct extraction_id
    res_cmara_20m = downloader.download_item(
        scene_item,
        tmp_path / "dl_scenes" / "cmara_20m",
        polygon_geojson=_cmara_polygon(),
        plot_id="cmara",
        geometry_hash="gh_cmara_20m",
        pixel_resolution_m=20.0,
    )
    assert res_cmara_20m["http_request_performed"] is True
    assert res_cmara_20m["extraction_id"] != res_cmara["extraction_id"]


def test_v45a_partial_criteria_cross_plot_aliasing_rejected(tmp_path: Path):
    """Old and Cmara sharing an S2 provider_product_id with crs='EPSG:4326' must reject
    materialize_for_plot without extraction_id (ContentIntegrityError), while explicit extraction_id
    materializes each plot's true physical extract cleanly."""
    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_store_partial",
        max_storage_bytes=100_000_000,
        min_free_disk_gb=0.0,
    )
    pid = "S2A_MSIL2A_20150714T103026_N0204_R108_T31SDA"
    acq = "2015-07-14T10:30:26Z"

    shared_policy = {
        "acquisition_datetime": acq,
        "crs": "EPSG:4326",
        "pixel_resolution_m": 10.0,
        "band_units": {"B04": "reflectance", "B08": "reflectance", "SCL": "classification", "DATAMASK": "binary_mask"},
        "resampling_method": "nearest",
        "operator_version": "cdse_evalscript_v4",
        "qa_policy": {"min_valid_fraction": 0.05},
    }
    put_old = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=_make_s2_bands(0.09, 0.25, shape=(10, 10)),
        metadata={"scene_id": pid, "source": "sentinel2"},
        transform=[2.6548, 0.0001, 0.0, 36.5122, 0.0, -0.0001],
        width=10,
        height=10,
        bbox=[2.6548, 36.5068, 2.6602, 36.5122],
        **shared_policy,
    )
    put_cmara = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=_make_s2_bands(0.18, 0.62, shape=(12, 14)),
        metadata={"scene_id": pid, "source": "sentinel2"},
        transform=[2.6698, 0.0001, 0.0, 36.5262, 0.0, -0.0001],
        width=14,
        height=12,
        bbox=[2.6698, 36.5198, 2.6782, 36.5262],
        **shared_policy,
    )
    assert put_old["extraction_id"] != put_cmara["extraction_id"]

    # Partial criteria (crs='EPSG:4326' without extraction_id or disambiguating extent) MUST fail closed
    assert obs_store.get_product("S2", pid, crs="EPSG:4326", require_exact_extraction=True) is None
    with pytest.raises(ContentIntegrityError, match="ambiguous_product_extractions_require_extraction_id"):
        obs_store.materialize_for_plot(
            "old", "gh_old", "S2", pid, tmp_path / "partial_crs_old", crs="EPSG:4326"
        )
    with pytest.raises(ContentIntegrityError, match="ambiguous_product_extractions_require_extraction_id"):
        obs_store.materialize_for_plot(
            "cmara", "gh_cmara", "S2", pid, tmp_path / "partial_crs_cmara", crs="EPSG:4326"
        )
    with pytest.raises(ContentIntegrityError, match="ambiguous_product_extractions_require_extraction_id"):
        obs_store.materialize_for_plot(
            "old",
            "gh_old",
            "S2",
            pid,
            tmp_path / "partial_shared_policy_old",
            **shared_policy,
        )

    # Explicit extraction_id resolves the ambiguity and materializes each plot cleanly
    old_dir = obs_store.materialize_for_plot(
        "old",
        "gh_old",
        "S2",
        pid,
        tmp_path / "explicit_old",
        tenant_id="t1",
        farm_id="f1",
        extraction_id=put_old["extraction_id"],
        crs="EPSG:4326",
    )
    cmara_dir = obs_store.materialize_for_plot(
        "cmara",
        "gh_cmara",
        "S2",
        pid,
        tmp_path / "explicit_cmara",
        tenant_id="t1",
        farm_id="f1",
        extraction_id=put_cmara["extraction_id"],
        crs="EPSG:4326",
    )

    rs = RasterStore()
    b04_old = rs.load_band(str(old_dir / "B04.npz"))
    b08_old = rs.load_band(str(old_dir / "B08.npz"))
    b04_cmara = rs.load_band(str(cmara_dir / "B04.npz"))
    b08_cmara = rs.load_band(str(cmara_dir / "B08.npz"))
    assert b04_old.shape == (10, 10)
    assert b08_old.shape == (10, 10)
    assert np.allclose(b04_old, 0.09)
    assert np.allclose(b08_old, 0.25)
    assert b04_cmara.shape == (12, 14)
    assert b08_cmara.shape == (12, 14)
    assert np.allclose(b04_cmara, 0.18)
    assert np.allclose(b08_cmara, 0.62)


# ===========================================================================
# (b) V45-A: Conflicting Content for Identical extraction_id Rejected
# ===========================================================================


def test_v45a_conflicting_content_for_identical_extraction_id_rejected(tmp_path: Path):
    """Conflicting raster content or conflicting content_sha256 for an identical extraction_id fails closed."""
    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_store",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
    )
    pid = "S2A_MSIL2A_20160412T103021_N0204_R108_T31SDA"
    common_params = {
        "acquisition_datetime": "2016-04-12T10:30:21Z",
        "crs": "EPSG:4326",
        "transform": [2.655, 0.0001, 0.0, 36.512, 0.0, -0.0001],
        "width": 8,
        "height": 8,
        "bbox": [2.655, 36.507, 2.660, 36.512],
        "pixel_resolution_m": 10.0,
        "band_units": {"B04": "reflectance", "B08": "reflectance", "SCL": "classification", "DATAMASK": "binary_mask"},
        "resampling_method": "nearest",
        "operator_version": "cdse_evalscript_v4",
        "qa_policy": {"min_valid_fraction": 0.05},
    }

    first = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=_make_s2_bands(0.08, 0.40),
        metadata={"scene_id": pid, "source": "sentinel2"},
        **common_params,
    )

    # Same extraction_id, different raster content -> ContentIntegrityError
    with pytest.raises(ContentIntegrityError, match="conflicting_content_sha256_for_extraction"):
        obs_store.put_product(
            sensor="S2",
            provider_product_id=pid,
            bands=_make_s2_bands(0.22, 0.77),
            metadata={"scene_id": pid, "source": "sentinel2"},
            **common_params,
        )

    # Explicit conflicting content_sha256 -> ContentIntegrityError
    with pytest.raises(ContentIntegrityError, match="conflicting_content_sha256_for_extraction"):
        obs_store.put_product(
            sensor="S2",
            provider_product_id=pid,
            bands=_make_s2_bands(0.08, 0.40),
            metadata={"scene_id": pid, "source": "sentinel2"},
            content_sha256="f" * 64,
            **common_params,
        )

    # Supplying a spoofed extraction_id that does not match computed extraction_request_hash -> ContentIntegrityError
    with pytest.raises(ContentIntegrityError, match="extraction_id_mismatch"):
        obs_store.put_product(
            sensor="S2",
            provider_product_id=pid,
            bands=_make_s2_bands(0.08, 0.40),
            metadata={"scene_id": pid, "source": "sentinel2"},
            extraction_id="ext_" + ("0" * 32),
            **common_params,
        )

    # Original product and blob remain intact
    report = obs_store.revalidate_stored_observations(raise_on_error=True)
    assert report["all_valid"] is True
    assert report["valid_count"] == 1
    assert obs_store.get_product("S2", pid, extraction_id=first["extraction_id"])["content_sha256"] == first["content_sha256"]


# ===========================================================================
# (c) V45-A: Corrupted dest_dir Detection & Hardlink Source Blob Isolation
# ===========================================================================


def test_v45a_corrupted_dest_dir_materialization_detected_and_immutable_blobs_hardlink_isolated(tmp_path: Path):
    """Corrupted existing dest_dir materialization is detected/rejected and immutable source blobs cannot be mutated."""
    pid = "S2A_MSIL2A_20150815T103021_N0204_R108_T31SDA"
    ext_params = {
        "acquisition_datetime": "2015-08-15T10:30:21Z",
        "crs": "EPSG:4326",
        "transform": [2.655, 0.0001, 0.0, 36.512, 0.0, -0.0001],
        "width": 8,
        "height": 8,
        "bbox": [2.655, 36.507, 2.660, 36.512],
        "pixel_resolution_m": 10.0,
        "resampling_method": "nearest",
        "operator_version": "cdse_evalscript_v4",
    }

    # 1. Copy-isolation mode (read_only_blobs=False): mutating dest_dir does NOT touch source blob,
    #    and re-materializing or revalidating detects every form of dest_dir corruption.
    store_copy = ContentAddressedObservationStore(
        tmp_path / "obs_copy",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
        read_only_blobs=False,
    )
    put_copy = store_copy.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=_make_s2_bands(0.06, 0.51),
        metadata={"scene_id": pid, "source": "sentinel2"},
        **ext_params,
    )
    src_b04 = Path(put_copy["blob_dir"]) / "B04.npz"
    src_b04_sha_before = _sha256_file(src_b04)

    # Case 1a: Corrupt raster band in dest_dir
    dest_corrupt_band = store_copy.materialize_for_plot(
        "old", "gh_1", "S2", pid, tmp_path / "scenes_c1", **ext_params
    )
    (dest_corrupt_band / "B04.npz").write_bytes(b"corrupted-raster-bytes")
    assert _sha256_file(src_b04) == src_b04_sha_before  # source blob unaffected!
    with pytest.raises(ContentIntegrityError, match="materialized_checksum_mismatch"):
        store_copy.materialize_for_plot("old", "gh_1", "S2", pid, tmp_path / "scenes_c1", **ext_params)
    reval_c1 = store_copy.revalidate_stored_observations(raise_on_error=False)
    assert reval_c1["all_valid"] is False
    assert reval_c1["projection_invalid_count"] == 1
    with pytest.raises(ContentIntegrityError):
        store_copy.revalidate_stored_observations(raise_on_error=True)

    # Case 1b: Missing required band in dest_dir
    dest_missing_band = store_copy.materialize_for_plot(
        "old", "gh_2", "S2", pid, tmp_path / "scenes_c2", **ext_params
    )
    (dest_missing_band / "B08.npz").unlink()
    with pytest.raises(ContentIntegrityError, match="missing_or_symlink_materialized_file"):
        store_copy.materialize_for_plot("old", "gh_2", "S2", pid, tmp_path / "scenes_c2", **ext_params)

    # Case 1c: Tampered metadata.json in dest_dir
    dest_tampered_meta = store_copy.materialize_for_plot(
        "old", "gh_3", "S2", pid, tmp_path / "scenes_c3", **ext_params
    )
    tampered_meta = json.loads((dest_tampered_meta / "metadata.json").read_text(encoding="utf-8"))
    tampered_meta["bbox"] = [0.0, 0.0, 1.0, 1.0]
    (dest_tampered_meta / "metadata.json").write_text(json.dumps(tampered_meta), encoding="utf-8")
    with pytest.raises(ContentIntegrityError, match="materialized_checksum_mismatch|materialized_bbox_mismatch"):
        store_copy.materialize_for_plot("old", "gh_3", "S2", pid, tmp_path / "scenes_c3", **ext_params)

    # Case 1d: Unexpected rogue .npz injected into dest_dir
    dest_rogue_npz = store_copy.materialize_for_plot(
        "old", "gh_4", "S2", pid, tmp_path / "scenes_c4", **ext_params
    )
    np.savez_compressed(dest_rogue_npz / "B99.npz", data=np.ones((8, 8), dtype=np.float32))
    with pytest.raises(ContentIntegrityError, match="unexpected_or_symlink_materialized_npz"):
        store_copy.materialize_for_plot("old", "gh_4", "S2", pid, tmp_path / "scenes_c4", **ext_params)

    # 2. Read-only immutable blob mode (read_only_blobs=True): hardlinked .npz shares inode (when OS allows)
    #    and is read-only (0o444) so direct in-place mutation fails closed and source blob stays intact.
    store_ro = ContentAddressedObservationStore(
        tmp_path / "obs_ro",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
        read_only_blobs=True,
    )
    put_ro = store_ro.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=_make_s2_bands(0.06, 0.51),
        metadata={"scene_id": pid, "source": "sentinel2"},
        **ext_params,
    )
    ro_src_b04 = Path(put_ro["blob_dir"]) / "B04.npz"
    ro_src_sha = _sha256_file(ro_src_b04)
    assert (ro_src_b04.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)) == 0

    ro_dest = store_ro.materialize_for_plot(
        "cmara", "gh_ro", "S2", pid, tmp_path / "scenes_ro", **ext_params
    )
    ro_dest_b04 = ro_dest / "B04.npz"
    with pytest.raises(PermissionError):
        ro_dest_b04.write_bytes(b"attempt-to-mutate-hardlinked-source-blob")

    assert _sha256_file(ro_src_b04) == ro_src_sha
    assert store_ro.revalidate_stored_observations(raise_on_error=True)["all_valid"] is True


# ===========================================================================
# (d) V45-B: Incremental Discovery on Stale / Incomplete / Mismatched Manifest
# ===========================================================================


def _build_scoped_frozen_manifest(
    *,
    plot_id: str,
    tenant_id: str,
    farm_id: str,
    geometry_hash: str,
    polygon_geojson: Dict[str, Any],
    start_date: str,
    end_date: str,
    verified_covered_windows: List[Dict[str, str]],
    items: List[Dict[str, Any]],
    discovered_at: str,
) -> Dict[str, Any]:
    raw_manifest = {
        "queried": True,
        "query_succeeded": True,
        "provider": CopernicusCDSECatalogueClient.provider,
        "collections": ["sentinel-2-l2a", "sentinel-1-grd"],
        "start_date": start_date,
        "end_date": end_date,
        "truncated_by_max_pages": False,
        "pagination_complete": True,
        "verified_covered_windows": verified_covered_windows,
        "items": items,
        "unique_item_count": len(items),
    }
    return build_frozen_backfill_manifest(
        raw_manifest,
        plot_id=plot_id,
        geometry_hash=geometry_hash,
        tenant_id=tenant_id,
        farm_id=farm_id,
        polygon_geojson=polygon_geojson,
        discovered_at=discovered_at,
    )


def test_v45b_incremental_discovery_queries_external_catalogue_on_stale_frozen_manifest(tmp_path: Path):
    """Stale frozen manifest fails freshness check and triggers external catalogue discovery of new product."""
    manifest_path = tmp_path / "manifests" / "old_frozen.json"
    poly = _old_polygon()
    frozen_scene = "S2A_MSIL2A_20260201T103000_N0500_R108_T31SDA"
    new_scene = "S2A_MSIL2A_20260515T103000_N0500_R108_T31SDA"

    stale_ts = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat().replace("+00:00", "Z")
    frozen = _build_scoped_frozen_manifest(
        plot_id="old",
        tenant_id="t_v45b",
        farm_id="f_v45b",
        geometry_hash="gh_old_v45b",
        polygon_geojson=poly,
        start_date="2026-01-01",
        end_date="2026-06-30",
        verified_covered_windows=[{"start_date": "2026-01-01", "end_date": "2026-06-30"}],
        items=[{
            "scene_id": frozen_scene,
            "provider_product_id": frozen_scene,
            "sensor": "sentinel2",
            "acquisition_datetime": "2026-02-01T10:30:00Z",
            "cloud_cover": 3.0,
            "collection": "sentinel-2-l2a",
        }],
        discovered_at=stale_ts,
    )
    save_catalogue_manifest(manifest_path, frozen)

    stac_calls: List[Dict[str, Any]] = []

    def _mock_stac(_url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        stac_calls.append(payload)
        return {
            "type": "FeatureCollection",
            "features": [
                _make_stac_feature(frozen_scene, "2026-02-01T10:30:00Z"),
                _make_stac_feature(new_scene, "2026-05-15T10:30:00Z"),
            ],
            "links": [],
        }

    adapter = SatelliteCatalogueAcquisitionAdapter(
        catalogue_client=CopernicusCDSECatalogueClient(http_post_fn=_mock_stac),
        default_polygon_geojson=poly,
        query_external_catalog=True,
        default_refresh_weather=False,
        manifest_path=manifest_path,
        manifest_max_age_seconds=60.0,
        tenant_id="t_v45b",
        farm_id="f_v45b",
    )

    res = adapter.reconcile_and_discover(
        plot_id="old",
        polygon_geojson=poly,
        scene_store=_DummySceneStore(tmp_path / "scenes" / "old"),
        worldline_events=[],
        geometry_hash="gh_old_v45b",
        tenant_id="t_v45b",
        farm_id="f_v45b",
        start_date="2026-01-01",
        end_date="2026-06-30",
        query_external_catalog=True,
    )

    assert len(stac_calls) >= 1
    assert res["external_catalogue_queried"] is True
    assert res["external_catalogue_succeeded"] is True
    assert res["incremental_discovery_performed"] is True
    assert res["used_persisted_manifest"] is False
    assert res["manifest_validation"]["valid"] is False
    assert "manifest_stale" in res["manifest_validation"]["rejection_reasons"]
    discovered_ids = {it["scene_id"] for it in res["provider_catalog_result"]["items"]}
    assert frozen_scene in discovered_ids
    assert new_scene in discovered_ids


def test_v45b_incremental_discovery_queries_external_catalogue_when_temporal_interval_incomplete(tmp_path: Path):
    """Frozen manifest lacking end-date coverage or containing an internal verified_covered_windows gap
    triggers incremental discovery and discovers a product absent from the frozen manifest."""
    poly = _old_polygon()
    fresh_ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    frozen_scene = "S2A_MSIL2A_20150704T103026_N0204_R108_T31SDA"
    tail_scene = "S2B_MSIL2A_20260718T103019_N0510_R108_T31SDA"

    # Subcase 1: Frozen backfill covers 2015-06-23..2016-12-31, requested end_date extends to 2026-08-01
    manifest_tail_path = tmp_path / "manifests" / "tail_missing.json"
    frozen_tail = _build_scoped_frozen_manifest(
        plot_id="old",
        tenant_id="t_v45b",
        farm_id="f_v45b",
        geometry_hash="gh_old_tail",
        polygon_geojson=poly,
        start_date="2015-06-23",
        end_date="2016-12-31",
        verified_covered_windows=[{"start_date": "2015-06-23", "end_date": "2016-12-31"}],
        items=[{
            "scene_id": frozen_scene,
            "provider_product_id": frozen_scene,
            "sensor": "sentinel2",
            "acquisition_datetime": "2015-07-04T10:30:26Z",
            "cloud_cover": 2.0,
            "collection": "sentinel-2-l2a",
        }],
        discovered_at=fresh_ts,
    )
    save_catalogue_manifest(manifest_tail_path, frozen_tail)

    tail_stac_calls: List[Dict[str, Any]] = []

    def _mock_tail_stac(_url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        tail_stac_calls.append(payload)
        return {
            "type": "FeatureCollection",
            "features": [_make_stac_feature(tail_scene, "2026-07-18T10:30:19Z")],
            "links": [],
        }

    adapter_tail = SatelliteCatalogueAcquisitionAdapter(
        catalogue_client=CopernicusCDSECatalogueClient(http_post_fn=_mock_tail_stac),
        default_polygon_geojson=poly,
        query_external_catalog=True,
        default_refresh_weather=False,
        manifest_path=manifest_tail_path,
        manifest_max_age_seconds=3600.0,
        tenant_id="t_v45b",
        farm_id="f_v45b",
    )
    res_tail = adapter_tail.reconcile_and_discover(
        plot_id="old",
        polygon_geojson=poly,
        scene_store=_DummySceneStore(tmp_path / "scenes" / "old_tail"),
        worldline_events=[],
        geometry_hash="gh_old_tail",
        tenant_id="t_v45b",
        farm_id="f_v45b",
        start_date="2015-06-23",
        end_date="2026-08-01",
        query_external_catalog=True,
    )
    assert len(tail_stac_calls) >= 1
    assert res_tail["external_catalogue_queried"] is True
    assert res_tail["incremental_discovery_performed"] is True
    assert res_tail["used_persisted_manifest"] is False
    assert res_tail["used_frozen_backfill_manifest"] is True
    assert res_tail["manifest_validation"]["frozen_backfill_prefix_reused"] is True
    assert "manifest_end_before_requested_end" in res_tail["manifest_validation"]["rejection_reasons"]
    # Incremental tail query started near frozen end_date (with overlap), NOT 2015-06-23
    assert res_tail["discovery_watermark"]["query_window_start"] >= "2016-12-01"
    tail_ids = {it["scene_id"] for it in res_tail["provider_catalog_result"]["items"]}
    assert frozen_scene in tail_ids
    assert tail_scene in tail_ids

    # Subcase 2: Frozen manifest claims 2026-01-01..2026-06-30, but verified_covered_windows has an interior gap
    manifest_gap_path = tmp_path / "manifests" / "gap_windows.json"
    gap_filler_scene = "S2A_MSIL2A_20260318T103021_N0510_R108_T31SDA"
    frozen_gap = _build_scoped_frozen_manifest(
        plot_id="old",
        tenant_id="t_v45b",
        farm_id="f_v45b",
        geometry_hash="gh_old_gap",
        polygon_geojson=poly,
        start_date="2026-01-01",
        end_date="2026-06-30",
        verified_covered_windows=[
            {"start_date": "2026-01-01", "end_date": "2026-02-28"},
            {"start_date": "2026-04-01", "end_date": "2026-06-30"},
        ],
        items=[{
            "scene_id": frozen_scene,
            "provider_product_id": frozen_scene,
            "sensor": "sentinel2",
            "acquisition_datetime": "2026-01-15T10:30:26Z",
            "cloud_cover": 4.0,
            "collection": "sentinel-2-l2a",
        }],
        discovered_at=fresh_ts,
    )
    save_catalogue_manifest(manifest_gap_path, frozen_gap)

    gap_stac_calls: List[Dict[str, Any]] = []

    def _mock_gap_stac(_url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        gap_stac_calls.append(payload)
        return {
            "type": "FeatureCollection",
            "features": [
                _make_stac_feature(frozen_scene, "2026-01-15T10:30:26Z"),
                _make_stac_feature(gap_filler_scene, "2026-03-18T10:30:21Z"),
            ],
            "links": [],
        }

    adapter_gap = SatelliteCatalogueAcquisitionAdapter(
        catalogue_client=CopernicusCDSECatalogueClient(http_post_fn=_mock_gap_stac),
        default_polygon_geojson=poly,
        query_external_catalog=True,
        default_refresh_weather=False,
        manifest_path=manifest_gap_path,
        manifest_max_age_seconds=3600.0,
        tenant_id="t_v45b",
        farm_id="f_v45b",
    )
    res_gap = adapter_gap.reconcile_and_discover(
        plot_id="old",
        polygon_geojson=poly,
        scene_store=_DummySceneStore(tmp_path / "scenes" / "old_gap"),
        worldline_events=[],
        geometry_hash="gh_old_gap",
        tenant_id="t_v45b",
        farm_id="f_v45b",
        start_date="2026-01-01",
        end_date="2026-06-30",
        query_external_catalog=True,
    )
    assert len(gap_stac_calls) >= 1
    assert res_gap["external_catalogue_queried"] is True
    assert res_gap["incremental_discovery_performed"] is True
    assert res_gap["used_persisted_manifest"] is False
    assert "verified_windows_do_not_cover_manifest_bounds" in res_gap["manifest_validation"]["rejection_reasons"]
    gap_ids = {it["scene_id"] for it in res_gap["provider_catalog_result"]["items"]}
    assert gap_filler_scene in gap_ids


def test_v45b_incremental_discovery_queries_external_catalogue_on_geometry_or_scope_mismatch(tmp_path: Path):
    """Geometry, plot, or tenant/farm scope mismatch rejects frozen manifest, queries external catalogue,
    and discovers products absent from the frozen manifest without leaking mismatched items."""
    manifest_path = tmp_path / "manifests" / "scoped_old.json"
    old_poly = _old_polygon()
    cmara_poly = _cmara_polygon()
    fresh_ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    frozen_old_scene = "S2A_MSIL2A_20260301T103000_N0500_R108_T31SDA"
    discovered_new_scene = "S2B_MSIL2A_20260410T103000_N0500_R108_T31SDA"

    frozen = _build_scoped_frozen_manifest(
        plot_id="old",
        tenant_id="tenant_a",
        farm_id="farm_a",
        geometry_hash="gh_old_v1",
        polygon_geojson=old_poly,
        start_date="2026-01-01",
        end_date="2026-06-30",
        verified_covered_windows=[{"start_date": "2026-01-01", "end_date": "2026-06-30"}],
        items=[{
            "scene_id": frozen_old_scene,
            "provider_product_id": frozen_old_scene,
            "sensor": "sentinel2",
            "acquisition_datetime": "2026-03-01T10:30:00Z",
            "cloud_cover": 5.0,
            "collection": "sentinel-2-l2a",
        }],
        discovered_at=fresh_ts,
    )
    save_catalogue_manifest(manifest_path, frozen)

    mismatch_cases = [
        # (case_name, plot_id, tenant_id, farm_id, geometry_hash, polygon, expected_reason)
        ("geometry_bbox_mismatch", "old", "tenant_a", "farm_a", "gh_old_v2", cmara_poly, "geometry_hash_mismatch"),
        ("plot_mismatch", "cmara", "tenant_a", "farm_a", "gh_old_v1", old_poly, "plot_id_mismatch"),
        ("tenant_scope_mismatch", "old", "tenant_b", "farm_a", "gh_old_v1", old_poly, "tenant_id_mismatch"),
        ("farm_scope_mismatch", "old", "tenant_a", "farm_b", "gh_old_v1", old_poly, "farm_id_mismatch"),
    ]

    for case_name, p_id, t_id, f_id, g_hash, poly, expected_reason in mismatch_cases:
        calls: List[Dict[str, Any]] = []

        def _make_mock(target_calls: List[Dict[str, Any]]):
            def _mock_stac(_url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
                target_calls.append(payload)
                return {
                    "type": "FeatureCollection",
                    "features": [_make_stac_feature(discovered_new_scene, "2026-04-10T10:30:00Z")],
                    "links": [],
                }
            return _mock_stac

        adapter = SatelliteCatalogueAcquisitionAdapter(
            catalogue_client=CopernicusCDSECatalogueClient(http_post_fn=_make_mock(calls)),
            default_polygon_geojson=poly,
            query_external_catalog=True,
            default_refresh_weather=False,
            manifest_path=manifest_path,
            manifest_max_age_seconds=3600.0,
            tenant_id=t_id,
            farm_id=f_id,
        )
        res = adapter.reconcile_and_discover(
            plot_id=p_id,
            polygon_geojson=poly,
            scene_store=_DummySceneStore(tmp_path / "scenes" / case_name),
            worldline_events=[],
            geometry_hash=g_hash,
            tenant_id=t_id,
            farm_id=f_id,
            start_date="2026-01-01",
            end_date="2026-06-30",
            query_external_catalog=True,
        )
        assert len(calls) >= 1, case_name
        assert res["external_catalogue_queried"] is True, case_name
        assert res["incremental_discovery_performed"] is True, case_name
        assert res["used_persisted_manifest"] is False, case_name
        assert res["used_frozen_backfill_manifest"] is False, case_name
        assert expected_reason in res["manifest_validation"]["rejection_reasons"], case_name
        assert "request_identity_mismatch" in res["manifest_validation"]["rejection_reasons"], case_name
        item_ids = {it["scene_id"] for it in res["provider_catalog_result"]["items"]}
        assert discovered_new_scene in item_ids, case_name
        # Mismatched frozen manifest items must NOT leak into the mismatched scope/geometry!
        assert frozen_old_scene not in item_ids, case_name

    # Positive control: exact matching fresh frozen manifest IS reused without calling STAC
    def _fail_if_called(_url: str, _payload: Dict[str, Any]) -> Dict[str, Any]:
        raise AssertionError("STAC client must not be called when frozen manifest is fresh, valid, and scope-matched")

    adapter_match = SatelliteCatalogueAcquisitionAdapter(
        catalogue_client=CopernicusCDSECatalogueClient(http_post_fn=_fail_if_called),
        default_polygon_geojson=old_poly,
        query_external_catalog=True,
        default_refresh_weather=False,
        manifest_path=manifest_path,
        manifest_max_age_seconds=3600.0,
        tenant_id="tenant_a",
        farm_id="farm_a",
    )
    res_match = adapter_match.reconcile_and_discover(
        plot_id="old",
        polygon_geojson=old_poly,
        scene_store=_DummySceneStore(tmp_path / "scenes" / "matched"),
        worldline_events=[],
        geometry_hash="gh_old_v1",
        tenant_id="tenant_a",
        farm_id="farm_a",
        start_date="2026-01-01",
        end_date="2026-06-30",
        query_external_catalog=True,
    )
    assert res_match["used_persisted_manifest"] is True
    assert res_match["used_frozen_backfill_manifest"] is True
    assert res_match["incremental_discovery_performed"] is False
    assert {it["scene_id"] for it in res_match["provider_catalog_result"]["items"]} == {frozen_old_scene}


# ===========================================================================
# (e) V45-C: PersistentAcquisitionQueue Leases, Fencing, Recovery & Failures
# ===========================================================================


def test_v45c_concurrent_claim_is_mutually_exclusive_with_fencing(tmp_path: Path):
    """Concurrent threads claiming from PersistentAcquisitionQueue receive disjoint jobs with fencing tokens."""
    queue = PersistentAcquisitionQueue(tmp_path / "queue_concurrent.sqlite3")
    items = [
        {
            "scene_id": f"S2A_MSIL2A_2025010{i + 1}T103000",
            "provider_product_id": f"S2A_MSIL2A_2025010{i + 1}T103000",
            "sensor": "sentinel2",
            "acquisition_datetime": f"2025-01-0{i + 1}T10:30:00Z",
            "cloud_cover": 5.0,
        }
        for i in range(8)
    ]
    enq = queue.enqueue_from_manifest(
        "old", "gh_conc", {"items": items}, tenant_id="t1", farm_id="f1"
    )
    assert enq["enqueued_count"] == 8

    barrier = threading.Barrier(4)

    def _worker_claim(worker_idx: int) -> List[Dict[str, Any]]:
        owner = f"worker-{worker_idx}"
        barrier.wait(timeout=5.0)
        claimed_all: List[Dict[str, Any]] = []
        while True:
            batch = queue.claim_next_batch(
                "old",
                limit=2,
                geometry_hash="gh_conc",
                tenant_id="t1",
                farm_id="f1",
                owner_token=owner,
                lease_ttl_seconds=60.0,
            )
            if not batch:
                break
            claimed_all.extend(batch)
        return claimed_all

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_worker_claim, range(4)))

    all_jobs = [job for worker_jobs in results for job in worker_jobs]
    job_ids = [j["job_id"] for j in all_jobs]
    assert len(all_jobs) == 8
    assert len(set(job_ids)) == 8  # strictly mutually exclusive
    for j in all_jobs:
        assert j["status"] == STATUS_IN_PROGRESS
        assert j["attempts"] == 1
        assert j["fencing_generation"] == 1
        assert str(j["owner_token"]).startswith("worker-")


def test_v45c_lease_renewal_expired_takeover_and_stale_worker_cas_rejection(tmp_path: Path):
    """Lease renewal, expired lease takeover, and stale-worker mark_downloaded/mark_admitted/mark_failed
    rejection via LeaseLostError."""
    queue = PersistentAcquisitionQueue(tmp_path / "queue_leases.sqlite3")
    manifest = {
        "items": [
            {
                "scene_id": "S2A_LEASE_EXPIRING",
                "provider_product_id": "S2A_LEASE_EXPIRING",
                "sensor": "sentinel2",
                "acquisition_datetime": "2024-06-01T10:30:00Z",
                "cloud_cover": 2.0,
            },
            {
                "scene_id": "S2A_LEASE_ACTIVE",
                "provider_product_id": "S2A_LEASE_ACTIVE",
                "sensor": "sentinel2",
                "acquisition_datetime": "2024-06-15T10:30:00Z",
                "cloud_cover": 3.0,
            },
        ]
    }
    queue.enqueue_from_manifest("old", "gh_lease", manifest, tenant_id="t1", farm_id="f1", max_attempts=4)

    # Worker-1 claims first job with short TTL; Worker-A claims second job with long TTL
    claim1 = queue.claim_next_batch(
        "old", limit=1, geometry_hash="gh_lease", tenant_id="t1", farm_id="f1",
        owner_token="worker-1", lease_ttl_seconds=0.05,
    )
    claim_active = queue.claim_next_batch(
        "old", limit=1, geometry_hash="gh_lease", tenant_id="t1", farm_id="f1",
        owner_token="worker-active", lease_ttl_seconds=300.0,
    )
    assert len(claim1) == 1
    assert len(claim_active) == 1
    job1_id = claim1[0]["job_id"]
    job_active_id = claim_active[0]["job_id"]
    assert claim1[0]["fencing_generation"] == 1

    # Active worker renews its lease cleanly; wrong owner or wrong generation fails with LeaseLostError
    renewed = queue.renew_job_lease(
        job_active_id, owner_token="worker-active", fencing_generation=1, lease_ttl_seconds=600.0
    )
    assert renewed["lease_expires_at"] >= claim_active[0]["lease_expires_at"]
    with pytest.raises(LeaseLostError):
        queue.renew_job_lease(job_active_id, owner_token="wrong-worker", fencing_generation=1)
    with pytest.raises(LeaseLostError):
        queue.renew_job_lease(job_active_id, owner_token="worker-active", fencing_generation=99)

    # Wait for worker-1's 50ms lease to expire
    time.sleep(0.12)

    # Expired worker-1 cannot renew or transition even BEFORE requeue_stale_in_progress
    with pytest.raises(LeaseLostError, match="job_lease_expired"):
        queue.renew_job_lease(job1_id, owner_token="worker-1", fencing_generation=1)
    with pytest.raises(LeaseLostError, match="job_lease_expired"):
        queue.mark_downloaded(job1_id, bytes_downloaded=100, owner_token="worker-1", fencing_generation=1)
    with pytest.raises(LeaseLostError, match="job_lease_expired"):
        queue.mark_admitted(job1_id, owner_token="worker-1", fencing_generation=1)
    with pytest.raises(LeaseLostError, match="job_lease_expired"):
        queue.mark_failed(job1_id, "late fail", owner_token="worker-1", fencing_generation=1)

    # requeue_stale_in_progress recovers ONLY the expired job (leaves worker-active untouched)
    requeued = queue.requeue_stale_in_progress()
    assert requeued == 1
    j1_requeued = queue.get_job(job1_id)
    assert j1_requeued["status"] == STATUS_FAILED_RETRYABLE
    assert j1_requeued["owner_token"] is None
    assert j1_requeued["lease_expires_at"] is None
    assert queue.get_job(job_active_id)["status"] == STATUS_IN_PROGRESS

    # Worker-2 takes over expired job with bumped fencing_generation=2
    claim2 = queue.claim_next_batch(
        "old", limit=1, geometry_hash="gh_lease", tenant_id="t1", farm_id="f1",
        owner_token="worker-2", lease_ttl_seconds=300.0,
    )
    assert len(claim2) == 1
    assert claim2[0]["job_id"] == job1_id
    assert claim2[0]["owner_token"] == "worker-2"
    assert claim2[0]["fencing_generation"] == 2
    assert claim2[0]["attempts"] == 2

    # Stale Worker-1 (old owner OR spoofed owner with old fencing_generation=1) rejected via LeaseLostError
    for stale_owner, stale_gen in (("worker-1", 1), ("worker-2", 1), ("worker-1", 2)):
        with pytest.raises(LeaseLostError):
            queue.mark_downloaded(
                job1_id, bytes_downloaded=512, owner_token=stale_owner, fencing_generation=stale_gen
            )
        with pytest.raises(LeaseLostError):
            queue.mark_admitted(
                job1_id, owner_token=stale_owner, fencing_generation=stale_gen
            )
        with pytest.raises(LeaseLostError):
            queue.mark_failed(
                job1_id, "stale_worker_err", owner_token=stale_owner, fencing_generation=stale_gen
            )

    # Current owner Worker-2 with valid fencing_generation=2 succeeds through mark_downloaded -> mark_admitted
    queue.mark_downloaded(
        job1_id,
        bytes_downloaded=2048,
        content_sha256="a" * 64,
        owner_token="worker-2",
        fencing_generation=2,
    )
    assert queue.get_job(job1_id)["status"] == STATUS_DOWNLOADED
    queue.mark_admitted(job1_id, owner_token="worker-2", fencing_generation=2)
    assert queue.get_job(job1_id)["status"] == STATUS_ADMITTED


def test_v45c_downloaded_but_not_admitted_crash_recovery(tmp_path: Path):
    """Jobs stuck in DOWNLOADED/VERIFIED/MATERIALIZED recover cleanly with fenced takeover when blobs
    are valid, and requeue to FAILED_RETRYABLE when blobs are missing or corrupted."""
    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_recovery",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
    )
    queue = PersistentAcquisitionQueue(tmp_path / "queue_recovery.sqlite3")

    pid_valid = "S2A_CRASH_VALID_BLOB"
    pid_missing = "S2A_CRASH_MISSING_BLOB"
    ext_params = {
        "acquisition_datetime": "2025-05-01T10:30:00Z",
        "crs": "EPSG:4326",
        "transform": [2.655, 0.0001, 0.0, 36.512, 0.0, -0.0001],
        "width": 8,
        "height": 8,
        "bbox": [2.655, 36.507, 2.660, 36.512],
        "pixel_resolution_m": 10.0,
    }
    put_valid = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid_valid,
        bands=_make_s2_bands(0.08, 0.45),
        metadata={"scene_id": pid_valid, "source": "sentinel2"},
        **ext_params,
    )

    queue.enqueue_from_manifest(
        "old",
        "gh_rec",
        {
            "items": [
                {
                    "scene_id": pid_valid,
                    "provider_product_id": pid_valid,
                    "sensor": "sentinel2",
                    "acquisition_datetime": "2025-05-01T10:30:00Z",
                    "cloud_cover": 2.0,
                },
                {
                    "scene_id": pid_missing,
                    "provider_product_id": pid_missing,
                    "sensor": "sentinel2",
                    "acquisition_datetime": "2025-05-11T10:30:00Z",
                    "cloud_cover": 2.0,
                },
            ]
        },
        tenant_id="t1",
        farm_id="f1",
        max_attempts=4,
    )

    claimed = queue.claim_next_batch(
        "old", limit=2, geometry_hash="gh_rec", tenant_id="t1", farm_id="f1",
        owner_token="crashed-worker", lease_ttl_seconds=0.25,
    )
    by_pid = {c["provider_product_id"]: c for c in claimed}

    # Simulate crash after mark_downloaded on both jobs (one has valid blob, one lacks blob in store)
    queue.mark_downloaded(
        by_pid[pid_valid]["job_id"],
        bytes_downloaded=put_valid["byte_size"],
        content_sha256=put_valid["content_sha256"],
        extraction_id=put_valid["extraction_id"],
        extraction_request_hash=put_valid["extraction_request_hash"],
        owner_token="crashed-worker",
        fencing_generation=1,
    )
    queue.mark_downloaded(
        by_pid[pid_missing]["job_id"],
        bytes_downloaded=123,
        content_sha256="b" * 64,
        owner_token="crashed-worker",
        fencing_generation=1,
    )

    # Wait for crashed worker's lease to expire before recovery-worker takes over
    time.sleep(0.35)

    recovery = queue.recover_downloaded_unadmitted_jobs(
        plot_id="old",
        tenant_id="t1",
        farm_id="f1",
        observation_store=obs_store,
        requeue_missing=True,
        owner_token="recovery-worker",
        lease_ttl_seconds=120.0,
    )
    assert recovery["total_unadmitted_found"] == 2
    assert recovery["recoverable_count"] == 1
    assert recovery["requeued_count"] == 1
    assert recovery["terminal_count"] == 0

    rec_job = recovery["jobs"][0]
    assert rec_job["provider_product_id"] == pid_valid
    assert rec_job["owner_token"] == "recovery-worker"
    assert rec_job["fencing_generation"] == 2

    # Missing-blob job was safely requeued to FAILED_RETRYABLE
    missing_job = queue.get_job(by_pid[pid_missing]["job_id"])
    assert missing_job["status"] == STATUS_FAILED_RETRYABLE
    assert "crash_recovery_missing_observation_product" in str(missing_job["last_error"])

    # Old crashed worker is fenced out from admitting the recovered job
    with pytest.raises(LeaseLostError):
        queue.mark_admitted(
            rec_job["job_id"], owner_token="crashed-worker", fencing_generation=1
        )

    # Recovery worker verifies/materializes and admits cleanly with new fencing generation
    mat_dir = obs_store.materialize_for_plot(
        "old", "gh_rec", "S2", pid_valid, tmp_path / "rec_scenes", tenant_id="t1", farm_id="f1", **ext_params
    )
    queue.mark_verified(
        rec_job["job_id"],
        content_sha256=put_valid["content_sha256"],
        owner_token="recovery-worker",
        fencing_generation=2,
    )
    assert queue.get_job(rec_job["job_id"])["status"] == STATUS_VERIFIED
    queue.mark_materialized(
        rec_job["job_id"],
        materialized_dir=str(mat_dir),
        owner_token="recovery-worker",
        fencing_generation=2,
    )
    assert queue.get_job(rec_job["job_id"])["status"] == STATUS_MATERIALIZED
    queue.mark_admitted(
        rec_job["job_id"],
        materialized_dir=str(mat_dir),
        owner_token="recovery-worker",
        fencing_generation=2,
    )
    assert queue.get_job(rec_job["job_id"])["status"] == STATUS_ADMITTED


def test_v45c_adapter_reconcile_fenced_and_shared_scene_crash_recovery(tmp_path: Path):
    """SatelliteCatalogueAcquisitionAdapter downloading the same S2 pid for Old and Cmara persists
    distinct extraction_id, non-null owner_token, and fencing_generation >= 1 on both queue rows,
    and recover_downloaded_unadmitted_jobs recovers both cleanly once the crashed worker lease expires."""
    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_shared_rec",
        max_storage_bytes=100_000_000,
        min_free_disk_gb=0.0,
    )
    queue = PersistentAcquisitionQueue(tmp_path / "queue_shared_rec.sqlite3")
    pid = "S2A_MSIL2A_20250615T103021_N0510_R108_T31SDA"
    acq_iso = "2025-06-15T10:30:21Z"

    def _mock_post(_url: str, *, json: Dict[str, Any], headers: Dict[str, Any], timeout: float):
        req_bbox = list(json["input"]["bounds"]["bbox"])
        is_old_req = req_bbox[0] < 2.665
        tar_bytes = _build_mock_cdse_tar_bytes(
            sensor="S2",
            provider_product_id=pid,
            width=int(json["output"]["width"]),
            height=int(json["output"]["height"]),
            b04_val=0.07 if is_old_req else 0.19,
            b08_val=0.31 if is_old_req else 0.74,
        )
        return _MockHTTPResponse(200, tar_bytes)

    downloader = CDSEProcessBandDownloader(
        obs_store,
        token_fn=lambda: "tok-v45c-adapter",
        http_post_fn=_mock_post,
    )
    fresh_ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    item_entry = {
        "scene_id": pid,
        "provider_product_id": pid,
        "sensor": "sentinel2",
        "acquisition_datetime": acq_iso,
        "cloud_cover": 2.0,
        "collection": "sentinel-2-l2a",
    }

    def _run_plot_reconcile(plot_id: str, geometry_hash: str, poly: Dict[str, Any]) -> Dict[str, Any]:
        manifest_path = tmp_path / "manifests" / f"{plot_id}.json"
        save_catalogue_manifest(
            manifest_path,
            _build_scoped_frozen_manifest(
                plot_id=plot_id,
                tenant_id="t1",
                farm_id="f1",
                geometry_hash=geometry_hash,
                polygon_geojson=poly,
                start_date="2025-06-01",
                end_date="2025-06-30",
                verified_covered_windows=[{"start_date": "2025-06-01", "end_date": "2025-06-30"}],
                items=[dict(item_entry)],
                discovered_at=fresh_ts,
            ),
        )
        adapter = SatelliteCatalogueAcquisitionAdapter(
            catalogue_client=CopernicusCDSECatalogueClient(
                http_post_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("manifest should be used"))
            ),
            default_polygon_geojson=poly,
            query_external_catalog=True,
            download_fn=downloader.download_item,
            default_refresh_weather=False,
            manifest_path=manifest_path,
            acquisition_queue=queue,
            observation_store=obs_store,
            tenant_id="t1",
            farm_id="f1",
            max_downloads_per_cycle=4,
        )
        return adapter.reconcile_and_discover(
            plot_id=plot_id,
            polygon_geojson=poly,
            scene_store=_DummySceneStore(tmp_path / "scenes" / plot_id),
            worldline_events=[],
            geometry_hash=geometry_hash,
            tenant_id="t1",
            farm_id="f1",
            start_date="2025-06-01",
            end_date="2025-06-30",
            query_external_catalog=True,
        )

    res_old = _run_plot_reconcile("old", "gh_old", _old_polygon())
    res_cmara = _run_plot_reconcile("cmara", "gh_cmara", _cmara_polygon())
    assert res_old["download_errors"] == []
    assert res_cmara["download_errors"] == []
    assert res_old["downloaded_scene_ids"] == [pid]
    assert res_cmara["downloaded_scene_ids"] == [pid]

    with queue._connect() as conn:
        rows = [
            queue._row_to_dict(r)
            for r in conn.execute(
                "SELECT * FROM acquisition_jobs WHERE provider_product_id = ? ORDER BY plot_id ASC;",
                (pid,),
            ).fetchall()
        ]
    assert len(rows) == 2
    by_plot = {r["plot_id"]: r for r in rows}
    row_old = by_plot["old"]
    row_cmara = by_plot["cmara"]
    for row in (row_old, row_cmara):
        assert row["status"] == STATUS_DOWNLOADED
        assert row["owner_token"] is not None and str(row["owner_token"]).strip() != ""
        assert int(row["fencing_generation"]) >= 1
        assert row["extraction_id"] is not None and str(row["extraction_id"]).strip() != ""
        assert row["extraction_request_hash"] is not None and str(row["extraction_request_hash"]).strip() != ""
    assert row_old["extraction_id"] != row_cmara["extraction_id"]
    assert row_old["extraction_request_hash"] != row_cmara["extraction_request_hash"]

    # While crashed worker leases are unexpired, a different recovery worker respects active leases
    protected = queue.recover_downloaded_unadmitted_jobs(
        tenant_id="t1",
        farm_id="f1",
        observation_store=obs_store,
        owner_token="recovery-worker",
        lease_ttl_seconds=120.0,
    )
    assert protected["total_unadmitted_found"] == 2
    assert protected["recoverable_count"] == 0

    # Simulate crashed workers' leases expiring, then recover both shared-scene jobs cleanly
    expired_iso = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
    with queue._connect() as conn:
        conn.execute("UPDATE acquisition_jobs SET lease_expires_at = ? WHERE provider_product_id = ?;", (expired_iso, pid))
        conn.commit()

    recovery = queue.recover_downloaded_unadmitted_jobs(
        tenant_id="t1",
        farm_id="f1",
        observation_store=obs_store,
        requeue_missing=True,
        owner_token="recovery-worker",
        lease_ttl_seconds=120.0,
    )
    assert recovery["total_unadmitted_found"] == 2
    assert recovery["recoverable_count"] == 2
    assert recovery["requeued_count"] == 0
    assert recovery["terminal_count"] == 0

    rec_by_plot = {j["plot_id"]: j for j in recovery["jobs"]}
    assert set(rec_by_plot.keys()) == {"old", "cmara"}
    assert rec_by_plot["old"]["extraction_id"] == row_old["extraction_id"]
    assert rec_by_plot["cmara"]["extraction_id"] == row_cmara["extraction_id"]
    assert rec_by_plot["old"]["extraction_id"] != rec_by_plot["cmara"]["extraction_id"]
    for plot_key, prev_row in (("old", row_old), ("cmara", row_cmara)):
        rec_j = rec_by_plot[plot_key]
        assert rec_j["owner_token"] == "recovery-worker"
        assert int(rec_j["fencing_generation"]) == int(prev_row["fencing_generation"]) + 1
        with pytest.raises(LeaseLostError):
            queue.mark_admitted(
                rec_j["job_id"],
                owner_token=str(prev_row["owner_token"]),
                fencing_generation=int(prev_row["fencing_generation"]),
            )
        queue.mark_admitted(
            rec_j["job_id"],
            owner_token="recovery-worker",
            fencing_generation=int(rec_j["fencing_generation"]),
        )
        assert queue.get_job(rec_j["job_id"])["status"] == STATUS_ADMITTED

    rs = RasterStore()
    assert np.allclose(rs.load_band(str(Path(row_old["materialized_dir"]) / "B08.npz")), 0.31)
    assert np.allclose(rs.load_band(str(Path(row_cmara["materialized_dir"]) / "B08.npz")), 0.74)


def test_v45c_claim_next_batch_and_recovery_reject_regressive_fencing_and_respect_active_lease(tmp_path: Path):
    """Regressive fencing_generation <= cur_gen raises LeaseLostError in both claim_next_batch and
    recover_downloaded_unadmitted_jobs, and an unexpired lease held by worker_1 is protected from worker_2."""
    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_fencing",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
    )
    queue = PersistentAcquisitionQueue(tmp_path / "queue_fencing.sqlite3")

    pid_claim = "S2A_FENCING_CLAIM"
    pid_active = "S2A_FENCING_ACTIVE_LEASE"
    pid_expired = "S2A_FENCING_EXPIRED_LEASE"

    ext_params = {
        "acquisition_datetime": "2025-07-01T10:30:00Z",
        "crs": "EPSG:4326",
        "transform": [2.655, 0.0001, 0.0, 36.512, 0.0, -0.0001],
        "width": 8,
        "height": 8,
        "bbox": [2.655, 36.507, 2.660, 36.512],
        "pixel_resolution_m": 10.0,
    }
    put_active = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid_active,
        bands=_make_s2_bands(0.08, 0.42),
        metadata={"scene_id": pid_active, "source": "sentinel2"},
        **ext_params,
    )
    put_expired = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid_expired,
        bands=_make_s2_bands(0.09, 0.48),
        metadata={"scene_id": pid_expired, "source": "sentinel2"},
        **{**ext_params, "acquisition_datetime": "2025-07-05T10:30:00Z"},
    )

    queue.enqueue_from_manifest(
        "old",
        "gh_fence",
        {
            "items": [
                {
                    "scene_id": pid_claim,
                    "provider_product_id": pid_claim,
                    "sensor": "sentinel2",
                    "acquisition_datetime": "2025-07-10T10:30:00Z",
                    "cloud_cover": 2.0,
                },
            ]
        },
        tenant_id="t1",
        farm_id="f1",
        max_attempts=5,
    )

    # 1. claim_next_batch rejects regressive fencing_generation <= cur_gen (including 0 <= 0)
    with pytest.raises(LeaseLostError, match="stale_or_regressive_fencing_generation:0<=0"):
        queue.claim_next_batch(
            "old", limit=1, geometry_hash="gh_fence", tenant_id="t1", farm_id="f1",
            owner_token="worker_1", fencing_generation=0, lease_ttl_seconds=60.0,
        )

    # Claim pid_claim at gen=2, then fail back to FAILED_RETRYABLE
    claimed = queue.claim_next_batch(
        "old", limit=1, geometry_hash="gh_fence", tenant_id="t1", farm_id="f1",
        owner_token="worker_1", fencing_generation=2, lease_ttl_seconds=60.0,
    )
    assert len(claimed) == 1
    claim_job_id = claimed[0]["job_id"]
    assert claimed[0]["provider_product_id"] == pid_claim
    assert claimed[0]["fencing_generation"] == 2
    queue.mark_failed(
        claim_job_id, "transient_err", retryable=True, owner_token="worker_1", fencing_generation=2
    )
    assert queue.get_job(claim_job_id)["status"] == STATUS_FAILED_RETRYABLE

    for regressive_gen in (1, 2):
        with pytest.raises(
            LeaseLostError, match=f"stale_or_regressive_fencing_generation:{regressive_gen}<=2"
        ):
            queue.claim_next_batch(
                "old", limit=3, geometry_hash="gh_fence", tenant_id="t1", farm_id="f1",
                owner_token="worker_2", fencing_generation=regressive_gen, lease_ttl_seconds=60.0,
            )
    # Rolled back cleanly: pid_claim remains FAILED_RETRYABLE at cur_gen=2
    assert queue.get_job(claim_job_id)["status"] == STATUS_FAILED_RETRYABLE
    assert queue.get_job(claim_job_id)["fencing_generation"] == 2

    # Strictly greater fencing_generation=3 succeeds on claim_next_batch
    reclaimed = queue.claim_next_batch(
        "old", limit=1, geometry_hash="gh_fence", tenant_id="t1", farm_id="f1",
        owner_token="worker_2", fencing_generation=3, lease_ttl_seconds=60.0,
    )
    assert len(reclaimed) == 1
    assert reclaimed[0]["job_id"] == claim_job_id
    assert reclaimed[0]["fencing_generation"] == 3
    # Admit pid_claim so only pid_active and pid_expired remain for recovery tests
    queue.mark_downloaded(
        claim_job_id, bytes_downloaded=10, owner_token="worker_2", fencing_generation=3
    )
    queue.mark_admitted(claim_job_id, owner_token="worker_2", fencing_generation=3)

    # 2. Enqueue pid_active and pid_expired; worker_1 holds unexpired lease on pid_active (gen=2, TTL=120s)
    #    and short lease on pid_expired (gen=2, TTL=0.25s)
    queue.enqueue_from_manifest(
        "old",
        "gh_fence",
        {
            "items": [
                {
                    "scene_id": pid_active,
                    "provider_product_id": pid_active,
                    "sensor": "sentinel2",
                    "acquisition_datetime": "2025-07-01T10:30:00Z",
                    "cloud_cover": 2.0,
                },
                {
                    "scene_id": pid_expired,
                    "provider_product_id": pid_expired,
                    "sensor": "sentinel2",
                    "acquisition_datetime": "2025-07-05T10:30:00Z",
                    "cloud_cover": 2.0,
                },
            ]
        },
        tenant_id="t1",
        farm_id="f1",
        max_attempts=5,
    )
    claimed_pair = queue.claim_next_batch(
        "old", limit=2, geometry_hash="gh_fence", tenant_id="t1", farm_id="f1",
        owner_token="worker_1", fencing_generation=2, lease_ttl_seconds=120.0,
    )
    assert len(claimed_pair) == 2
    pair_by_pid = {c["provider_product_id"]: c["job_id"] for c in claimed_pair}
    act_job_id = pair_by_pid[pid_active]
    exp_job_id = pair_by_pid[pid_expired]
    queue.renew_job_lease(act_job_id, owner_token="worker_1", fencing_generation=2, lease_ttl_seconds=120.0)
    queue.renew_job_lease(exp_job_id, owner_token="worker_1", fencing_generation=2, lease_ttl_seconds=0.25)

    queue.mark_downloaded(
        act_job_id,
        bytes_downloaded=put_active["byte_size"],
        content_sha256=put_active["content_sha256"],
        extraction_id=put_active["extraction_id"],
        extraction_request_hash=put_active["extraction_request_hash"],
        owner_token="worker_1",
        fencing_generation=2,
    )
    queue.mark_downloaded(
        exp_job_id,
        bytes_downloaded=put_expired["byte_size"],
        content_sha256=put_expired["content_sha256"],
        extraction_id=put_expired["extraction_id"],
        extraction_request_hash=put_expired["extraction_request_hash"],
        owner_token="worker_1",
        fencing_generation=2,
    )

    # While BOTH leases are unexpired, worker_2 recovery cannot touch worker_1's jobs
    protected_res = queue.recover_downloaded_unadmitted_jobs(
        plot_id="old",
        tenant_id="t1",
        farm_id="f1",
        observation_store=obs_store,
        owner_token="worker_2",
        fencing_generation=5,
        lease_ttl_seconds=60.0,
    )
    assert protected_res["total_unadmitted_found"] == 2
    assert protected_res["recoverable_count"] == 0
    assert queue.get_job(act_job_id)["owner_token"] == "worker_1"
    assert queue.get_job(act_job_id)["fencing_generation"] == 2

    # Even worker_1 itself gets LeaseLostError when passing regressive fencing_generation <= 2
    for regressive_gen in (1, 2):
        with pytest.raises(
            LeaseLostError, match=f"stale_or_regressive_fencing_generation:{regressive_gen}<=2"
        ):
            queue.recover_downloaded_unadmitted_jobs(
                plot_id="old",
                tenant_id="t1",
                farm_id="f1",
                observation_store=obs_store,
                owner_token="worker_1",
                fencing_generation=regressive_gen,
                lease_ttl_seconds=60.0,
            )

    # Wait for exp_job_id's 0.25s lease to expire while act_job_id's 120s lease remains active
    time.sleep(0.35)

    # worker_2 attempting recovery with regressive fencing_generation <= 2 on exp_job_id raises LeaseLostError
    for regressive_gen in (1, 2):
        with pytest.raises(
            LeaseLostError, match=f"stale_or_regressive_fencing_generation:{regressive_gen}<=2"
        ):
            queue.recover_downloaded_unadmitted_jobs(
                plot_id="old",
                tenant_id="t1",
                farm_id="f1",
                observation_store=obs_store,
                owner_token="worker_2",
                fencing_generation=regressive_gen,
                lease_ttl_seconds=60.0,
            )
    assert queue.get_job(exp_job_id)["owner_token"] == "worker_1"
    assert queue.get_job(exp_job_id)["fencing_generation"] == 2

    # worker_2 with fencing_generation=3 recovers ONLY exp_job_id; act_job_id remains protected for worker_1
    rec_res = queue.recover_downloaded_unadmitted_jobs(
        plot_id="old",
        tenant_id="t1",
        farm_id="f1",
        observation_store=obs_store,
        owner_token="worker_2",
        fencing_generation=3,
        lease_ttl_seconds=60.0,
    )
    assert rec_res["total_unadmitted_found"] == 2
    assert rec_res["recoverable_count"] == 1
    assert rec_res["jobs"][0]["job_id"] == exp_job_id
    assert rec_res["jobs"][0]["owner_token"] == "worker_2"
    assert rec_res["jobs"][0]["fencing_generation"] == 3

    act_after = queue.get_job(act_job_id)
    assert act_after["owner_token"] == "worker_1"
    assert act_after["fencing_generation"] == 2
    assert act_after["status"] == STATUS_DOWNLOADED


def test_v45c_quota_auth_and_quality_failure_handling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Quota exhaustion (StorageQuotaExceededError -> retryable), auth failure (PermanentDownloadError -> terminal),
    and quality rejection (QualityRejectedDownloadError -> REJECTED_QUALITY) are enforced end-to-end."""
    poly = _old_polygon()
    fresh_ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    def _run_adapter_with_single_scene(
        sub_dir: Path,
        scene_id: str,
        downloader: CDSEProcessBandDownloader,
        obs_store: ContentAddressedObservationStore,
    ) -> Tuple[Dict[str, Any], PersistentAcquisitionQueue]:
        manifest_path = sub_dir / "manifest.json"
        m = _build_scoped_frozen_manifest(
            plot_id="old",
            tenant_id="t1",
            farm_id="f1",
            geometry_hash="gh_fail",
            polygon_geojson=poly,
            start_date="2025-07-01",
            end_date="2025-07-31",
            verified_covered_windows=[{"start_date": "2025-07-01", "end_date": "2025-07-31"}],
            items=[{
                "scene_id": scene_id,
                "provider_product_id": scene_id,
                "sensor": "sentinel2",
                "acquisition_datetime": "2025-07-10T10:30:00Z",
                "cloud_cover": 2.0,
                "collection": "sentinel-2-l2a",
            }],
            discovered_at=fresh_ts,
        )
        save_catalogue_manifest(manifest_path, m)
        queue = PersistentAcquisitionQueue(sub_dir / "queue.sqlite3")
        adapter = SatelliteCatalogueAcquisitionAdapter(
            catalogue_client=CopernicusCDSECatalogueClient(
                http_post_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("manifest should be used"))
            ),
            default_polygon_geojson=poly,
            query_external_catalog=True,
            download_fn=downloader.download_item,
            default_refresh_weather=False,
            manifest_path=manifest_path,
            acquisition_queue=queue,
            observation_store=obs_store,
            tenant_id="t1",
            farm_id="f1",
            max_downloads_per_cycle=4,
        )
        res = adapter.reconcile_and_discover(
            plot_id="old",
            polygon_geojson=poly,
            scene_store=_DummySceneStore(sub_dir / "scenes"),
            worldline_events=[],
            geometry_hash="gh_fail",
            tenant_id="t1",
            farm_id="f1",
            start_date="2025-07-01",
            end_date="2025-07-31",
            query_external_catalog=True,
        )
        return res, queue

    # 1. Quota failure: StorageQuotaExceededError (pre-network disk floor & post-download quota) -> FAILED_RETRYABLE
    DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: DiskUsage(10_000_000_000, 9_900_000_000, 100_000_000))
    quota_http_calls: List[int] = []
    low_disk_store = ContentAddressedObservationStore(
        tmp_path / "quota_disk" / "obs_store",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=2.0,
    )
    dl_quota = CDSEProcessBandDownloader(
        low_disk_store,
        token_fn=lambda: "tok-ok",
        http_post_fn=lambda *_a, **_kw: quota_http_calls.append(1) or _MockHTTPResponse(200, b""),
    )
    res_quota, q_quota = _run_adapter_with_single_scene(
        tmp_path / "quota_disk", "S2A_QUOTA_DISK", dl_quota, low_disk_store
    )
    assert quota_http_calls == []  # failed closed before touching network!
    assert q_quota.get_queue_summary(plot_id="old")["status_counts"][STATUS_FAILED_RETRYABLE] == 1
    assert any("StorageQuotaExceededError" in e["error"] for e in res_quota["download_errors"])
    monkeypatch.undo()

    tiny_quota_store = ContentAddressedObservationStore(
        tmp_path / "quota_bytes" / "obs_store",
        max_storage_bytes=128,
        min_free_disk_gb=0.0,
    )
    dl_tiny = CDSEProcessBandDownloader(
        tiny_quota_store,
        token_fn=lambda: "tok-ok",
        http_post_fn=lambda *_a, **_kw: _MockHTTPResponse(
            200, _build_mock_cdse_tar_bytes(sensor="S2", provider_product_id="S2A_QUOTA_BYTES")
        ),
    )
    res_tiny, q_tiny = _run_adapter_with_single_scene(
        tmp_path / "quota_bytes", "S2A_QUOTA_BYTES", dl_tiny, tiny_quota_store
    )
    assert q_tiny.get_queue_summary(plot_id="old")["status_counts"][STATUS_FAILED_RETRYABLE] == 1
    assert any("StorageQuotaExceededError" in e["error"] for e in res_tiny["download_errors"])

    # 2. Auth failure: missing credentials (empty token / unset env) and HTTP 401 -> PermanentDownloadError -> FAILED_TERMINAL
    auth_store = ContentAddressedObservationStore(
        tmp_path / "auth_fail" / "obs_store",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
    )
    monkeypatch.delenv("SENTINEL_HUB_CLIENT_ID", raising=False)
    monkeypatch.delenv("SENTINEL_HUB_CLIENT_SECRET", raising=False)
    dl_no_creds = CDSEProcessBandDownloader(auth_store, token_fn=None)
    with pytest.raises(PermanentDownloadError, match="credentials_missing"):
        dl_no_creds.download_item(
            {
                "scene_id": "S2A_NO_CREDS",
                "provider_product_id": "S2A_NO_CREDS",
                "sensor": "sentinel2",
                "acquisition_datetime": "2025-07-10T10:30:00Z",
            },
            tmp_path / "auth_fail" / "scenes",
            polygon_geojson=poly,
            plot_id="old",
        )

    dl_401 = CDSEProcessBandDownloader(
        auth_store,
        token_fn=lambda: "bad-token",
        http_post_fn=lambda *_a, **_kw: _MockHTTPResponse(401, b"unauthorized"),
    )
    res_auth, q_auth = _run_adapter_with_single_scene(
        tmp_path / "auth_fail", "S2A_AUTH_401", dl_401, auth_store
    )
    assert q_auth.get_queue_summary(plot_id="old")["status_counts"][STATUS_FAILED_TERMINAL] == 1
    assert any("cdse_permanent_http_401" in e["error"] for e in res_auth["download_errors"])

    # 3. Quality failure: missing B04/B08 or low valid fraction -> QualityRejectedDownloadError -> REJECTED_QUALITY
    qual_store = ContentAddressedObservationStore(
        tmp_path / "quality_fail" / "obs_store",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
    )
    dl_missing_bands = CDSEProcessBandDownloader(
        qual_store,
        token_fn=lambda: "tok-ok",
        http_post_fn=lambda *_a, **_kw: _MockHTTPResponse(
            200,
            _build_mock_cdse_tar_bytes(
                sensor="S2",
                provider_product_id="S2A_QUAL_MISSING_BANDS",
                include_b04_b08=False,
            ),
        ),
    )
    res_q1, q_q1 = _run_adapter_with_single_scene(
        tmp_path / "quality_fail", "S2A_QUAL_MISSING_BANDS", dl_missing_bands, qual_store
    )
    assert q_q1.get_queue_summary(plot_id="old")["status_counts"][STATUS_REJECTED_QUALITY] == 1
    assert any("missing_B04_B08" in e["error"] for e in res_q1["download_errors"])

    # Low valid fraction (all DATAMASK = 0 -> valid_fraction=0.0 < min_valid_fraction)
    dl_zero_valid = CDSEProcessBandDownloader(
        qual_store,
        token_fn=lambda: "tok-ok",
        http_post_fn=lambda *_a, **_kw: _MockHTTPResponse(
            200,
            _build_mock_cdse_tar_bytes(
                sensor="S2",
                provider_product_id="S2A_QUAL_LOW_VALID",
                datamask_val=0,
                scl_val=0,
            ),
        ),
        min_valid_fraction=0.05,
    )
    res_q2, q_q2 = _run_adapter_with_single_scene(
        tmp_path / "quality_fail_vf", "S2A_QUAL_LOW_VALID", dl_zero_valid, qual_store
    )
    assert q_q2.get_queue_summary(plot_id="old")["status_counts"][STATUS_REJECTED_QUALITY] == 1
    assert any("qa_valid_fraction_below_threshold" in e["error"] for e in res_q2["download_errors"])

    # Transient HTTP 429 remains RetryableDownloadError
    dl_429 = CDSEProcessBandDownloader(
        qual_store,
        token_fn=lambda: "tok-ok",
        http_post_fn=lambda *_a, **_kw: _MockHTTPResponse(429, b"rate_limited"),
    )
    with pytest.raises(RetryableDownloadError, match="cdse_transient_http_429"):
        dl_429.download_item(
            {
                "scene_id": "S2A_429",
                "provider_product_id": "S2A_429",
                "sensor": "sentinel2",
                "acquisition_datetime": "2025-07-10T10:30:00Z",
            },
            tmp_path / "retry_429",
            polygon_geojson=poly,
            plot_id="old",
        )


# ===========================================================================
# (f) Regression: plot_snapshot_store.resolve_publication_authority
# ===========================================================================


@pytest.mark.parametrize(
    "kwargs",
    [
        # numerical_authority_claimed=False with explicit CERTIFIED_NUMERICAL
        {
            "publication_authority": "CERTIFIED_NUMERICAL",
            "frontend_payload": {"numerical_authority_claimed": False},
            "scientific_result": {},
        },
        {
            "publication_authority": "CERTIFIED_NUMERICAL",
            "frontend_payload": {},
            "scientific_result": {"numerical_authority_claimed": False},
        },
        {
            "publication_authority": None,
            "frontend_payload": {"publication_authority": "CERTIFIED_NUMERICAL", "numerical_authority_claimed": False},
            "scientific_result": {},
        },
        {
            "publication_authority": None,
            "frontend_payload": {},
            "scientific_result": {"publication_authority": "CERTIFIED_NUMERICAL", "numerical_authority_claimed": False},
        },
        {
            "publication_authority": "CERTIFIED_NUMERICAL",
            "frontend_payload": {},
            "scientific_result": {"asmae": {"numerical_authority_claimed": False}},
        },
        # numerical_authority_claimed=False with numerical digest / posterior record / state_means
        {
            "publication_authority": None,
            "frontend_payload": {"numerical_authority_claimed": False},
            "scientific_result": {"asmae_numerical_digest": "a" * 64},
        },
        {
            "publication_authority": None,
            "frontend_payload": {},
            "scientific_result": {"numerical_authority_claimed": False, "asmae_numerical_digest": "b" * 64},
        },
        {
            "publication_authority": None,
            "frontend_payload": {},
            "scientific_result": {"asmae": {"numerical_authority_claimed": False, "asmae_numerical_digest": "c" * 64}},
        },
        {
            "publication_authority": None,
            "frontend_payload": {"numerical_authority_claimed": False, "asmae_proof": {"numerical_vector_hash": "d" * 64}},
            "scientific_result": {},
        },
        # Nested scientific_result.asmae.claims_numerical_authority=False with CERTIFIED_NUMERICAL
        {
            "publication_authority": "CERTIFIED_NUMERICAL",
            "frontend_payload": {},
            "scientific_result": {"asmae": {"claims_numerical_authority": False}},
        },
        {
            "publication_authority": None,
            "frontend_payload": {"publication_authority": "CERTIFIED_NUMERICAL"},
            "scientific_result": {"asmae": {"claims_numerical_authority": False}},
        },
        {
            "publication_authority": None,
            "frontend_payload": {},
            "scientific_result": {"publication_authority": "CERTIFIED_NUMERICAL", "asmae": {"claims_numerical_authority": False}},
        },
        # Nested scientific_result.asmae.claims_numerical_authority=False with digest / numerical evidence
        {
            "publication_authority": None,
            "frontend_payload": {},
            "scientific_result": {"asmae_numerical_digest": "e" * 64, "asmae": {"claims_numerical_authority": False}},
        },
        {
            "publication_authority": None,
            "frontend_payload": {},
            "scientific_result": {"asmae": {"claims_numerical_authority": False, "asmae_numerical_digest": "f" * 64}},
        },
        {
            "publication_authority": None,
            "frontend_payload": {},
            "scientific_result": {"asmae": {"claims_numerical_authority": False, "state_means": {"root_zone_moisture": 0.31}}},
        },
        {
            "publication_authority": None,
            "frontend_payload": {"scientific_evidence_lineage": {"asmae_posterior_vector_hash": "1" * 64}},
            "scientific_result": {"asmae": {"claims_numerical_authority": False}},
        },
    ],
)
def test_resolve_publication_authority_rejects_false_numerical_claims_with_certified_or_digest(kwargs: Dict[str, Any]):
    """plot_snapshot_store.resolve_publication_authority fails closed when numerical_authority_claimed=False
    or nested scientific_result.asmae.claims_numerical_authority=False appears alongside CERTIFIED_NUMERICAL or digest."""
    with pytest.raises(ValueError):
        plot_snapshot_store.resolve_publication_authority(**kwargs)


def test_resolve_publication_authority_allows_non_contradictory_diagnostic_and_contained():
    """Positive controls: consistent diagnostic/contained disclaimers without CERTIFIED_NUMERICAL/digest resolve cleanly."""
    assert plot_snapshot_store.resolve_publication_authority(
        frontend_payload={"numerical_authority_claimed": False},
        scientific_result={},
    ) == "DIAGNOSTIC_ONLY"
    assert plot_snapshot_store.resolve_publication_authority(
        frontend_payload={},
        scientific_result={"asmae": {"claims_numerical_authority": False}},
    ) == "DIAGNOSTIC_ONLY"
    assert plot_snapshot_store.resolve_publication_authority(
        frontend_payload={},
        scientific_result={"asmae": {"claims_numerical_authority": False}, "contained_proposal": True},
    ) == "CONTAINED_PROPOSAL"


@pytest.mark.parametrize(
    "kwargs",
    [
        # frontend_payload.asmae_numerical_digest with claims_numerical_authority=False in each container
        {
            "publication_authority": None,
            "frontend_payload": {"asmae_numerical_digest": "a" * 64, "claims_numerical_authority": False},
            "scientific_result": {},
        },
        {
            "publication_authority": None,
            "frontend_payload": {"asmae_numerical_digest": "b" * 64},
            "scientific_result": {"claims_numerical_authority": False},
        },
        {
            "publication_authority": None,
            "frontend_payload": {"asmae_numerical_digest": "c" * 64},
            "scientific_result": {"asmae": {"claims_numerical_authority": False}},
        },
        {
            "publication_authority": "DIAGNOSTIC_ONLY",
            "frontend_payload": {"asmae_numerical_digest": "d" * 64, "claims_numerical_authority": False},
            "scientific_result": {},
        },
        # scientific_result.asmae.publication_authority='CERTIFIED_NUMERICAL' with claims_numerical_authority=False
        {
            "publication_authority": None,
            "frontend_payload": {"claims_numerical_authority": False},
            "scientific_result": {"asmae": {"publication_authority": "CERTIFIED_NUMERICAL"}},
        },
        {
            "publication_authority": None,
            "frontend_payload": {},
            "scientific_result": {
                "claims_numerical_authority": False,
                "asmae": {"publication_authority": "CERTIFIED_NUMERICAL"},
            },
        },
        {
            "publication_authority": None,
            "frontend_payload": {},
            "scientific_result": {
                "asmae": {"publication_authority": "CERTIFIED_NUMERICAL", "claims_numerical_authority": False},
            },
        },
        # Combined conflicting declarations / nested digest + nested CERTIFIED_NUMERICAL
        {
            "publication_authority": None,
            "frontend_payload": {"publication_authority": "DIAGNOSTIC_ONLY", "claims_numerical_authority": False},
            "scientific_result": {"asmae": {"publication_authority": "CERTIFIED_NUMERICAL"}},
        },
        {
            "publication_authority": None,
            "frontend_payload": {"asmae_numerical_digest": "e" * 64},
            "scientific_result": {
                "asmae": {"publication_authority": "CERTIFIED_NUMERICAL", "claims_numerical_authority": False},
            },
        },
    ],
)
def test_resolve_publication_authority_nested_edge_placements(kwargs: Dict[str, Any]):
    """frontend_payload.asmae_numerical_digest and scientific_result.asmae.publication_authority='CERTIFIED_NUMERICAL'
    fail closed when claims_numerical_authority=False appears in any nested or top-level container."""
    with pytest.raises(ValueError):
        plot_snapshot_store.resolve_publication_authority(**kwargs)


# ===========================================================================
# (g) V45-Wave2A Regression Suite (P4, P5, P7, P8, P9, P10, P11, P12)
# ===========================================================================


def test_v45_p4_unfenced_admitted_job_rejects_mark_downloaded_backward_transition(tmp_path: Path):
    """P4: An unfenced ADMITTED job rejects backward transition via mark_downloaded with LeaseLostError."""
    queue = PersistentAcquisitionQueue(tmp_path / "queue_p4.sqlite3")
    pid = "S2A_P4_UNFENCED_ADMITTED"
    queue.enqueue_from_manifest(
        "old",
        "gh_p4",
        {
            "items": [
                {
                    "scene_id": pid,
                    "provider_product_id": pid,
                    "sensor": "sentinel2",
                    "acquisition_datetime": "2025-07-10T10:30:00Z",
                    "cloud_cover": 2.0,
                }
            ]
        },
        tenant_id="t1",
        farm_id="f1",
    )

    claimed = queue.claim_next_batch(
        "old",
        limit=1,
        geometry_hash="gh_p4",
        tenant_id="t1",
        farm_id="f1",
        owner_token=None,
        fencing_generation=None,
    )
    assert len(claimed) == 1
    job_id = claimed[0]["job_id"]
    assert claimed[0]["owner_token"] is None
    assert claimed[0]["fencing_generation"] == 0

    queue.mark_downloaded(job_id, bytes_downloaded=128)
    queue.mark_admitted(job_id)

    admitted_row = queue.get_job(job_id)
    assert admitted_row["status"] == STATUS_ADMITTED
    assert admitted_row["owner_token"] is None
    assert admitted_row["fencing_generation"] == 0

    with pytest.raises(LeaseLostError, match="invalid_job_status_for_transition"):
        queue.mark_downloaded(job_id, bytes_downloaded=256)

    with pytest.raises(LeaseLostError, match="unfenced_job_rejects_owner_or_generation_claim"):
        queue.mark_downloaded(
            job_id,
            bytes_downloaded=256,
            owner_token="stale-worker",
            fencing_generation=1,
        )

    after = queue.get_job(job_id)
    assert after["status"] == STATUS_ADMITTED
    assert after["bytes_downloaded"] == 128


def test_v45_p5_enqueue_without_extraction_id_then_enqueue_or_mark_downloaded_with_extraction_id(
    tmp_path: Path,
):
    """P5: Enqueuing without extraction_id followed by enqueue or mark_downloaded with extraction_id
    never raises sqlite3.IntegrityError."""
    queue = PersistentAcquisitionQueue(tmp_path / "queue_p5.sqlite3")

    # Subcase 1: enqueue(no extraction_id) -> enqueue(with extraction_id) upgrades existing PENDING row
    pid_a = "S2A_P5_ENQUEUE_UPGRADE"
    manifest_a = {
        "items": [
            {
                "scene_id": pid_a,
                "provider_product_id": pid_a,
                "sensor": "sentinel2",
                "acquisition_datetime": "2025-07-11T10:30:00Z",
                "cloud_cover": 3.0,
            }
        ]
    }
    res_a1 = queue.enqueue_from_manifest("old", "gh_p5_a", manifest_a, tenant_id="t1", farm_id="f1")
    assert res_a1["enqueued_count"] == 1

    try:
        res_a2 = queue.enqueue_from_manifest(
            "old",
            "gh_p5_a",
            manifest_a,
            tenant_id="t1",
            farm_id="f1",
            extraction_id="ext_p5_aaa",
            extraction_request_hash="a" * 64,
        )
    except sqlite3.IntegrityError as exc:  # pragma: no cover - regression guard
        pytest.fail(f"enqueue_from_manifest raised sqlite3.IntegrityError: {exc}")

    assert res_a2["already_present_count"] == 1
    with queue._connect() as conn:
        rows_a = conn.execute(
            "SELECT * FROM acquisition_jobs WHERE provider_product_id = ?;",
            (pid_a,),
        ).fetchall()
    assert len(rows_a) == 1
    assert rows_a[0]["extraction_id"] == "ext_p5_aaa"
    assert rows_a[0]["status"] == STATUS_PENDING

    # Subcase 2: enqueue(no extraction_id) -> claim -> enqueue(with extraction_id) -> mark_downloaded(with extraction_id)
    pid_b = "S2A_P5_MARK_DOWNLOADED_COLLISION"
    manifest_b = {
        "items": [
            {
                "scene_id": pid_b,
                "provider_product_id": pid_b,
                "sensor": "sentinel2",
                "acquisition_datetime": "2025-07-12T10:30:00Z",
                "cloud_cover": 4.0,
            }
        ]
    }
    queue.enqueue_from_manifest("old", "gh_p5_b", manifest_b, tenant_id="t1", farm_id="f1")
    claimed_b = queue.claim_next_batch(
        "old",
        limit=1,
        geometry_hash="gh_p5_b",
        tenant_id="t1",
        farm_id="f1",
        owner_token="worker_p5",
        fencing_generation=1,
    )
    assert len(claimed_b) == 1
    job_b_id = claimed_b[0]["job_id"]
    assert claimed_b[0]["extraction_id"] is None

    try:
        queue.enqueue_from_manifest(
            "old",
            "gh_p5_b",
            manifest_b,
            tenant_id="t1",
            farm_id="f1",
            extraction_id="ext_p5_bbb",
            extraction_request_hash="b" * 64,
        )
        queue.mark_downloaded(
            job_b_id,
            bytes_downloaded=512,
            content_sha256="1" * 64,
            extraction_id="ext_p5_bbb",
            extraction_request_hash="b" * 64,
            owner_token="worker_p5",
            fencing_generation=1,
        )
    except sqlite3.IntegrityError as exc:  # pragma: no cover - regression guard
        pytest.fail(f"enqueue/mark_downloaded raised sqlite3.IntegrityError: {exc}")

    job_b_after = queue.get_job(job_b_id)
    assert job_b_after["status"] == STATUS_DOWNLOADED
    assert job_b_after["extraction_id"] == "ext_p5_bbb"

    # Subcase 3: enqueue(no extraction_id) -> claim -> mark_downloaded(with extraction_id) directly
    pid_c = "S2A_P5_DIRECT_MARK_DOWNLOADED"
    queue.enqueue_from_manifest(
        "old",
        "gh_p5_c",
        {
            "items": [
                {
                    "scene_id": pid_c,
                    "provider_product_id": pid_c,
                    "sensor": "sentinel2",
                    "acquisition_datetime": "2025-07-13T10:30:00Z",
                    "cloud_cover": 2.0,
                }
            ]
        },
        tenant_id="t1",
        farm_id="f1",
    )
    claimed_c = queue.claim_next_batch(
        "old",
        limit=1,
        geometry_hash="gh_p5_c",
        tenant_id="t1",
        farm_id="f1",
        owner_token="worker_p5",
        fencing_generation=1,
    )
    job_c_id = claimed_c[0]["job_id"]
    try:
        queue.mark_downloaded(
            job_c_id,
            bytes_downloaded=256,
            content_sha256="2" * 64,
            extraction_id="ext_p5_ccc",
            extraction_request_hash="c" * 64,
            owner_token="worker_p5",
            fencing_generation=1,
        )
    except sqlite3.IntegrityError as exc:  # pragma: no cover - regression guard
        pytest.fail(f"direct mark_downloaded raised sqlite3.IntegrityError: {exc}")

    job_c_after = queue.get_job(job_c_id)
    assert job_c_after["status"] == STATUS_DOWNLOADED
    assert job_c_after["extraction_id"] == "ext_p5_ccc"


@pytest.mark.parametrize(
    "kwargs",
    [
        # claims_numerical_authority=False alongside frontend_payload.state_means
        {
            "publication_authority": None,
            "frontend_payload": {
                "claims_numerical_authority": False,
                "state_means": {"root_zone_moisture": 0.31},
            },
            "scientific_result": {},
        },
        {
            "publication_authority": "DIAGNOSTIC_ONLY",
            "frontend_payload": {"state_means": {"root_zone_moisture": 0.31}},
            "scientific_result": {"claims_numerical_authority": False},
        },
        # claims_numerical_authority=False alongside scientific_result.asmae_proof.numerical_vector_hash
        {
            "publication_authority": None,
            "frontend_payload": {"claims_numerical_authority": False},
            "scientific_result": {"asmae_proof": {"numerical_vector_hash": "a" * 64}},
        },
        {
            "publication_authority": None,
            "frontend_payload": {},
            "scientific_result": {
                "claims_numerical_authority": False,
                "asmae_proof": {"numerical_vector_hash": "b" * 64},
            },
        },
        # claims_numerical_authority=False alongside scientific_result.scientific_evidence_lineage.asmae_posterior_vector_hash
        {
            "publication_authority": None,
            "frontend_payload": {"claims_numerical_authority": False},
            "scientific_result": {
                "scientific_evidence_lineage": {"asmae_posterior_vector_hash": "c" * 64}
            },
        },
        {
            "publication_authority": None,
            "frontend_payload": {},
            "scientific_result": {
                "claims_numerical_authority": False,
                "scientific_evidence_lineage": {"asmae_posterior_vector_hash": "d" * 64},
            },
        },
        # frontend_payload.asmae.claims_numerical_authority=False + scientific_result.asmae_numerical_digest
        {
            "publication_authority": None,
            "frontend_payload": {"asmae": {"claims_numerical_authority": False}},
            "scientific_result": {"asmae_numerical_digest": "e" * 64},
        },
        {
            "publication_authority": "DIAGNOSTIC_ONLY",
            "frontend_payload": {"asmae": {"claims_numerical_authority": False}},
            "scientific_result": {"asmae_numerical_digest": "f" * 64},
        },
    ],
)
def test_v45_p7_resolve_publication_authority_rejects_contradictory_nested_evidence(kwargs: Dict[str, Any]):
    """P7: claims_numerical_authority=False alongside frontend_payload.state_means,
    scientific_result.asmae_proof.numerical_vector_hash,
    scientific_result.scientific_evidence_lineage.asmae_posterior_vector_hash, or
    frontend_payload.asmae.claims_numerical_authority=False + scientific_result.asmae_numerical_digest
    all raise ValueError."""
    with pytest.raises(ValueError):
        plot_snapshot_store.resolve_publication_authority(**kwargs)


def test_v45_p8_unqueued_reconcile_and_discover_forwards_tenant_and_farm_id(tmp_path: Path):
    """P8: Unqueued SatelliteCatalogueAcquisitionAdapter.reconcile_and_discover forwards
    tenant_id and farm_id to download_fn."""
    poly = _old_polygon()
    scene_id = "S2A_MSIL2A_20250715T103021_N0510_R108_T31SDA"

    def _mock_stac(_url: str, _payload: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "type": "FeatureCollection",
            "features": [_make_stac_feature(scene_id, "2025-07-15T10:30:21Z")],
            "links": [],
        }

    recorded_calls: List[Dict[str, Any]] = []

    def _recording_download_fn(
        item: Mapping[str, Any],
        target_root: Path,
        *,
        polygon_geojson: Any = None,
        plot_id: str = "",
        geometry_hash: str = "",
        tenant_id: str = "",
        farm_id: str = "",
    ) -> Dict[str, Any]:
        recorded_calls.append(
            {
                "scene_id": item.get("scene_id"),
                "target_root": target_root,
                "polygon_geojson": polygon_geojson,
                "plot_id": plot_id,
                "geometry_hash": geometry_hash,
                "tenant_id": tenant_id,
                "farm_id": farm_id,
            }
        )
        return {"downloaded": True, "download_time": "2025-07-15T12:00:00Z"}

    adapter = SatelliteCatalogueAcquisitionAdapter(
        catalogue_client=CopernicusCDSECatalogueClient(http_post_fn=_mock_stac),
        default_polygon_geojson=poly,
        query_external_catalog=True,
        download_fn=_recording_download_fn,
        default_refresh_weather=False,
        acquisition_queue=None,
        tenant_id="tenant_default",
        farm_id="farm_default",
        max_downloads_per_cycle=4,
    )

    res_explicit = adapter.reconcile_and_discover(
        plot_id="old",
        polygon_geojson=poly,
        scene_store=_DummySceneStore(tmp_path / "scenes_explicit"),
        worldline_events=[],
        geometry_hash="gh_p8_explicit",
        tenant_id="t_p8_override",
        farm_id="f_p8_override",
        start_date="2025-07-01",
        end_date="2025-07-31",
        query_external_catalog=True,
    )
    assert res_explicit["queue_summary"] is None
    assert res_explicit["downloaded_scene_ids"] == [scene_id]
    assert len(recorded_calls) == 1
    assert recorded_calls[0]["tenant_id"] == "t_p8_override"
    assert recorded_calls[0]["farm_id"] == "f_p8_override"
    assert recorded_calls[0]["plot_id"] == "old"
    assert recorded_calls[0]["geometry_hash"] == "gh_p8_explicit"

    recorded_calls.clear()
    res_default = adapter.reconcile_and_discover(
        plot_id="old",
        polygon_geojson=poly,
        scene_store=_DummySceneStore(tmp_path / "scenes_default"),
        worldline_events=[],
        geometry_hash="gh_p8_default",
        start_date="2025-07-01",
        end_date="2025-07-31",
        query_external_catalog=True,
    )
    assert res_default["queue_summary"] is None
    assert res_default["downloaded_scene_ids"] == [scene_id]
    assert len(recorded_calls) == 1
    assert recorded_calls[0]["tenant_id"] == "tenant_default"
    assert recorded_calls[0]["farm_id"] == "farm_default"


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"bbox": [2.655, 36.507, float("nan"), 36.512]},
        {"bbox": [2.655, float("inf"), 2.660, 36.512]},
        {"bbox": [float("-inf"), 36.507, 2.660, 36.512]},
        {"affine_transform": [2.655, float("nan"), 0.0, 36.512, 0.0, -0.0001]},
        {"affine_transform": [2.655, 0.0001, 0.0, float("inf"), 0.0, -0.0001]},
        {"affine_transform": [2.655, 0.0001, 0.0, 36.512, 0.0, float("-inf")]},
    ],
)
def test_v45_p9_non_finite_bbox_or_affine_transform_raises_content_integrity_error(
    tmp_path: Path, bad_kwargs: Dict[str, Any]
):
    """P9: NaN or +/-Inf in bbox or affine_transform raises ContentIntegrityError."""
    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_p9",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
    )
    pid = "S2A_P9_NON_FINITE"
    base_params: Dict[str, Any] = {
        "acquisition_datetime": "2025-07-10T10:30:00Z",
        "crs": "EPSG:4326",
        "affine_transform": [2.655, 0.0001, 0.0, 36.512, 0.0, -0.0001],
        "width": 8,
        "height": 8,
        "bbox": [2.655, 36.507, 2.660, 36.512],
        "pixel_resolution_m": 10.0,
    }
    base_params.update(bad_kwargs)

    with pytest.raises(ContentIntegrityError, match="non_finite_extraction_parameter"):
        compute_extraction_id(
            sensor="S2",
            provider_product_id=pid,
            bands=["B04", "B08", "SCL", "DATAMASK"],
            **base_params,
        )

    with pytest.raises(ContentIntegrityError, match="non_finite_extraction_parameter"):
        obs_store.put_product(
            sensor="S2",
            provider_product_id=pid,
            bands=_make_s2_bands(0.08, 0.42),
            metadata={"scene_id": pid},
            **base_params,
        )

    assert obs_store.get_product("S2", pid) is None


def test_v45_p10_caller_supplied_partial_content_sha256_cannot_bypass_band_digest_conflict(tmp_path: Path):
    """P10: Caller-supplied content_sha256 matching an existing extraction cannot bypass
    per-band digest conflict detection in put_product."""
    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_p10",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
    )
    pid = "S2A_P10_PARTIAL_SHA_BYPASS"
    ext_params: Dict[str, Any] = {
        "acquisition_datetime": "2025-07-10T10:30:00Z",
        "crs": "EPSG:4326",
        "affine_transform": [2.655, 0.0001, 0.0, 36.512, 0.0, -0.0001],
        "width": 8,
        "height": 8,
        "bbox": [2.655, 36.507, 2.660, 36.512],
        "pixel_resolution_m": 10.0,
    }

    bands_original = _make_s2_bands(0.08, 0.35)
    put_orig = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=bands_original,
        metadata={"scene_id": pid},
        requested_bands=["B04", "B08", "SCL", "DATAMASK"],
        **ext_params,
    )

    # Attempt to overwrite/reuse the same extraction_id with altered band values
    # while forging content_sha256 to match the stored product's digest.
    bands_tampered = _make_s2_bands(0.08, 0.77)
    with pytest.raises(ContentIntegrityError, match="conflicting_band_digests_for_extraction"):
        obs_store.put_product(
            sensor="S2",
            provider_product_id=pid,
            bands=bands_tampered,
            metadata={"scene_id": pid},
            requested_bands=["B04", "B08", "SCL", "DATAMASK"],
            content_sha256=put_orig["content_sha256"],
            **ext_params,
        )

    # Partial subset of bands with forged content_sha256 also cannot bypass band-digest check.
    bands_partial = {
        "B04": bands_original["B04"],
        "B08": bands_original["B08"],
    }
    with pytest.raises(ContentIntegrityError, match="conflicting_band_digests_for_extraction"):
        obs_store.put_product(
            sensor="S2",
            provider_product_id=pid,
            bands=bands_partial,
            metadata={"scene_id": pid},
            requested_bands=["B04", "B08", "SCL", "DATAMASK"],
            content_sha256=put_orig["content_sha256"],
            **ext_params,
        )

    rs = RasterStore()
    b08_stored = rs.load_band(str(Path(put_orig["blob_dir"]) / "B08.npz"))
    assert np.allclose(b08_stored, 0.35)


def test_v45_p11_metadata_content_hash_mismatch_rejected_by_put_product(tmp_path: Path):
    """P11: metadata['content_hash'] != content_sha256 is rejected by put_product on both
    initial store and deduplication hit."""
    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_p11",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
    )
    pid = "S2A_P11_META_HASH"
    ext_params: Dict[str, Any] = {
        "acquisition_datetime": "2025-07-10T10:30:00Z",
        "crs": "EPSG:4326",
        "affine_transform": [2.655, 0.0001, 0.0, 36.512, 0.0, -0.0001],
        "width": 8,
        "height": 8,
        "bbox": [2.655, 36.507, 2.660, 36.512],
        "pixel_resolution_m": 10.0,
    }
    bands = _make_s2_bands(0.09, 0.44)

    with pytest.raises(ContentIntegrityError, match="metadata_content_hash_mismatch"):
        obs_store.put_product(
            sensor="S2",
            provider_product_id=pid,
            bands=bands,
            metadata={"scene_id": pid, "content_hash": "0" * 64},
            **ext_params,
        )
    assert obs_store.get_product("S2", pid) is None

    with pytest.raises(ContentIntegrityError, match="metadata_content_hash_mismatch"):
        obs_store.put_product(
            sensor="S2",
            provider_product_id=pid,
            bands=bands,
            metadata={"scene_id": pid, "content_hash": f"sha256:{'f' * 64}"},
            **ext_params,
        )
    assert obs_store.get_product("S2", pid) is None

    put_ok = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=bands,
        metadata={"scene_id": pid},
        **ext_params,
    )
    true_sha = put_ok["content_sha256"]

    with pytest.raises(ContentIntegrityError, match="metadata_content_hash_mismatch"):
        obs_store.put_product(
            sensor="S2",
            provider_product_id=pid,
            bands=bands,
            metadata={"scene_id": pid, "content_hash": "a" * 64},
            **ext_params,
        )

    put_dedup = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=bands,
        metadata={"scene_id": pid, "content_hash": f"sha256:{true_sha}"},
        **ext_params,
    )
    assert put_dedup["deduplicated_hit"] is True
    assert put_dedup["content_sha256"] == true_sha


def test_v45_p12_recover_downloaded_unadmitted_jobs_owner_none_regressive_gen_raises_lease_lost(
    tmp_path: Path,
):
    """P12: recover_downloaded_unadmitted_jobs(fencing_generation=1) with owner_token=None
    raises LeaseLostError on a job with regressive fencing_generation."""
    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_p12",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
    )
    queue = PersistentAcquisitionQueue(tmp_path / "queue_p12.sqlite3")
    pid = "S2A_P12_OWNER_NONE_REGRESSIVE"
    ext_params: Dict[str, Any] = {
        "acquisition_datetime": "2025-07-10T10:30:00Z",
        "crs": "EPSG:4326",
        "affine_transform": [2.655, 0.0001, 0.0, 36.512, 0.0, -0.0001],
        "width": 8,
        "height": 8,
        "bbox": [2.655, 36.507, 2.660, 36.512],
        "pixel_resolution_m": 10.0,
    }
    put_res = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=_make_s2_bands(0.08, 0.42),
        metadata={"scene_id": pid},
        **ext_params,
    )

    queue.enqueue_from_manifest(
        "old",
        "gh_p12",
        {
            "items": [
                {
                    "scene_id": pid,
                    "provider_product_id": pid,
                    "sensor": "sentinel2",
                    "acquisition_datetime": "2025-07-10T10:30:00Z",
                    "cloud_cover": 2.0,
                }
            ]
        },
        tenant_id="t1",
        farm_id="f1",
    )
    claimed = queue.claim_next_batch(
        "old",
        limit=1,
        geometry_hash="gh_p12",
        tenant_id="t1",
        farm_id="f1",
        owner_token="worker_p12",
        fencing_generation=2,
        lease_ttl_seconds=0.2,
    )
    job_id = claimed[0]["job_id"]
    queue.mark_downloaded(
        job_id,
        bytes_downloaded=put_res["byte_size"],
        content_sha256=put_res["content_sha256"],
        extraction_id=put_res["extraction_id"],
        extraction_request_hash=put_res["extraction_request_hash"],
        owner_token="worker_p12",
        fencing_generation=2,
    )

    # Wait for the worker lease to expire so owner_token=None does not skip due to active lease.
    time.sleep(0.3)

    with pytest.raises(LeaseLostError, match="stale_or_regressive_fencing_generation:1<=2"):
        queue.recover_downloaded_unadmitted_jobs(
            plot_id="old",
            tenant_id="t1",
            farm_id="f1",
            observation_store=obs_store,
            owner_token=None,
            fencing_generation=1,
        )

    job_after = queue.get_job(job_id)
    assert job_after["status"] == STATUS_DOWNLOADED
    assert job_after["fencing_generation"] == 2
    assert job_after["owner_token"] == "worker_p12"

    # Also verify unowned fenced job (owner_token=None, fencing_generation=2) raises LeaseLostError
    pid_unowned = "S2A_P12_UNOWNED_FENCED"
    put_unowned = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid_unowned,
        bands=_make_s2_bands(0.08, 0.42),
        metadata={"scene_id": pid_unowned},
        **{**ext_params, "acquisition_datetime": "2025-07-11T10:30:00Z"},
    )
    queue.enqueue_from_manifest(
        "old_p12_unowned",
        "gh_p12_unowned",
        {
            "items": [
                {
                    "scene_id": pid_unowned,
                    "provider_product_id": pid_unowned,
                    "sensor": "sentinel2",
                    "acquisition_datetime": "2025-07-11T10:30:00Z",
                    "cloud_cover": 2.0,
                }
            ]
        },
        tenant_id="t1",
        farm_id="f1",
    )
    claimed_unowned = queue.claim_next_batch(
        "old_p12_unowned",
        limit=1,
        geometry_hash="gh_p12_unowned",
        tenant_id="t1",
        farm_id="f1",
        owner_token=None,
        fencing_generation=2,
        lease_ttl_seconds=60.0,
    )
    unowned_job_id = claimed_unowned[0]["job_id"]
    queue.mark_downloaded(
        unowned_job_id,
        bytes_downloaded=put_unowned["byte_size"],
        content_sha256=put_unowned["content_sha256"],
        extraction_id=put_unowned["extraction_id"],
        extraction_request_hash=put_unowned["extraction_request_hash"],
        owner_token=None,
        fencing_generation=2,
    )

    with pytest.raises(LeaseLostError, match="stale_or_regressive_fencing_generation:1<=2"):
        queue.recover_downloaded_unadmitted_jobs(
            plot_id="old_p12_unowned",
            tenant_id="t1",
            farm_id="f1",
            observation_store=obs_store,
            owner_token=None,
            fencing_generation=1,
        )

    unowned_after = queue.get_job(unowned_job_id)
    assert unowned_after["status"] == STATUS_DOWNLOADED
    assert unowned_after["fencing_generation"] == 2
    assert unowned_after["owner_token"] is None


# ===========================================================================
# (g) V45-Gate2 Wave2B Edge Tests
# ===========================================================================


def _recompute_snapshot_sha256(doc: Dict[str, Any], *, drop_key: str) -> str:
    hashable = {
        k: v
        for k, v in doc.items()
        if not k.endswith("_ref") and k != drop_key
    }
    raw = json.dumps(hashable, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def test_v45_edge1_reader_load_and_admission_reject_certified_numerical_with_false_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Reader-time load_latest_plot_snapshot & evaluate_snapshot_admission reject
    CERTIFIED_NUMERICAL + claims_numerical_authority=False with INVALID_AUTHORITY_CONTAINMENT."""
    from services.agribrain.common.plot_namespace import PlotNamespace
    from services.agribrain.layer05_asmae import snapshot_store
    from services.agribrain.layer10_sire.surface_contract import (
        RENDER_AUTHORIZATION_VERSION,
        SURFACES_SCHEMA_VERSION,
    )
    from services.agribrain.layer1_fusion.truth_bridge import compute_asmae_vector_numerical_hash

    monkeypatch.setattr(plot_snapshot_store, "PLOT_SNAPSHOT_ROOT", tmp_path / "plot_snapshots")
    monkeypatch.setattr(snapshot_store, "SNAPSHOT_DIR", tmp_path / "asmae_snapshots")
    monkeypatch.setattr(snapshot_store, "SNAPSHOT_NODE_DIR", tmp_path / "asmae_snapshots" / "nodes")
    plot_snapshot_store.clear_canonical_snapshot_cache()

    ns = PlotNamespace(tenant_id="tenant-edge1", farm_id="farm-edge1", plot_id="plot-edge1")
    geom_hash = "geom-edge1-" + ("a" * 53)
    states = {"root_zone_moisture": 0.34, "canopy_vigor": 0.61}
    sigmas = {"root_zone_moisture": 0.015, "canopy_vigor": 0.022}
    vec_hash = compute_asmae_vector_numerical_hash(states, sigmas)
    num_rec = {"states": states, "sigmas": sigmas, "numerical_vector_hash": vec_hash}

    sci_res = {
        "plot_id": ns.plot_id,
        "content_hash": "content-hash-edge1",
        "crop_posterior_lineage": "crop-lineage-edge1",
        "crop_worldline_event_id": "crop-event-edge1",
        "phenology_worldline_event_id": "phenology-event-edge1",
        "crop_influence_manifest_hash": "manifest-hash-edge1",
        "crop_evidence_ledger_hash": "ledger-hash-edge1",
        "plot_state_artifact": {"as_of": "2026-08-21T00:00:00+00:00"},
        "publication_authority": "CERTIFIED_NUMERICAL",
        "claims_numerical_authority": True,
        "asmae_posterior_numerical_record": num_rec,
        "asmae_numerical_digest": vec_hash,
        "raster_maps": {},
    }
    ref = snapshot_store.publish_latest_snapshot(sci_res, context_hash="ctx-edge1", geometry_hash=geom_hash)
    sci_res["snapshot_ref"] = ref
    snap_id = sci_res["snapshot_id"]

    fe_payload = {
        "version": SURFACES_SCHEMA_VERSION,
        "surface_schema_version": SURFACES_SCHEMA_VERSION,
        "intelligence_snapshot_id": snap_id,
        "plot_id": ns.plot_id,
        "publication_id": f"pub-{snap_id}",
        "publication_run_id": f"run-{snap_id}",
        "run_id": f"run-{snap_id}",
        "pipeline_state": "terminal_layer10_published",
        "publication_status": "VALID_NORMAL",
        "render_authorization_version": RENDER_AUTHORIZATION_VERSION,
        "render_authorizations": {"canopy": {"authorized": True}},
        "publication_authority": "CERTIFIED_NUMERICAL",
        "claims_numerical_authority": True,
        "asmae_posterior_numerical_record": num_rec,
        "asmae_proof": {"proof_id": f"proof-{snap_id}", "status": "valid", "numerical_vector_hash": vec_hash},
        "scientific_evidence_lineage": {
            "crop_posterior_lineage": "crop-lineage-edge1",
            "crop_worldline_event_id": "crop-event-edge1",
            "phenology_worldline_event_id": "phenology-event-edge1",
            "asmae_posterior_vector_hash": vec_hash,
        },
        "mode_display_state": {"canopy": {"canRenderPixels": True}},
        "source_policy_display_state": {"requested_policy": "satellite"},
        "core_asmae_evidence_state": {"state": "nominal", "content_hash": "dummy_content_hash"},
        "publication_surface_state": {"state": "provider_surface"},
        "surfaces": [{
            "surface_id": "surface-canopy-ndvi",
            "surface_type": "canopy_vigor",
            "values": [[0.52]],
            "resolution_m": 10.0,
            "content_hash": "dummy_hash_edge1",
        }],
    }

    job_id = "job-edge1-1"
    plot_snapshot_store.publish_canonical_plot_snapshot(
        namespace=ns,
        geometry_hash=geom_hash,
        snapshot_id=snap_id,
        asmae_result=sci_res,
        frontend_payload=fe_payload,
        job_id=job_id,
        manifest_hash="manifest-edge1",
        publication_authority="CERTIFIED_NUMERICAL",
    )

    # Simulate an unvalidated/corrupted persisted publication where publication_authority is
    # CERTIFIED_NUMERICAL while frontend_payload.claims_numerical_authority is False, keeping
    # file/commit hashes valid so reader-time authority containment must catch it.
    plot_dir = plot_snapshot_store._plot_dir(ns)
    safe_job = hashlib.sha256(job_id.encode("utf-8")).hexdigest()[:32]
    pub_path = plot_dir / "publications" / f"{safe_job}.json"
    rcpt_path = plot_dir / "receipts" / f"{safe_job}.json"
    head_path = plot_dir / "head.json"
    commits_path = plot_dir / "commits.jsonl"

    pub_doc = json.loads(pub_path.read_text(encoding="utf-8"))
    pub_doc["frontend_payload"]["claims_numerical_authority"] = False
    new_pub_hash = _recompute_snapshot_sha256(pub_doc, drop_key="publication_hash")
    pub_doc["publication_hash"] = new_pub_hash
    pub_path.write_text(json.dumps(pub_doc, sort_keys=True), encoding="utf-8")

    rcpt_doc = json.loads(rcpt_path.read_text(encoding="utf-8"))
    rcpt_doc["frontend_publication_hash"] = new_pub_hash
    new_rcpt_hash = _recompute_snapshot_sha256(rcpt_doc, drop_key="receipt_hash")
    rcpt_doc["receipt_hash"] = new_rcpt_hash
    rcpt_path.write_text(json.dumps(rcpt_doc, sort_keys=True), encoding="utf-8")

    commits_lines = [json.loads(ln) for ln in commits_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    commits_lines[-1]["frontend_publication_hash"] = new_pub_hash
    commits_lines[-1]["publication_receipt_hash"] = new_rcpt_hash
    commit_hashable = {k: v for k, v in commits_lines[-1].items() if k != "commit_hash"}
    new_commit_hash = hashlib.sha256(
        json.dumps(commit_hashable, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    commits_lines[-1]["commit_hash"] = new_commit_hash
    commits_path.write_text(
        "\n".join(json.dumps(c, sort_keys=True, separators=(",", ":"), ensure_ascii=True) for c in commits_lines) + "\n",
        encoding="utf-8",
    )

    head_doc = json.loads(head_path.read_text(encoding="utf-8"))
    head_doc["frontend_publication_hash"] = new_pub_hash
    head_doc["publication_receipt_hash"] = new_rcpt_hash
    head_doc["commit_hash"] = new_commit_hash
    head_path.write_text(json.dumps(head_doc, sort_keys=True), encoding="utf-8")

    plot_snapshot_store.clear_canonical_snapshot_cache()
    loaded = plot_snapshot_store.load_latest_plot_snapshot(ns, geometry_hash=geom_hash, force_verify=True)
    assert loaded is not None
    assert loaded["validation"]["nodeValid"] is True
    assert loaded["validation"]["publicationValid"] is True
    assert loaded["validation"]["receiptValid"] is True
    assert loaded["validation"]["authorityAgreementValid"] is False
    assert loaded["validation"]["bindingValid"] is False
    assert loaded["validation"]["contractValid"] is False
    assert loaded["contract_validation"]["derived_publication_status"] == "INVALID_AUTHORITY_CONTAINMENT"
    assert loaded["scientific_authority_certified"] is False
    assert loaded["scientific_publication_authorized"] is False

    admission_loaded = plot_snapshot_store.evaluate_snapshot_admission(loaded, ns)
    assert admission_loaded["is_valid"] is False
    assert admission_loaded["status"] == "quarantined"
    assert admission_loaded["quarantined"] is True
    assert "authorityAgreementValid" in admission_loaded["invalid_integrity_flags"]

    # Even with forged validation flags on a synthetic snapshot dict, evaluate_snapshot_admission fails closed
    forged_snapshot = {
        "contract_version": plot_snapshot_store.PLOT_SNAPSHOT_CONTRACT_VERSION,
        "snapshot_kind": "asmae",
        "publication_authority": "CERTIFIED_NUMERICAL",
        "claims_numerical_authority": False,
        "validation": {
            "nodeValid": True,
            "publicationValid": True,
            "receiptValid": True,
            "inventoryValid": True,
            "bindingValid": True,
            "lineageValid": True,
            "temporalBindingValid": True,
            "numericalBindingValid": True,
            "nodeAgreementValid": True,
            "authorityAgreementValid": True,
            "schemaValid": True,
            "contractValid": True,
            "publicationStatusValid": True,
        },
        "frontend_payload": {
            "publication_authority": "CERTIFIED_NUMERICAL",
            "claims_numerical_authority": False,
            "asmae_posterior_numerical_record": num_rec,
            "asmae_proof": {"numerical_vector_hash": vec_hash},
            "scientific_evidence_lineage": {"asmae_posterior_vector_hash": vec_hash},
        },
        "scientific_result": {
            "publication_authority": "CERTIFIED_NUMERICAL",
            "claims_numerical_authority": False,
            "asmae_posterior_numerical_record": num_rec,
            "asmae_numerical_digest": vec_hash,
        },
    }
    admission_forged = plot_snapshot_store.evaluate_snapshot_admission(forged_snapshot, ns)
    assert admission_forged["is_valid"] is False
    assert admission_forged["status"] == "quarantined"
    assert admission_forged["quarantined"] is True
    assert "authorityAgreementValid" in admission_forged["invalid_integrity_flags"]


def test_v45_edge2_fencing_watermark_enforces_sha256_prefix_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """fencing_watermark enforces sha256:<h> vs <h> equivalence in both CanonicalWorldlineService and plot_snapshot_store."""
    from services.agribrain.common.plot_namespace import PlotNamespace
    from services.agribrain.layer05_asmae import snapshot_store
    from services.agribrain.layer10_sire.surface_contract import (
        RENDER_AUTHORIZATION_VERSION,
        SURFACES_SCHEMA_VERSION,
    )
    from services.agribrain.world_model.canonical_worldline import (
        CanonicalWorldlineService,
        WorldlineEventProposal,
    )

    bare_h1 = "b2" * 32
    pref_h1 = f"sha256:{bare_h1}"
    bare_h2 = "c3" * 32
    pref_h2 = f"sha256:{bare_h2}"

    # 1. CanonicalWorldlineService fencing_watermark.json
    wl = CanonicalWorldlineService(root=tmp_path / "wl_edge2", require_durable_anchor=False)
    wl.advance_fencing_watermark(
        plot_id="plot_wl_edge2",
        tenant_id="tenant_edge2",
        farm_id="farm_edge2",
        namespace="default",
        geometry_hash=pref_h1,
        fencing_generation=5,
        require_complete_scope=True,
    )
    proposal_h1_bare = WorldlineEventProposal(
        event_type="OBSERVATION_QUALIFIED",
        geometry_hash=bare_h1,
        evidence_set_hash="sha256:" + ("d" * 64),
        model_version="asmae_archive_observation_v1",
        calibration_version="unassimilated_observation_v1",
        authority_contract_version="auth_copernicus_v1",
        authority_ref="stac_sentinel2",
        observation_or_valid_time="2026-07-10T10:30:00Z",
        payload={
            "scene_id": "S2_EDGE2_H1",
            "source": "sentinel2",
            "acquisition_time": "2026-07-10T10:30:00Z",
            "committed_at": "2026-07-10T12:00:00Z",
            "metrics": {"ndvi_mean": 0.55},
        },
    )
    with pytest.raises(LeaseLostError, match="stale_fencing_generation_blocked_at_worldline_write_boundary"):
        wl.commit_proposal(
            plot_id="plot_wl_edge2",
            proposal=proposal_h1_bare,
            tenant_id="tenant_edge2",
            farm_id="farm_edge2",
            geometry_hash=bare_h1,
            effective_at="2026-07-10T10:30:00Z",
            fencing_generation=4,
            require_complete_scope=True,
        )

    # Reverse direction: bare <h> advances watermark, sha256:<h> stale write blocked
    wl.advance_fencing_watermark(
        plot_id="plot_wl_edge2",
        tenant_id="tenant_edge2",
        farm_id="farm_edge2",
        namespace="default",
        geometry_hash=bare_h2,
        fencing_generation=6,
        require_complete_scope=True,
    )
    proposal_h2_pref = WorldlineEventProposal(
        event_type="OBSERVATION_QUALIFIED",
        geometry_hash=pref_h2,
        evidence_set_hash="sha256:" + ("e" * 64),
        model_version="asmae_archive_observation_v1",
        calibration_version="unassimilated_observation_v1",
        authority_contract_version="auth_copernicus_v1",
        authority_ref="stac_sentinel2",
        observation_or_valid_time="2026-07-11T10:30:00Z",
        payload={
            "scene_id": "S2_EDGE2_H2",
            "source": "sentinel2",
            "acquisition_time": "2026-07-11T10:30:00Z",
            "committed_at": "2026-07-11T12:00:00Z",
            "metrics": {"ndvi_mean": 0.57},
        },
    )
    with pytest.raises(LeaseLostError, match="stale_fencing_generation_blocked_at_worldline_write_boundary"):
        wl.commit_proposal(
            plot_id="plot_wl_edge2",
            proposal=proposal_h2_pref,
            tenant_id="tenant_edge2",
            farm_id="farm_edge2",
            geometry_hash=pref_h2,
            effective_at="2026-07-11T10:30:00Z",
            fencing_generation=5,
            require_complete_scope=True,
        )

    # 2. plot_snapshot_store fencing_watermark.json
    monkeypatch.setattr(plot_snapshot_store, "PLOT_SNAPSHOT_ROOT", tmp_path / "plot_snapshots_edge2")
    monkeypatch.setattr(snapshot_store, "SNAPSHOT_DIR", tmp_path / "asmae_snapshots_edge2")
    monkeypatch.setattr(snapshot_store, "SNAPSHOT_NODE_DIR", tmp_path / "asmae_snapshots_edge2" / "nodes")
    plot_snapshot_store.clear_canonical_snapshot_cache()

    ns = PlotNamespace(tenant_id="tenant_edge2", farm_id="farm_edge2", plot_id="plot_snap_edge2")

    def _publish_diag(geom: str, job_id: str, gen: int) -> None:
        sci = {
            "plot_id": ns.plot_id,
            "content_hash": f"ch-{job_id}",
            "crop_posterior_lineage": "crop-lineage-e2",
            "crop_worldline_event_id": "crop-event-e2",
            "phenology_worldline_event_id": "phenology-event-e2",
            "crop_influence_manifest_hash": "manifest-hash-e2",
            "crop_evidence_ledger_hash": "ledger-hash-e2",
            "plot_state_artifact": {"as_of": "2026-08-21T00:00:00+00:00"},
            "claims_numerical_authority": False,
            "publication_authority": "DIAGNOSTIC_ONLY",
            "raster_maps": {},
        }
        ref = snapshot_store.publish_latest_snapshot(sci, context_hash=f"ctx-{job_id}", geometry_hash=geom)
        sci["snapshot_ref"] = ref
        sid = sci["snapshot_id"]
        fe = {
            "version": SURFACES_SCHEMA_VERSION,
            "surface_schema_version": SURFACES_SCHEMA_VERSION,
            "intelligence_snapshot_id": sid,
            "plot_id": ns.plot_id,
            "publication_id": f"pub-{sid}",
            "publication_run_id": f"run-{sid}",
            "run_id": f"run-{sid}",
            "pipeline_state": "terminal_layer10_published",
            "publication_status": "VALID_NORMAL",
            "render_authorization_version": RENDER_AUTHORIZATION_VERSION,
            "render_authorizations": {"canopy": {"authorized": True}},
            "claims_numerical_authority": False,
            "publication_authority": "DIAGNOSTIC_ONLY",
            "asmae_proof": {"proof_id": f"proof-{sid}", "status": "valid"},
            "scientific_evidence_lineage": {
                "crop_posterior_lineage": "crop-lineage-e2",
                "crop_worldline_event_id": "crop-event-e2",
                "phenology_worldline_event_id": "phenology-event-e2",
            },
            "mode_display_state": {"canopy": {"canRenderPixels": True}},
            "source_policy_display_state": {"requested_policy": "satellite"},
            "core_asmae_evidence_state": {"state": "nominal", "content_hash": "dummy_content_hash"},
            "publication_surface_state": {"state": "provider_surface"},
            "surfaces": [{
                "surface_id": "surface-canopy-ndvi",
                "surface_type": "canopy_vigor",
                "values": [[0.52]],
                "resolution_m": 10.0,
                "content_hash": "dummy_hash_e2",
            }],
        }
        plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom,
            snapshot_id=sid,
            asmae_result=sci,
            frontend_payload=fe,
            job_id=job_id,
            manifest_hash=f"mh-{job_id}",
            publication_authority="DIAGNOSTIC_ONLY",
            fencing_generation=gen,
        )

    _publish_diag(pref_h1, "job-e2-1", 5)
    with pytest.raises(LeaseLostError, match="stale_fencing_generation_blocked_at_plot_snapshot_write_boundary"):
        _publish_diag(bare_h1, "job-e2-2", 4)

    _publish_diag(bare_h2, "job-e2-3", 6)
    with pytest.raises(LeaseLostError, match="stale_fencing_generation_blocked_at_plot_snapshot_write_boundary"):
        _publish_diag(pref_h2, "job-e2-4", 5)


def test_v45_edge3_revalidate_stored_observations_sha256_prefix_roundtrip_and_mismatch(tmp_path: Path):
    """revalidate_stored_observations accepts sha256:<hex> roundtrip in metadata.json while rejecting real mismatch."""
    from services.agribrain.layer05_asmae.history.physical_observation_store import (
        revalidate_stored_observations,
    )

    pid = "S2A_EDGE3_SHA256_ROUNDTRIP"
    ext_params: Dict[str, Any] = {
        "acquisition_datetime": "2025-07-10T10:30:00Z",
        "crs": "EPSG:4326",
        "affine_transform": [2.655, 0.0001, 0.0, 36.512, 0.0, -0.0001],
        "width": 8,
        "height": 8,
        "bbox": [2.655, 36.507, 2.660, 36.512],
        "pixel_resolution_m": 10.0,
    }
    bands = _make_s2_bands(0.08, 0.44)

    probe_store = ContentAddressedObservationStore(
        tmp_path / "obs_probe",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
        read_only_blobs=False,
    )
    true_sha = probe_store.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=bands,
        metadata={"scene_id": pid},
        **ext_params,
    )["content_sha256"]

    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_edge3",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
        read_only_blobs=False,
    )
    put_res = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=bands,
        metadata={"scene_id": pid, "content_hash": f"sha256:{true_sha}"},
        **ext_params,
    )
    meta_path = Path(put_res["blob_dir"]) / "metadata.json"
    checksums_path = Path(put_res["blob_dir"]) / "checksums.json"
    assert json.loads(meta_path.read_text(encoding="utf-8"))["content_hash"] == f"sha256:{true_sha}"

    ok_report = revalidate_stored_observations(obs_store, raise_on_error=True)
    assert ok_report["all_valid"] is True
    assert ok_report["valid_count"] == 1
    assert ok_report["invalid_count"] == 0

    # Real mismatch: update metadata.json content_hash to wrong sha256:<hex> AND update checksums.json
    # so the metadata_content_hash_mismatch check itself is exercised directly.
    bad_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    bad_meta["content_hash"] = f"sha256:{'0' * 64}"
    bad_meta_bytes = json.dumps(bad_meta, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    meta_path.write_bytes(bad_meta_bytes)
    checksums = json.loads(checksums_path.read_text(encoding="utf-8"))
    checksums["metadata.json"] = hashlib.sha256(bad_meta_bytes).hexdigest()
    checksums_path.write_bytes(
        json.dumps(checksums, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    )

    bad_report = revalidate_stored_observations(obs_store, raise_on_error=False)
    assert bad_report["all_valid"] is False
    assert bad_report["invalid_count"] == 1
    assert "metadata_content_hash_mismatch" in bad_report["errors"][0]["error"]
    with pytest.raises(ContentIntegrityError, match="stored_observation_revalidation_failed"):
        revalidate_stored_observations(obs_store, raise_on_error=True)


@pytest.mark.parametrize(
    "bad_res",
    [float("nan"), float("inf"), float("-inf"), [10.0, float("nan")], np.float32("nan"), "nan", "inf"],
)
def test_v45_edge4_normalize_resolution_m_non_finite_raises_content_integrity_error(bad_res: Any):
    """_normalize_resolution_m(float('nan')) and non-finite resolutions raise ContentIntegrityError."""
    from services.agribrain.layer05_asmae.history.physical_observation_store import (
        _normalize_resolution_m,
    )

    with pytest.raises(ContentIntegrityError, match="non_finite_extraction_parameter"):
        _normalize_resolution_m(bad_res)

    with pytest.raises(ContentIntegrityError, match="non_finite_extraction_parameter"):
        compute_extraction_id(
            sensor="S2",
            provider_product_id="S2A_EDGE4_RES",
            acquisition_datetime="2025-07-10T10:30:00Z",
            crs="EPSG:4326",
            affine_transform=[2.655, 0.0001, 0.0, 36.512, 0.0, -0.0001],
            width=8,
            height=8,
            bbox=[2.655, 36.507, 2.660, 36.512],
            pixel_resolution_m=bad_res,
            bands=["B04", "B08"],
        )


def test_v45_ir01_lease_renewal_heartbeat_and_no_pre_cas_projection_on_stale_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """V45-IR-01: Sequential batch downloads renew leases pre-download and during long calls;
    if lease is lost before mark_downloaded CAS, zero plot_projections are created (only harmless orphan blob)."""
    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_ir01",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
    )
    queue = PersistentAcquisitionQueue(tmp_path / "queue_ir01.sqlite3")
    scene_store = _DummySceneStore(tmp_path / "scenes_ir01")

    pid = "S2A_MSIL2A_20250615T103021_N0509_R108_T31SDA"
    acq_iso = "2025-06-15T10:30:21Z"
    fresh_ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    manifest_path = tmp_path / "ir01_manifest.json"
    save_catalogue_manifest(
        manifest_path,
        _build_scoped_frozen_manifest(
            plot_id="afroun_ir01",
            tenant_id="t1",
            farm_id="f1",
            geometry_hash="gh_ir01",
            polygon_geojson=_old_polygon(),
            verified_covered_windows=[{"start_date": "2025-06-01", "end_date": "2025-06-30"}],
            discovered_at=fresh_ts,
            items=[
                {
                    "scene_id": pid,
                    "provider_product_id": pid,
                    "sensor": "sentinel2",
                    "acquisition_datetime": acq_iso,
                    "cloud_cover": 8.0,
                    "collection": "sentinel-2-l2a",
                }
            ],
            start_date="2025-06-01",
            end_date="2025-06-30",
        ),
    )

    tar_bytes = _build_mock_cdse_tar_bytes(sensor="S2", provider_product_id=pid)

    def _mock_post(url: str, *, json: Dict[str, Any], headers: Dict[str, Any], timeout: float):
        time.sleep(0.08)
        return _MockHTTPResponse(200, tar_bytes)

    downloader = CDSEProcessBandDownloader(
        obs_store,
        token_fn=lambda: "tok-ir01",
        http_post_fn=_mock_post,
    )

    renew_calls: List[str] = []
    orig_renew = queue.renew_job_lease

    def _tracked_renew(job_id: str, owner_token: str, fencing_generation: int, lease_ttl_seconds: float = 300.0):
        renew_calls.append(str(job_id))
        return orig_renew(job_id, owner_token, fencing_generation, lease_ttl_seconds=lease_ttl_seconds)

    monkeypatch.setattr(queue, "renew_job_lease", _tracked_renew)

    adapter1 = SatelliteCatalogueAcquisitionAdapter(
        catalogue_client=CopernicusCDSECatalogueClient(
            http_post_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("manifest used"))
        ),
        default_polygon_geojson=_old_polygon(),
        query_external_catalog=True,
        download_fn=downloader.download_item,
        default_refresh_weather=False,
        manifest_path=manifest_path,
        acquisition_queue=queue,
        observation_store=obs_store,
        tenant_id="t1",
        farm_id="f1",
        max_downloads_per_cycle=1,
    )
    res_ok = adapter1.reconcile_and_discover(
        plot_id="afroun_ir01",
        polygon_geojson=_old_polygon(),
        scene_store=scene_store,
        worldline_events=[],
        geometry_hash="gh_ir01",
        tenant_id="t1",
        farm_id="f1",
        start_date="2025-06-01",
        end_date="2025-06-30",
        query_external_catalog=True,
    )
    assert len(renew_calls) >= 1
    assert res_ok["downloaded_scene_ids"] == [pid]
    with obs_store._connect() as conn:
        proj_ok = conn.execute(
            "SELECT * FROM plot_projections WHERE plot_id = ?;",
            ("afroun_ir01",),
        ).fetchall()
    assert len(proj_ok) == 1

    # 2. Stale-worker lease loss mid-download: download runs slow while competing worker bumps generation
    pid2 = "S2A_MSIL2A_20250620T103021_N0509_R108_T31SDA"
    tar_bytes2 = _build_mock_cdse_tar_bytes(sensor="S2", provider_product_id=pid2)
    manifest_path2 = tmp_path / "ir01_manifest2.json"
    save_catalogue_manifest(
        manifest_path2,
        _build_scoped_frozen_manifest(
            plot_id="afroun_ir01_stale",
            tenant_id="t1",
            farm_id="f1",
            geometry_hash="gh_ir01_stale",
            polygon_geojson=_old_polygon(),
            verified_covered_windows=[{"start_date": "2025-06-01", "end_date": "2025-06-30"}],
            discovered_at=fresh_ts,
            items=[
                {
                    "scene_id": pid2,
                    "provider_product_id": pid2,
                    "sensor": "sentinel2",
                    "acquisition_datetime": "2025-06-20T10:30:21Z",
                    "cloud_cover": 5.0,
                    "collection": "sentinel-2-l2a",
                }
            ],
            start_date="2025-06-01",
            end_date="2025-06-30",
        ),
    )

    def _slow_post_stolen(url: str, *, json: Dict[str, Any], headers: Dict[str, Any], timeout: float):
        with sqlite3.connect(str(queue.db_path)) as conn:
            conn.execute(
                "UPDATE acquisition_jobs SET owner_token = 'thief_worker', fencing_generation = fencing_generation + 5 WHERE provider_product_id = ?;",
                (pid2,),
            )
            conn.commit()
        return _MockHTTPResponse(200, tar_bytes2)

    downloader2 = CDSEProcessBandDownloader(
        obs_store,
        token_fn=lambda: "tok-ir01",
        http_post_fn=_slow_post_stolen,
    )
    adapter2 = SatelliteCatalogueAcquisitionAdapter(
        catalogue_client=CopernicusCDSECatalogueClient(
            http_post_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("manifest used"))
        ),
        default_polygon_geojson=_old_polygon(),
        query_external_catalog=True,
        download_fn=downloader2.download_item,
        default_refresh_weather=False,
        manifest_path=manifest_path2,
        acquisition_queue=queue,
        observation_store=obs_store,
        tenant_id="t1",
        farm_id="f1",
        max_downloads_per_cycle=1,
    )
    with pytest.raises(LeaseLostError):
        adapter2.reconcile_and_discover(
            plot_id="afroun_ir01_stale",
            polygon_geojson=_old_polygon(),
            scene_store=_DummySceneStore(tmp_path / "scenes_ir01_stale"),
            worldline_events=[],
            geometry_hash="gh_ir01_stale",
            tenant_id="t1",
            farm_id="f1",
            start_date="2025-06-01",
            end_date="2025-06-30",
            query_external_catalog=True,
        )
    # Zero unauthorized plot projections created for stale worker!
    with obs_store._connect() as conn:
        proj_stale = conn.execute(
            "SELECT * FROM plot_projections WHERE plot_id = ?;",
            ("afroun_ir01_stale",),
        ).fetchall()
    assert proj_stale == []


def test_v45d_catalogue_cloud_prioritization_vs_parcel_qa(tmp_path: Path):
    """Default max_s2_cloud_cover=95.0 distinguishes tile cloud from parcel QA and prioritizes clearer scenes."""
    queue = PersistentAcquisitionQueue(tmp_path / "cloud_prio.sqlite3")
    manifest = {
        "manifest_sha256": "cp01",
        "items": [
            {
                "scene_id": "S2_CLOUDY_60",
                "provider_product_id": "S2_CLOUDY_60.SAFE",
                "sensor": "sentinel2",
                "acquisition_datetime": "2025-05-01T10:30:00Z",
                "cloud_cover": 60.0,
            },
            {
                "scene_id": "S2_CLEAR_5",
                "provider_product_id": "S2_CLEAR_5.SAFE",
                "sensor": "sentinel2",
                "acquisition_datetime": "2025-05-01T10:30:00Z",
                "cloud_cover": 5.0,
            },
            {
                "scene_id": "S2_OVERCAST_98",
                "provider_product_id": "S2_OVERCAST_98.SAFE",
                "sensor": "sentinel2",
                "acquisition_datetime": "2025-05-06T10:30:00Z",
                "cloud_cover": 98.0,
            },
        ],
    }
    res = queue.enqueue_from_manifest("afroun", "gh_afroun", manifest)
    assert res["enqueued_count"] == 2
    assert res["rejected_quality_count"] == 1

    claimed = queue.claim_next_batch("afroun", limit=2)
    assert [c["scene_id"] for c in claimed] == ["S2_CLEAR_5", "S2_CLOUDY_60"]



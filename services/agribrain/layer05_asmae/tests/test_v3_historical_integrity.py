"""ASMAE V3 Lane A integrity tests: bitemporal observation versions, domain chronology/cache scoping, and API gates."""

from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from services.agribrain.app import main as main_mod
from services.agribrain.app.internal_service_auth import compute_request_signature
from services.agribrain.geometry_contract import compute_geometry_hash
from services.agribrain.layer05_asmae.history.domain_chronology import (
    build_domain_chronology,
    filter_domain_chronology_as_of,
    validate_domain_cache_scope,
)
from services.agribrain.layer05_asmae.history.historical_crop_fusion import (
    _extract_version_entries,
    _materialize_obs_for_version,
    _select_eligible_product_version_as_of,
    crop_context_as_of,
)
from services.agribrain.layer05_asmae.history.historical_state_intelligence import (
    HistoricalStateIntelligenceService,
)
from services.agribrain.layer05_asmae.history.world_model_contracts import (
    canonical_domain_cache_path,
)
from services.agribrain.world_model.canonical_worldline import (
    CanonicalWorldlineService,
    WorldlineEventProposal,
)


def _signed_headers(
    plot_id: str,
    tenant_id: str,
    farm_id: str,
    query_pairs: List[tuple[str, str]] | None = None,
) -> Dict[str, str]:
    ts = str(int(time.time()))
    nonce = uuid.uuid4().hex
    path = f"/v2/plots/{plot_id}/historical-intelligence"
    sig = compute_request_signature(
        "GET", path, query_pairs or [], tenant_id, farm_id, plot_id, b"", ts, nonce, "v1"
    )
    return {
        "X-AgriBrain-Signature": sig,
        "X-AgriBrain-Timestamp": ts,
        "X-AgriBrain-Nonce": nonce,
        "X-AgriBrain-Key-Version": "v1",
        "X-Tenant-Id": tenant_id,
        "X-Farm-Id": farm_id,
        "X-Plot-Id": plot_id,
    }


def _sample_polygon(delta: float = 0.0) -> Dict[str, Any]:
    return {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[
                [2.655 + delta, 36.507],
                [2.660 + delta, 36.507],
                [2.660 + delta, 36.511],
                [2.655 + delta, 36.511],
                [2.655 + delta, 36.507],
            ]],
        },
    }


def _make_weather(start_year: int, end_year: int) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    cur = datetime(start_year, 1, 1, tzinfo=timezone.utc).date()
    end = datetime(end_year, 12, 31, tzinfo=timezone.utc).date()
    while cur <= end:
        doy = cur.timetuple().tm_yday
        out[cur.isoformat()] = {
            "temp_max": 29.0 if 150 <= doy <= 240 else 19.0,
            "temp_min": 15.0 if 150 <= doy <= 240 else 9.0,
            "precipitation": 16.0 if doy in (70, 140, 290) else 0.0,
            "et0": 4.6 if 150 <= doy <= 240 else 2.1,
            "source_reality": "reanalysis_archive",
            "reanalysis_lag_days": 5,
            "available_at": (cur + timedelta(days=5)).isoformat() + "T00:00:00+00:00",
        }
        cur += timedelta(days=1)
    return out


def test_a1_exact_version_materialization_strips_v2_leakage_and_handles_metrics() -> None:
    """Older historical version v1 must NEVER inherit v2 stats/bands/quality/scalars from top-level obs."""
    obs = {
        "observation_id": "CROPOBS-S2-20180910",
        "scene_id": "S2B_MSIL2A_20180910T103021_N0500_R108_T31SDA_20231012T040000.SAFE",
        "plot_id": "p_ver_01",
        "sensor": "MSI",
        "source": "sentinel2",
        "sensing_timestamp": "2018-09-10T10:30:21+00:00",
        "date": "2018-09-10",
        # v2 top-level fields that MUST NOT leak under v1!
        "processing_baseline": "05.00",
        "processing_timestamp": "2023-10-12T04:00:00+00:00",
        "available_at": "2023-10-12T04:00:00+00:00",
        "content_hash": "sha256:v2_content_hash",
        "index_statistics": {"ndvi": {"mean": 0.84, "std": 0.03}},
        "band_statistics": {"B04": {"mean": 0.04}, "B08": {"mean": 0.45}},
        "spectral_summary": {"ndvi_mean": 0.84, "source_ver": "v2"},
        "ndvi": 0.84,
        "evi": 0.62,
        "ndmi": 0.31,
        "ndre": 0.44,
        "ndwi": -0.21,
        "bsi": -0.35,
        "savi": 0.71,
        "sar_vv": -10.1,
        "sar_vh": -16.2,
        "vv_db": -10.1,
        "vh_db": -16.2,
        "values": [0.84],
        "bands": {"B08": [0.45]},
        "uncertainty": {"ndvi": 0.015},
        "quality_score": 0.99,
        "cloud_score": 0.01,
        "valid_pixel_fraction": 0.99,
        "spatial_support": {"valid_pixels": 120},
        "version_history": [
            {
                "processing_baseline": "02.06",
                "available_at": "2018-09-10T15:00:00+00:00",
                "content_hash": "sha256:v1_content_hash",
                "spectral_summary": {"ndvi_mean": 0.48, "source_ver": "v1"},
            },
            {
                "processing_baseline": "05.00",
                "available_at": "2023-10-12T04:00:00+00:00",
                "content_hash": "sha256:v2_content_hash",
                "index_statistics": {"ndvi": {"mean": 0.84, "std": 0.03}},
                "band_statistics": {"B04": {"mean": 0.04}, "B08": {"mean": 0.45}},
                "ndvi": 0.84,
            },
        ],
    }

    elig_k1, ver_k1, reason_k1 = _select_eligible_product_version_as_of(
        obs,
        valid_time_T=datetime(2018, 10, 1, tzinfo=timezone.utc),
        knowledge_cutoff_K=datetime(2018, 12, 31, tzinfo=timezone.utc),
    )
    assert elig_k1 is True
    assert reason_k1 == "version_eligible_as_of_k"
    assert ver_k1 is not None and ver_k1.get("_is_explicit_version") is True

    mat_k1 = _materialize_obs_for_version(obs, ver_k1)
    assert mat_k1["observation_id"] == obs["observation_id"]
    assert mat_k1["scene_id"] == obs["scene_id"]
    assert mat_k1["plot_id"] == obs["plot_id"]
    assert mat_k1["processing_baseline"] == "02.06"
    assert mat_k1["content_hash"] == "sha256:v1_content_hash"
    assert mat_k1["spectral_summary"] == {"ndvi_mean": 0.48, "source_ver": "v1"}
    # Mutating materialized copy must not mutate source version entry
    mat_k1["spectral_summary"]["ndvi_mean"] = 0.0
    assert obs["version_history"][0]["spectral_summary"]["ndvi_mean"] == 0.48

    for leaked_key in (
        "band_statistics",
        "index_statistics",
        "ndvi",
        "evi",
        "ndmi",
        "ndre",
        "ndwi",
        "bsi",
        "savi",
        "sar_vv",
        "sar_vh",
        "vv_db",
        "vh_db",
        "values",
        "bands",
        "uncertainty",
        "quality_score",
        "cloud_score",
        "valid_pixel_fraction",
        "spatial_support",
        "processing_timestamp",
    ):
        assert leaked_key not in mat_k1, f"Leaked v2 field {leaked_key!r} into v1 materialization!"

    # When ver carries `metrics` instead of `index_statistics`, populate `index_statistics` from ver["metrics"] only
    obs_metrics = copy.deepcopy(obs)
    obs_metrics["version_history"][0] = {
        "processing_baseline": "02.06",
        "available_at": "2018-09-10T15:00:00+00:00",
        "content_hash": "sha256:v1_metrics",
        "metrics": {"ndvi_mean": 0.47, "ndmi_mean": 0.12},
    }
    _, ver_m, _ = _select_eligible_product_version_as_of(
        obs_metrics,
        valid_time_T=datetime(2018, 10, 1, tzinfo=timezone.utc),
        knowledge_cutoff_K=datetime(2018, 12, 31, tzinfo=timezone.utc),
    )
    mat_m = _materialize_obs_for_version(obs_metrics, ver_m)
    assert mat_m["index_statistics"] == {"ndvi_mean": 0.47, "ndmi_mean": 0.12}
    assert "band_statistics" not in mat_m
    assert "ndvi" not in mat_m

    # Verify crop_context_as_of memoization key separates v1 (K1) vs v2 (K2)
    _, chron = build_domain_chronology(plot_id="p_ver_01", plot_doc={"tenantId": "t1", "soilType": "LOAM"})
    fusion = {
        "plot_id": "p_ver_01",
        "tenant_id": "t1",
        "seasonal_timeline": [],
        "canonical_observations": [obs_metrics],
        "_causal_prefix_cache": {},
    }
    crop_context_as_of(
        fusion,
        valid_time_T=datetime(2018, 10, 1, tzinfo=timezone.utc),
        knowledge_cutoff_K=datetime(2018, 12, 31, tzinfo=timezone.utc),
        domain_chronology=chron,
    )
    crop_context_as_of(
        fusion,
        valid_time_T=datetime(2018, 10, 1, tzinfo=timezone.utc),
        knowledge_cutoff_K=datetime(2024, 1, 1, tzinfo=timezone.utc),
        domain_chronology=chron,
    )
    assert len(fusion["_causal_prefix_cache"]) == 2


def test_a1_malformed_version_availability_timestamp_never_fails_open() -> None:
    """Malformed availability timestamps inside version_history/product_versions/top-level fail closed."""
    obs_bad_single = {
        "observation_id": "obs_bad_1",
        "sensing_timestamp": "2020-05-01T10:30:00+00:00",
        "ndvi": 0.72,
        "version_history": [
            {
                "processing_baseline": "05.00",
                "available_at": "NOT_A_TIMESTAMP",
                "processing_timestamp": "2020-05-01T12:00:00+00:00",
                "ndvi": 0.72,
            }
        ],
    }
    assert _extract_version_entries(obs_bad_single) == []
    elig, ver, reason = _select_eligible_product_version_as_of(
        obs_bad_single,
        valid_time_T=datetime(2021, 1, 1, tzinfo=timezone.utc),
        knowledge_cutoff_K=datetime(2021, 1, 1, tzinfo=timezone.utc),
    )
    assert elig is False
    assert ver is None
    assert reason == "missing_version_availability_metadata"

    # Mixed valid v1 + malformed v2 in product_versions: ignore malformed v2 rather than failing open
    obs_mixed = {
        "observation_id": "obs_mixed",
        "sensing_timestamp": "2020-05-01T10:30:00+00:00",
        "product_versions": [
            {"processing_baseline": "02.09", "available_at": "2020-05-01T15:00:00+00:00", "ndvi": 0.55},
            {"processing_baseline": "05.00", "available_at": "2024-99-99", "ndvi": 0.99},
        ],
    }
    entries_mixed = _extract_version_entries(obs_mixed)
    assert len(entries_mixed) == 1
    assert entries_mixed[0]["processing_baseline"] == "02.09"

    # Malformed top-level available_at must NOT fall back to sensing_timestamp
    obs_bad_top = {
        "observation_id": "obs_bad_top",
        "sensing_timestamp": "2020-05-01T10:30:00+00:00",
        "available_at": "invalid-date",
    }
    assert _extract_version_entries(obs_bad_top) == []


def test_a2_filter_domain_chronology_as_of_bitemporal_isolation() -> None:
    """Post-K crop confirmation, future crop cycles, soil lab results, tasks & scouting stay excluded at (T, K1)."""
    _, chron = build_domain_chronology(
        plot_id="p_bi_dom",
        plot_doc={"_id": "p_bi_dom", "farmId": "f_bi", "soilType": "SANDY"},
        farm_doc={"_id": "f_bi", "userId": "t_bi"},
        crop_cycles=[
            {
                "_id": "cc_2022_decl",
                "cropCode": "tomato",
                "plantDate": "2022-03-01T00:00:00+00:00",
                "expectedHarvest": "2022-08-01T00:00:00+00:00",
                "createdAt": "2022-03-05T00:00:00+00:00",
            },
            {
                "_id": "cc_2025_future",
                "cropCode": "wheat",
                "declaredCropAuthority": "FARMER_CONFIRMED",
                "declaredCropAt": "2025-03-01T00:00:00+00:00",
                "plantDate": "2025-02-15T00:00:00+00:00",
                "createdAt": "2025-02-15T00:00:00+00:00",
            },
        ],
        confirmed_crop_labels=[
            {
                "_id": "ccl_2022_late_conf",
                "cropCode": "tomato",
                "authority": "AGRONOMIST_CONFIRMED",
                "plantingDate": "2022-03-01T00:00:00+00:00",
                "harvestDate": "2022-08-01T00:00:00+00:00",
                "confirmedAt": "2024-02-01T00:00:00+00:00",
                "createdAt": "2024-02-01T00:00:00+00:00",
                "labelSource": "agronomist",
                "synthetic": False,
            }
        ],
        soil_analyses=[
            {"_id": "sa_2022", "texture": "LOAM", "ph": 6.8, "date": "2022-02-01T00:00:00+00:00", "createdAt": "2022-02-05T00:00:00+00:00"},
            {"_id": "sa_2024", "texture": "CLAY", "ph": 7.7, "date": "2024-06-01T00:00:00+00:00", "createdAt": "2024-06-10T00:00:00+00:00"},
        ],
        crop_tasks=[
            {"_id": "tk_2022", "type": "IRRIGATION", "completed": True, "completedAt": "2022-04-01T00:00:00+00:00", "createdAt": "2022-04-02T00:00:00+00:00"},
            {"_id": "tk_2024", "type": "FERTILIZATION", "completed": True, "completedAt": "2024-07-01T00:00:00+00:00", "createdAt": "2024-07-02T00:00:00+00:00"},
        ],
        crop_observations=[
            {
                "_id": "co_2022_early",
                "type": "pest",
                "title": "Early Confirmed Observation",
                "confirmed": True,
                "confirmedBy": "agro_1",
                "observedAt": "2022-05-01T09:00:00+00:00",
                "confirmedAt": "2022-05-02T12:00:00+00:00",
                "createdAt": "2022-05-02T12:00:00+00:00",
            },
            {
                "_id": "co_2022_late_conf",
                "type": "disease",
                "title": "Late Confirmed Observation",
                "confirmed": True,
                "confirmedBy": "agro_1",
                "observedAt": "2022-05-10T09:00:00+00:00",
                "confirmedAt": "2024-03-01T12:00:00+00:00",
                "createdAt": "2024-03-01T12:00:00+00:00",
            },
        ],
    )

    t_2022 = datetime(2022, 6, 15, tzinfo=timezone.utc)
    k1_2022 = datetime(2022, 12, 31, tzinfo=timezone.utc)
    snap_k1 = filter_domain_chronology_as_of(chron, valid_time_T=t_2022, knowledge_cutoff_K=k1_2022)
    assert [r.record_id for r in snap_k1.crop_intervals] == ["cc_2022_decl"]
    assert [r.record_id for r in snap_k1.soil_revisions] == ["sa_2022"]
    assert [r.record_id for r in snap_k1.management_records] == ["tk_2022"]
    assert [r.record_id for r in snap_k1.scouting_records] == ["co_2022_early"]
    assert snap_k1.identity.crop_identity_verified is False
    assert snap_k1.identity.crop_declaration_authority == "REGISTRY_DECLARED"
    assert snap_k1.identity.soil_texture == "loam"

    k2_2024_may = datetime(2024, 5, 1, tzinfo=timezone.utc)
    snap_k2 = filter_domain_chronology_as_of(chron, valid_time_T=t_2022, knowledge_cutoff_K=k2_2024_may)
    assert {r.record_id for r in snap_k2.crop_intervals} == {"cc_2022_decl", "ccl_2022_late_conf"}
    assert [r.record_id for r in snap_k2.soil_revisions] == ["sa_2022"]
    assert {r.record_id for r in snap_k2.scouting_records} == {"co_2022_early", "co_2022_late_conf"}
    assert snap_k2.identity.crop_identity_verified is True
    assert snap_k2.identity.crop_declaration_authority == "AGRONOMIST_CONFIRMED"
    assert snap_k2.identity.resolved_crop_code == "tomato"
    assert snap_k2.identity.soil_texture == "loam"

    snap_k3 = filter_domain_chronology_as_of(
        chron,
        valid_time_T=datetime(2024, 7, 15, tzinfo=timezone.utc),
        knowledge_cutoff_K=datetime(2024, 8, 1, tzinfo=timezone.utc),
    )
    assert {r.record_id for r in snap_k3.soil_revisions} == {"sa_2022", "sa_2024"}
    assert snap_k3.identity.soil_texture == "clay"


def test_a3_validate_domain_cache_scope_rejects_all_mismatches() -> None:
    """Domain cache validation rejects wrong tenant, missing/wrong farmId, and mismatched geometry hash."""
    poly = _sample_polygon()
    gh = compute_geometry_hash(poly)
    valid_dom = {
        "scope_binding": {
            "tenant_id": "t_owner",
            "farm_id": "f_owner",
            "plot_id": "p_owner",
            "geometry_hash": gh,
        },
        "plot_doc": {
            "_id": "p_owner",
            "farmId": "f_owner",
            "geoJson": poly,
        },
        "farm_doc": {
            "_id": "f_owner",
            "userId": "t_owner",
        },
    }

    ok, reason = validate_domain_cache_scope(
        valid_dom,
        expected_tenant_id="t_owner",
        expected_farm_id="f_owner",
        expected_plot_id="p_owner",
        expected_geometry_hash=gh,
        geometry_hash_fn=compute_geometry_hash,
    )
    assert ok is True
    assert reason == "verified_domain_cache_scope"

    # 1. Wrong tenant (on farm_doc.userId) without scope_binding
    bad_tenant = copy.deepcopy(valid_dom)
    bad_tenant.pop("scope_binding")
    bad_tenant["farm_doc"]["userId"] = "t_other"
    ok_t, reason_t = validate_domain_cache_scope(
        bad_tenant,
        expected_tenant_id="t_owner",
        expected_farm_id="f_owner",
        expected_plot_id="p_owner",
        expected_geometry_hash=gh,
    )
    assert ok_t is False and "user_id" in reason_t

    # 2. Missing plot_doc.farmId
    missing_farm = copy.deepcopy(valid_dom)
    missing_farm.pop("scope_binding")
    missing_farm["plot_doc"].pop("farmId")
    ok_mf, reason_mf = validate_domain_cache_scope(
        missing_farm,
        expected_tenant_id="t_owner",
        expected_farm_id="f_owner",
        expected_plot_id="p_owner",
        expected_geometry_hash=gh,
    )
    assert ok_mf is False and "farm_id" in reason_mf

    # 3. Wrong plot_doc.farmId
    wrong_farm = copy.deepcopy(valid_dom)
    wrong_farm.pop("scope_binding")
    wrong_farm["plot_doc"]["farmId"] = "f_other"
    ok_wf, reason_wf = validate_domain_cache_scope(
        wrong_farm,
        expected_tenant_id="t_owner",
        expected_farm_id="f_owner",
        expected_plot_id="p_owner",
        expected_geometry_hash=gh,
    )
    assert ok_wf is False and "farm_id" in reason_wf

    # 4. Wrong geometry hash
    wrong_geom = copy.deepcopy(valid_dom)
    wrong_geom["scope_binding"]["geometry_hash"] = gh
    wrong_geom["plot_doc"]["geoJson"] = _sample_polygon(delta=0.25)
    ok_wg, reason_wg = validate_domain_cache_scope(
        wrong_geom,
        expected_tenant_id="t_owner",
        expected_farm_id="f_owner",
        expected_plot_id="p_owner",
        expected_geometry_hash=gh,
    )
    assert ok_wg is False and "geometry_hash" in reason_wg


def test_a06_a08_fastapi_historical_intelligence_report_domain_scoping_and_dynamic_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """API enforces A06 report ownership, canonical/validated domain cache scoping, and dynamic A08 gates."""
    artifacts_dir = tmp_path / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGRIBRAIN_ARTIFACTS_DIR", str(artifacts_dir))
    monkeypatch.delenv("AGRIBRAIN_ALLOW_LEGACY_UNSCOPED_REPORTS", raising=False)
    main_mod._HIST_INTEL_RESPONSE_CACHE.clear()

    from services.agribrain.layer0.asmae_scene_products import scene_product_store as sps_mod
    from services.agribrain.layer0.archive.raster_store import RasterStore

    class _IsolatedSceneProductStore:
        def __init__(self, pid: str, run_id: str | None = None, provider_product_id: str | None = None):
            self.plot_id = pid
            self.run_id = run_id
            self.provider_product_id = provider_product_id
            self.base_dir = str(artifacts_dir / "real_scenes" / pid)
            Path(self.base_dir).mkdir(parents=True, exist_ok=True)
            self.raster_store = RasterStore()

    monkeypatch.setattr(sps_mod, "SceneProductStore", _IsolatedSceneProductStore)

    client = TestClient(main_mod.app)
    poly = _sample_polygon()
    gh = compute_geometry_hash(poly)

    # 1. Scoped report missing `farm_id` MUST fail closed (404 when no fallback geometry)
    rpt_missing_farm = (
        artifacts_dir
        / "archive_pilot_reports"
        / "t_a06"
        / "f_a06"
        / "p_missing_farm"
        / "historical_state_intelligence_summary.json"
    )
    rpt_missing_farm.parent.mkdir(parents=True, exist_ok=True)
    rpt_missing_farm.write_text(
        json.dumps({"plot_id": "p_missing_farm", "tenant_id": "t_a06", "geometry_hash": gh, "polygon_geojson": poly}),
        encoding="utf-8",
    )
    r_mf = client.get(
        "/v2/plots/p_missing_farm/historical-intelligence",
        headers=_signed_headers("p_missing_farm", "t_a06", "f_a06"),
    )
    assert r_mf.status_code == 404

    # 2. Legacy unscoped report requires BOTH env flag AND legacy_migration_authorized=True
    rpt_legacy = artifacts_dir / "archive_pilot_reports" / "p_legacy" / "historical_state_intelligence_summary.json"
    rpt_legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy_payload = {
        "plot_id": "p_legacy",
        "tenant_id": "t_a06",
        "geometry_hash": gh,
        "polygon_geojson": poly,
    }
    rpt_legacy.write_text(json.dumps(legacy_payload), encoding="utf-8")

    r_leg_denied = client.get(
        "/v2/plots/p_legacy/historical-intelligence",
        headers=_signed_headers("p_legacy", "t_a06", "f_a06"),
    )
    assert r_leg_denied.status_code == 404

    monkeypatch.setenv("AGRIBRAIN_ALLOW_LEGACY_UNSCOPED_REPORTS", "true")
    main_mod._HIST_INTEL_RESPONSE_CACHE.clear()
    r_leg_unauth = client.get(
        "/v2/plots/p_legacy/historical-intelligence",
        headers=_signed_headers("p_legacy", "t_a06", "f_a06"),
    )
    assert r_leg_unauth.status_code == 404

    legacy_payload["legacy_migration_authorized"] = True
    rpt_legacy.write_text(json.dumps(legacy_payload), encoding="utf-8")
    main_mod._HIST_INTEL_RESPONSE_CACHE.clear()
    r_leg_ok = client.get(
        "/v2/plots/p_legacy/historical-intelligence",
        headers=_signed_headers("p_legacy", "t_a06", "f_a06"),
    )
    assert r_leg_ok.status_code == 200
    monkeypatch.delenv("AGRIBRAIN_ALLOW_LEGACY_UNSCOPED_REPORTS", raising=False)

    # 3. Full bitemporal worldline + mismatched legacy domain cache vs scoped valid domain cache + dynamic gates
    plot_id = "p_scope_dyn"
    tenant_id = "t_scope"
    farm_id = "f_scope"
    weather = _make_weather(2022, 2025)
    wl = CanonicalWorldlineService(
        root=artifacts_dir / "historical_intelligence_worldlines",
        require_durable_anchor=False,
    )

    def _commit(sc_id: str, acq_iso: str, comm_iso: str, ndvi: float, ndmi: float, source: str = "sentinel2", metrics: Dict[str, float] | None = None) -> None:
        c_hash = hashlib.sha256(f"{plot_id}:{sc_id}:{acq_iso}".encode("utf-8")).hexdigest()
        oq_metrics = metrics if metrics is not None else {"ndvi_mean": ndvi, "ndmi_mean": ndmi}
        prop = WorldlineEventProposal(
            event_type="OBSERVATION_QUALIFIED",
            geometry_version=gh[:16],
            evidence_set_hash=c_hash,
            payload={
                "observation_qualified": {
                    "schema_version": "observation_qualified_v1",
                    "geometry_hash": gh,
                    "scene_id": sc_id,
                    "source": source,
                    "product_level": "L2A" if source == "sentinel2" else "GRD",
                    "acquisition_time": acq_iso,
                    "cloud_score": 0.04,
                    "quality_score": 0.96,
                    "valid_pixel_fraction": 0.97,
                    "source_content_hash": c_hash,
                    "metrics": oq_metrics,
                }
            },
            model_version="asmae_hist_obs_v1",
            calibration_version="uncalibrated",
            authority_contract_version="auth_v1",
            authority_ref="test:v3",
            state_schema_version="asmae_state_v1_13",
            observation_or_valid_time=acq_iso,
        )
        with patch("services.agribrain.world_model.canonical_worldline._now", return_value=comm_iso):
            wl.commit_proposal(plot_id=plot_id, proposal=prop, tenant_id=tenant_id, effective_at=acq_iso)

    _commit("S2_20220401", "2022-04-01T10:30:00+00:00", "2022-04-01T15:00:00+00:00", 0.35, 0.08)
    _commit("S1_20220530", "2022-05-30T18:00:00+00:00", "2022-05-30T21:00:00+00:00", 0.0, 0.0, source="sentinel1", metrics={"sar_vv_mean": 0.45, "sar_vh_mean": 0.22})
    _commit("S2_20220601", "2022-06-01T10:30:00+00:00", "2022-06-01T15:00:00+00:00", 0.61, 0.19)
    _commit("S2_20220715", "2022-07-15T10:30:00+00:00", "2022-07-15T15:00:00+00:00", 0.54, 0.14)
    _commit("S2_20250501", "2025-05-01T10:30:00+00:00", "2025-05-01T15:00:00+00:00", 0.72, 0.25)

    svc = HistoricalStateIntelligenceService(
        worldline=wl,
        bootstrap_root=artifacts_dir / "bs",
        checkpoint_root=artifacts_dir / "historical_intelligence_checkpoints",
        n_ensemble=8,
    )
    full_rep = svc.run_full_intelligence(
        plot_id=plot_id,
        geometry_hash=gh,
        tenant_id=tenant_id,
        daily_weather=weather,
        polygon_geojson=poly,
        skip_bootstrap=True,
        compare_ablation=False,
    )
    scoped_dir = artifacts_dir / "archive_pilot_reports" / tenant_id / farm_id / plot_id
    scoped_dir.mkdir(parents=True, exist_ok=True)
    summary_payload = {
        **full_rep,
        "plot_id": plot_id,
        "tenant_id": tenant_id,
        "farm_id": farm_id,
        "geometry_hash": gh,
        "polygon_geojson": poly,
        "crop_fusion": {
            "contract_version": "asmae_historical_crop_fusion_v2",
            "seasonal_timeline": [
                {
                    "season_id": "s_2025",
                    "start_time": "2025-03-01T00:00:00+00:00",
                    "end_time": "2025-06-01T00:00:00+00:00",
                    "evidence_end_time": "2025-06-01T00:00:00+00:00",
                    "knowledge_cutoff_K": "2025-06-02T00:00:00+00:00",
                    "max_product_available_at": "2025-06-02T00:00:00+00:00",
                    "top_group": "vegetable",
                }
            ],
            "latest_crop_posterior": {"top_group": "vegetable"},
        },
    }
    (scoped_dir / "historical_state_intelligence_summary.json").write_text(
        json.dumps(summary_payload, default=str), encoding="utf-8"
    )
    (scoped_dir / "historical_weather_cache.json").write_text(
        json.dumps({"daily_weather": weather}), encoding="utf-8"
    )

    # Plant a mismatched-geometry legacy domain cache at multiplot_meta/{plot_id}_domain.json
    legacy_dom_path = artifacts_dir / "multiplot_meta" / f"{plot_id}_domain.json"
    legacy_dom_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_dom_path.write_text(
        json.dumps({
            "plot_doc": {"_id": plot_id, "farmId": farm_id, "soilType": "CLAY", "geoJson": _sample_polygon(delta=0.4)},
            "farm_doc": {"_id": farm_id, "userId": tenant_id},
        }),
        encoding="utf-8",
    )

    q_params = [("as_of", "2022-08-01"), ("knowledge_cutoff", "2022-08-15")]
    main_mod._HIST_INTEL_RESPONSE_CACHE.clear()
    r_bad_dom = client.get(
        f"/v2/plots/{plot_id}/historical-intelligence?as_of=2022-08-01&knowledge_cutoff=2022-08-15",
        headers=_signed_headers(plot_id, tenant_id, farm_id, query_pairs=q_params),
    )
    assert r_bad_dom.status_code == 200
    d_bad = r_bad_dom.json()
    gates_bad = d_bad["causal_integrity_gates"]
    assert gates_bad["domain_cache_scope_verified"] is False
    assert gates_bad["domain_and_geometry_scoped"] is False
    # Validation withheld because domain cache was rejected -> field validation gates MUST be False, NOT static True!
    assert gates_bad["p1_1_time_matched_spatial"] is False
    assert gates_bad["p1_2_affirmative_probe_calibration"] is False
    assert gates_bad["p1_3_authenticated_scouting_only"] is False
    assert gates_bad["calibrated_probe_evidence_present"] is False
    assert gates_bad["confirmed_scouting_present"] is False
    assert gates_bad["p1_4_weather_publication_lag_enforced"] is True
    assert gates_bad["weather_lag_zero_leakage"] is True
    assert d_bad["crop_identity_timeline"] == []

    # Now write a canonical scoped domain cache with 2022 evidence + post-K 2025 clay/tomato records
    scoped_dom_path = canonical_domain_cache_path(
        artifacts_dir, tenant_id=tenant_id, farm_id=farm_id, plot_id=plot_id, geometry_hash=gh
    )
    scoped_dom_path.parent.mkdir(parents=True, exist_ok=True)
    scoped_dom_path.write_text(
        json.dumps({
            "scope_binding": {"tenant_id": tenant_id, "farm_id": farm_id, "plot_id": plot_id, "geometry_hash": gh},
            "plot_doc": {"_id": plot_id, "farmId": farm_id, "soilType": "SANDY", "geoJson": poly},
            "farm_doc": {"_id": farm_id, "userId": tenant_id},
            "soil_analyses": [
                {"_id": "sa_22", "texture": "LOAM", "ph": 6.9, "date": "2022-03-01T00:00:00+00:00", "createdAt": "2022-03-02T00:00:00+00:00"},
                {"_id": "sa_25", "texture": "CLAY", "ph": 7.9, "date": "2025-02-01T00:00:00+00:00", "createdAt": "2025-02-02T00:00:00+00:00"},
            ],
            "confirmed_crop_labels": [
                {
                    "_id": "ccl_25",
                    "cropCode": "tomato",
                    "authority": "FARMER_CONFIRMED",
                    "plantingDate": "2022-03-15T00:00:00+00:00",
                    "harvestDate": "2022-08-20T00:00:00+00:00",
                    "confirmedAt": "2025-01-10T00:00:00+00:00",
                    "createdAt": "2025-01-10T00:00:00+00:00",
                    "synthetic": False,
                    "labelSource": "farmer_confirmed",
                }
            ],
            "sensor_readings": [
                {
                    "timestamp": "2022-06-02T12:00:00+00:00",
                    "createdAt": "2022-06-02T12:05:00+00:00",
                    "soilMoisture": 25.0,
                    "vendor": "Sentek Drill & Drop",
                    "calibrationCertificateId": "CERT-2022-01",
                    "calibrationAuthority": "mitidja_lab",
                    "calibrationVerifiedAt": "2022-01-15T00:00:00+00:00",
                    "deviceId": "PROBE-1",
                }
            ],
            "crop_observations": [
                {
                    "_id": "scout_22",
                    "type": "pest",
                    "title": "Confirmed Scouting 2022",
                    "confirmed": True,
                    "confirmedBy": "agronomist_1",
                    "observedAt": "2022-06-02T10:00:00+00:00",
                    "confirmedAt": "2022-06-02T14:00:00+00:00",
                    "createdAt": "2022-06-02T14:00:00+00:00",
                }
            ],
            "crop_tasks": [],
        }),
        encoding="utf-8",
    )

    # Notice: do NOT clear response cache; canonical domain cache creation MUST bust archive_state_version!
    r_ok_dom = client.get(
        f"/v2/plots/{plot_id}/historical-intelligence?as_of=2022-08-01&knowledge_cutoff=2022-08-15",
        headers=_signed_headers(plot_id, tenant_id, farm_id, query_pairs=q_params),
    )
    assert r_ok_dom.status_code == 200
    d_ok = r_ok_dom.json()
    assert d_ok["archive_state_version"] != d_bad["archive_state_version"]
    gates_ok = d_ok["causal_integrity_gates"]
    assert gates_ok["domain_cache_scope_verified"] is True
    assert gates_ok["domain_and_geometry_scoped"] is True
    assert gates_ok["time_matched_spatial_enforced"] is True
    # No spatial rasters / probe coordinates yet -> honest False (plot mean fallback, not 2D pixel match)
    assert gates_ok["p1_1_time_matched_spatial"] is False
    assert gates_ok["p1_2_affirmative_probe_calibration"] is True
    assert gates_ok["p1_3_authenticated_scouting_only"] is True
    assert gates_ok["p1_4_weather_publication_lag_enforced"] is True
    assert gates_ok["calibrated_probe_evidence_present"] is True
    assert gates_ok["confirmed_scouting_present"] is True
    assert d_ok["domain_identity"]["soil_texture"] == "loam"
    assert d_ok["domain_identity"]["crop_identity_verified"] is False

    # Now add a real spatial .SAFE raster for 2022-06-01 + probe coordinates inside polygon -> p1_1_time_matched_spatial becomes True!
    import numpy as np
    sdir = artifacts_dir / "real_scenes" / plot_id / "S2_20220601"
    sdir.mkdir(parents=True, exist_ok=True)
    h, w = 14, 14
    dx = (2.660 - 2.655) / w
    dy = (36.511 - 36.507) / h
    rs = RasterStore()
    rs.save_band(str(sdir / "B04.npz"), np.full((h, w), 0.08, dtype=np.float32))
    rs.save_band(str(sdir / "B08.npz"), np.full((h, w), 0.36, dtype=np.float32))
    rs.save_band(str(sdir / "B11.npz"), np.full((h, w), 0.24, dtype=np.float32))
    rs.save_band(str(sdir / "SCL.npz"), np.full((h, w), 4, dtype=np.int16))
    (sdir / "metadata.json").write_text(
        json.dumps({
            "scene_id": "S2_20220601",
            "sensor": "sentinel2",
            "acquisition_datetime": "2022-06-01T10:30:00+00:00",
            "crs": "EPSG:4326",
            "transform": [2.655, dx, 0.0, 36.511, 0.0, -dy],
            "width": w,
            "height": h,
        }),
        encoding="utf-8",
    )
    s1_dir = artifacts_dir / "real_scenes" / plot_id / "S1_20220530"
    s1_dir.mkdir(parents=True, exist_ok=True)
    rs.save_band(str(s1_dir / "VV.npz"), np.full((h, w), -11.5, dtype=np.float32))
    rs.save_band(str(s1_dir / "VH.npz"), np.full((h, w), -17.5, dtype=np.float32))
    (s1_dir / "metadata.json").write_text(
        json.dumps({
            "scene_id": "S1_20220530",
            "sensor": "sentinel1",
            "acquisition_datetime": "2022-05-30T18:00:00+00:00",
            "crs": "EPSG:4326",
            "transform": [2.655, dx, 0.0, 36.511, 0.0, -dy],
            "width": w,
            "height": h,
            "band_units": {"VV": "db", "VH": "db"},
        }),
        encoding="utf-8",
    )
    dom_obj = json.loads(scoped_dom_path.read_text(encoding="utf-8"))
    dom_obj["sensor_readings"][0]["latitude"] = 36.509
    dom_obj["sensor_readings"][0]["longitude"] = 2.6575
    scoped_dom_path.write_text(json.dumps(dom_obj), encoding="utf-8")
    main_mod._HIST_INTEL_RESPONSE_CACHE.clear()
    # Clear old non-spatial checkpoints so spatial raster gets assimilated cleanly
    import shutil
    shutil.rmtree(artifacts_dir / "historical_intelligence_checkpoints", ignore_errors=True)

    r_spatial_dom = client.get(
        f"/v2/plots/{plot_id}/historical-intelligence?as_of=2022-08-01&knowledge_cutoff=2022-08-15",
        headers=_signed_headers(plot_id, tenant_id, farm_id, query_pairs=q_params),
    )
    assert r_spatial_dom.status_code == 200
    d_sp = r_spatial_dom.json()
    assert d_sp["causal_integrity_gates"]["p1_1_time_matched_spatial"] is True
    assert d_sp["independent_field_validation"]["sensor_vwc_validation"]["time_matched_spatial_pixel_count"] >= 1
    assert "continuous_prospective_qualification" in d_sp
    assert any(
        len(fc.get("spatial_forecast_surfaces") or []) >= 1
        for fc in (d_sp.get("causal_forecasts") or [])
    )


def _signed_custom_headers(
    method: str,
    path: str,
    plot_id: str,
    tenant_id: str,
    farm_id: str,
    *,
    query_pairs: List[tuple[str, str]] | None = None,
    body_bytes: bytes = b"",
) -> Dict[str, str]:
    ts = str(int(time.time()))
    nonce = uuid.uuid4().hex
    sig = compute_request_signature(
        method.upper(),
        path,
        query_pairs or [],
        tenant_id,
        farm_id,
        plot_id,
        body_bytes,
        ts,
        nonce,
        "v1",
    )
    return {
        "X-AgriBrain-Signature": sig,
        "X-AgriBrain-Timestamp": ts,
        "X-AgriBrain-Nonce": nonce,
        "X-AgriBrain-Key-Version": "v1",
        "X-Tenant-Id": tenant_id,
        "X-Farm-Id": farm_id,
        "X-Plot-Id": plot_id,
    }


def test_v31_fastapi_worldline_head_live_observation_ingest_and_spatial_forecasts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify V3.1 FastAPI /worldline-head, /prospective-observations/ingest, and /prospective-qualification."""
    import numpy as np
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer0.asmae_scene_products import scene_product_store as sps_mod
    from services.agribrain.layer05_asmae.history.prospective_forecast_ledger import ProspectiveForecastLedger

    artifacts_dir = tmp_path / "artifacts_v31"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGRIBRAIN_ARTIFACTS_DIR", str(artifacts_dir))
    main_mod._HIST_INTEL_RESPONSE_CACHE.clear()

    class _IsolatedSceneProductStore:
        def __init__(self, pid: str, run_id: str | None = None, provider_product_id: str | None = None):
            self.plot_id = pid
            self.run_id = run_id
            self.provider_product_id = provider_product_id
            self.base_dir = str(artifacts_dir / "real_scenes" / pid)
            Path(self.base_dir).mkdir(parents=True, exist_ok=True)
            self.raster_store = RasterStore()

    monkeypatch.setattr(sps_mod, "SceneProductStore", _IsolatedSceneProductStore)

    plot_id = "p_live_v31"
    tenant_id = "t_live_v31"
    farm_id = "f_live_v31"
    poly = _sample_polygon()
    gh = compute_geometry_hash(poly)

    # Seed scoped report + initial observation + 1 pending +7d issuance
    rpt_path = (
        artifacts_dir
        / "archive_pilot_reports"
        / tenant_id
        / farm_id
        / plot_id
        / "historical_state_intelligence_summary.json"
    )
    rpt_path.parent.mkdir(parents=True, exist_ok=True)
    rpt_path.write_text(
        json.dumps(
            {
                "plot_id": plot_id,
                "tenant_id": tenant_id,
                "farm_id": farm_id,
                "geometry_hash": gh,
                "polygon_geojson": poly,
            }
        ),
        encoding="utf-8",
    )

    wl = CanonicalWorldlineService(
        root=artifacts_dir / "historical_intelligence_worldlines",
        require_durable_anchor=False,
    )
    with patch("services.agribrain.world_model.canonical_worldline._now", return_value="2025-10-01T12:00:00+00:00"):
        wl.commit_proposal(
            plot_id=plot_id,
            tenant_id=tenant_id,
            namespace="default",
            effective_at="2025-10-01T10:30:00+00:00",
            proposal=WorldlineEventProposal(
                event_type="OBSERVATION_QUALIFIED",
                geometry_version=gh[:16],
                evidence_set_hash="sha256:" + "1" * 64,
                payload={
                    "observation_qualified": {
                        "schema_version": "observation_qualified_v1",
                        "observation_role": "qualified_satellite_observation",
                        "geometry_hash": gh,
                        "scene_id": "S2_INIT_20251001",
                        "source": "sentinel2",
                        "acquisition_time": "2025-10-01T10:30:00+00:00",
                        "cloud_score": 0.02,
                        "quality_score": 0.95,
                        "valid_pixel_fraction": 1.0,
                        "raw_resolution_m": 10.0,
                        "source_content_hash": "sha256:" + "1" * 64,
                        "metrics": {"ndvi_mean": 0.52, "ndmi_mean": 0.28},
                    }
                },
                model_version="asmae_archive_observation_v1",
                calibration_version="unassimilated_observation_v1",
                authority_contract_version="auth_copernicus_v1",
                authority_ref="stac_sentinel2",
                state_schema_version="observation_qualified_v1",
                observation_or_valid_time="2025-10-01T10:30:00+00:00",
            ),
        )

    # Issue a +7d forecast at 2025-10-02 targeting 2025-10-09
    ledger = ProspectiveForecastLedger(
        artifacts_dir / "prospective_forecast_ledger",
        require_worldline_proof=True,
    )
    ledger.record_forecast_issuance(
        forecast_id="prosp_api_v31_h7",
        plot_id=plot_id,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=gh,
        issued_at="2025-10-02T00:00:00+00:00",
        knowledge_cutoff_time="2025-10-02T00:00:00+00:00",
        target_valid_time="2025-10-09T10:30:00+00:00",
        horizon_days=7,
        model_version="asmae_hist_cross_layer_v5",
        calibration_version="asmae_causal_spatial_cal_v10",
        state_schema_version="asmae_state_v1_13",
        input_manifest_hash="sha256:" + "a" * 64,
        observation_lineage_hash="sha256:" + "b" * 64,
        crop_chronology_hash="sha256:" + "c" * 64,
        weather_lineage_hash="sha256:" + "d" * 64,
        specialist_config_hash="sha256:" + "e" * 64,
        complete_model_state={"state_means": {"vigor": 0.55}},
        crop_posterior={"crop": "unknown", "crop_identity_verified": False},
        weather_forecast={"horizon_days": 7},
        channel_calibration={},
        specialist_outputs={},
        bma_weights={"asmae_causal_calibrated": 1.0},
        predicted_channels={
            "ndvi": {
                "mean": 0.58,
                "raw_mean": 0.57,
                "bma_mean": 0.58,
                "sigma": 0.05,
                "raw_sigma": 0.06,
                "bma_sigma": 0.05,
                "y_pers": 0.52,
                "y_pers_observed_at": "2025-10-01T10:30:00+00:00",
            }
        },
    )

    client = TestClient(main_mod.app)

    # 1. Check initial worldline-head
    head_path = f"/v2/plots/{plot_id}/worldline-head"
    r_head0 = client.get(
        head_path,
        headers=_signed_custom_headers("GET", head_path, plot_id, tenant_id, farm_id),
    )
    assert r_head0.status_code == 200
    head0 = r_head0.json()
    assert head0["observation_count"] == 1
    assert head0["prospective_issuance_count"] == 1
    assert head0["prospective_scored_count"] == 0

    # 2. Reject caller-forged y_obs on /prospective-observations/ingest (422)
    ingest_path = f"/v2/plots/{plot_id}/prospective-observations/ingest"
    bad_body = json.dumps({"y_obs": 0.99, "qualified_scene": {"scene_id": "S2_20251009"}}).encode("utf-8")
    r_forged = client.post(
        ingest_path,
        content=bad_body,
        headers={
            "Content-Type": "application/json",
            **_signed_custom_headers("POST", ingest_path, plot_id, tenant_id, farm_id, body_bytes=bad_body),
        },
    )
    assert r_forged.status_code == 422
    assert "caller_forged" in r_forged.text

    # 3. Write real .npz raster for 2025-10-09 and ingest via API -> scores pending +7d forecast
    sdir = artifacts_dir / "real_scenes" / plot_id / "S2_20251009"
    sdir.mkdir(parents=True, exist_ok=True)
    h, w = 14, 14
    dx = (2.660 - 2.655) / w
    dy = (36.511 - 36.507) / h
    rs = RasterStore()
    rs.save_band(str(sdir / "B04.npz"), np.full((h, w), 0.08, dtype=np.float32))
    rs.save_band(str(sdir / "B08.npz"), np.full((h, w), 0.30, dtype=np.float32))
    rs.save_band(str(sdir / "B11.npz"), np.full((h, w), 0.22, dtype=np.float32))
    rs.save_band(str(sdir / "SCL.npz"), np.full((h, w), 4, dtype=np.int16))
    (sdir / "metadata.json").write_text(
        json.dumps(
            {
                "scene_id": "S2_20251009",
                "sensor": "sentinel2",
                "acquisition_datetime": "2025-10-09T10:30:00+00:00",
                "crs": "EPSG:4326",
                "transform": [2.655, dx, 0.0, 36.511, 0.0, -dy],
                "width": w,
                "height": h,
            }
        ),
        encoding="utf-8",
    )

    good_body = json.dumps(
        {
            "qualified_scene": {
                "scene_id": "S2_20251009",
                "source": "sentinel2",
                "acquisition_time": "2025-10-09T10:30:00+00:00",
                "cloud_score": 0.02,
                "quality_score": 0.95,
                "valid_pixel_fraction": 1.0,
                "resolution_m": 10.0,
            }
        }
    ).encode("utf-8")
    r_ingest = client.post(
        ingest_path,
        content=good_body,
        headers={
            "Content-Type": "application/json",
            **_signed_custom_headers("POST", ingest_path, plot_id, tenant_id, farm_id, body_bytes=good_body),
        },
    )
    assert r_ingest.status_code == 200, r_ingest.text
    ing_json = r_ingest.json()
    assert ing_json["scored_now_count"] == 1
    assert ing_json["qualification"]["verified_score_count"] == 1
    assert ing_json["qualification"]["qualification_passed"] is False

    # 4. Duplicate delivery is idempotent (0 newly scored, 1 skipped)
    r_ingest_dup = client.post(
        ingest_path,
        content=good_body,
        headers={
            "Content-Type": "application/json",
            **_signed_custom_headers("POST", ingest_path, plot_id, tenant_id, farm_id, body_bytes=good_body),
        },
    )
    assert r_ingest_dup.status_code == 200
    assert r_ingest_dup.json()["scored_now_count"] == 0
    assert r_ingest_dup.json()["already_scored_skipped"] == 1

    # 5. Worldline head advances incrementally
    r_head1 = client.get(
        head_path,
        headers=_signed_custom_headers("GET", head_path, plot_id, tenant_id, farm_id),
    )
    assert r_head1.status_code == 200
    head1 = r_head1.json()
    assert head1["archive_state_version"] != head0["archive_state_version"]
    assert head1["observation_count"] == 2
    assert head1["prospective_scored_count"] == 1

    # 6. /prospective-qualification endpoint returns verified score & hold gates
    qual_path = f"/v2/plots/{plot_id}/prospective-qualification"
    r_qual = client.get(
        qual_path,
        headers=_signed_custom_headers("GET", qual_path, plot_id, tenant_id, farm_id),
    )
    assert r_qual.status_code == 200
    assert r_qual.json()["qualification"]["verified_score_count"] == 1
    assert r_qual.json()["ledger_summary"]["sqlite_verified"] is True

"""Comprehensive unit tests for ASMAE V4.2-B, V4.2-C, and V4.2-E:
  - V4.2-B: CopernicusCDSECatalogueClient, OpenMeteoERA5RefreshClient (+5d causal available_at),
            and SatelliteCatalogueAcquisitionAdapter (offline vs online reconciliation & download).
  - V4.2-C: 6-state 2015 archive completeness reconciliation and all 5 gap diagnostic classes.
  - V4.2-E: 6-stage structured historical event lifecycle with strict bitemporal non-leakage,
            append-only hypothesis revision, and non-circular learning signals.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping

import numpy as np
import pytest

from services.agribrain.layer05_asmae.history.archive_completeness import (
    ARCHIVE_STATUS_AVAILABLE_AND_ASSIMILATED,
    ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED,
    ARCHIVE_STATUS_AVAILABLE_BUT_REJECTED,
    ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED,
    ARCHIVE_STATUS_TAXONOMY,
    ARCHIVE_STATUS_UNAVAILABLE_FROM_PROVIDER,
    ARCHIVE_STATUS_UNKNOWN_AVAILABILITY,
    COPERNICUS_CDSE_STAC_SEARCH_URL,
    GAP_CLASS_ACQUISITION_BACKLOG,
    GAP_CLASS_PROCESSING_BACKLOG,
    GAP_CLASS_QUALITY_REJECTION_GAP,
    GAP_CLASS_UNAVAILABLE_FROM_PROVIDER,
    GAP_CLASS_UNKNOWN_AVAILABILITY,
    OPEN_METEO_ERA5_ARCHIVE_URL,
    RECONCILIATION_CONTRACT_VERSION,
    CopernicusCDSECatalogueClient,
    OpenMeteoERA5RefreshClient,
    SatelliteCatalogueAcquisitionAdapter,
    load_catalogue_manifest,
    reconcile_historical_archive_completeness,
    save_catalogue_manifest,
)
from services.agribrain.layer05_asmae.history.autonomous_lifecycle import (
    ObservationAcquisitionAdapter,
)
from services.agribrain.layer05_asmae.history.intervention_intelligence import (
    COMPETING_HYPOTHESIS_CATALOG,
    CausalInterventionEvaluator,
)


# ---------------------------------------------------------------------------
# Shared Helpers
# ---------------------------------------------------------------------------

def _test_polygon() -> Dict[str, Any]:
    return {
        "type": "Feature",
        "properties": {"name": "v42_plot"},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[
                [2.655, 36.507],
                [2.660, 36.507],
                [2.660, 36.512],
                [2.655, 36.512],
                [2.655, 36.507],
            ]],
        },
    }


def _wl_obs_event(
    scene_id: str,
    acq_iso: str,
    *,
    geometry_hash: str = "gh_v42_test",
    source: str = "sentinel2",
) -> Dict[str, Any]:
    return {
        "event_id": f"ev_{scene_id}",
        "event_type": "OBSERVATION_QUALIFIED",
        "observation_or_valid_time": acq_iso,
        "payload": {
            "observation_qualified": {
                "scene_id": scene_id,
                "provider_product_id": f"{scene_id}.SAFE",
                "geometry_hash": geometry_hash,
                "source": source,
                "acquisition_time": acq_iso,
            }
        },
    }


class _DummySceneStore:
    def __init__(self, base_dir: Path) -> None:
        self.base_dir = str(base_dir)
        base_dir.mkdir(parents=True, exist_ok=True)


def _write_local_scene(
    root: Path,
    *,
    scene_id: str,
    acq_iso: str,
    sensor: str = "sentinel2",
    with_npz: bool = True,
    as_safe_dir: bool = False,
) -> Path:
    dir_name = f"{scene_id}.SAFE" if as_safe_dir and not scene_id.endswith(".SAFE") else scene_id
    sdir = root / dir_name
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "metadata.json").write_text(
        json.dumps({
            "scene_id": scene_id,
            "provider_product_id": dir_name,
            "sensor": sensor,
            "source": sensor,
            "acquisition_datetime": acq_iso,
        }),
        encoding="utf-8",
    )
    if with_npz:
        np.savez(sdir / "B04.npz", data=np.full((4, 4), 0.08, dtype=np.float32))
        np.savez(sdir / "B08.npz", data=np.full((4, 4), 0.35, dtype=np.float32))
    return sdir


def _build_era5_weather(
    start_day: str,
    num_days: int,
    *,
    rain_days: Dict[str, float] | None = None,
    tmax: float = 28.0,
    et0: float = 4.2,
    lag_days: int = 5,
) -> Dict[str, Dict[str, Any]]:
    rain_map = rain_days or {}
    d0 = datetime.fromisoformat(f"{start_day}T00:00:00+00:00").date()
    out: Dict[str, Dict[str, Any]] = {}
    for i in range(num_days):
        d = d0 + timedelta(days=i)
        ds = d.isoformat()
        p = float(rain_map.get(ds, 0.0))
        out[ds] = {
            "precipitation_mm": p,
            "et0_mm": float(et0),
            "temp_max_c": float(tmax),
            "temp_min_c": float(tmax - 10.0),
            "available_at": f"{(d + timedelta(days=lag_days)).isoformat()}T00:00:00Z",
        }
    return out


# ===========================================================================
# 1. V4.2-C Tests: All 6 Archive Statuses & All 5 Gap Diagnostic Classes
# ===========================================================================

def test_v42c_all_6_archive_statuses_and_4_catalog_verified_gap_classes(tmp_path: Path):
    """Verify all 6 statuses and acquisition/processing/rejection/unavailable gap classifications."""
    gh = "gh_plot_2015"
    # Assimilated anchors spaced to create 4 distinct interior gaps (> 20 days each) in 2015-2016:
    # Anchor 1: 2015-07-01 (covers 2015 baseline!)
    # Gap 1 (2015-07-01 -> 2015-08-15, 45d): contains ONLY provider catalog scene -> acquisition_backlog
    # Anchor 2: 2015-08-15
    # Gap 2 (2015-08-15 -> 2015-10-01, 47d): contains local .SAFE dir -> processing_backlog
    # Anchor 3: 2015-10-01
    # Gap 3 (2015-10-01 -> 2015-11-20, 50d): contains ONLY rejected scene -> quality_rejection_gap
    # Anchor 4: 2015-11-20
    # Gap 4 (2015-11-20 -> 2016-01-10, 51d): provider catalog SUCCEEDED and has 0 scenes -> unavailable_from_provider
    # Anchor 5: 2016-01-10
    wl_events = [
        _wl_obs_event("S2A_MSIL2A_20150701T103000", "2015-07-01T10:30:00Z", geometry_hash=gh),
        _wl_obs_event("S2A_MSIL2A_20150815T103000", "2015-08-15T10:30:00Z", geometry_hash=gh),
        _wl_obs_event("S2A_MSIL2A_20151001T103000", "2015-10-01T10:30:00Z", geometry_hash=gh),
        _wl_obs_event("S1A_IW_GRDH_20151120T060000", "2015-11-20T06:00:00Z", geometry_hash=gh, source="sentinel1"),
        _wl_obs_event("S2A_MSIL2A_20160110T103000", "2016-01-10T10:30:00Z", geometry_hash=gh),
    ]

    # Local raw .SAFE directory (downloaded but not processed) inside Gap 2
    local_safe = tmp_path / "S2A_MSIL2A_20150908T103021_N0204_R108.SAFE"
    local_safe.mkdir(parents=True)

    # Rejected scene inside Gap 3
    rejected = [
        {
            "scene_id": "S2A_MSIL2A_20151025T103000",
            "acquisition_time": "2015-10-25T10:30:00Z",
            "sensor": "sentinel2",
            "reason": "cloud_cover_exceeded",
        }
    ]

    # Successful provider catalog covering 2015-06-23 -> 2016-01-20
    # Includes assimilated scenes (must deduplicate!), rejected scene, local scene, + 1 missing scene in Gap 1
    provider_catalog = {
        "queried": True,
        "query_succeeded": True,
        "provider": "copernicus_cdse_stac",
        "start_date": "2015-06-23",
        "end_date": "2016-01-20",
        "items": [
            {
                "scene_id": "S2A_MSIL2A_20150701T103000",
                "provider_product_id": "S2A_MSIL2A_20150701T103000.SAFE",
                "sensor": "sentinel2",
                "acquisition_datetime": "2015-07-01T10:30:00Z",
                "cloud_cover": 2.0,
                "collection": "sentinel-2-l2a",
            },
            {
                "scene_id": "S2A_MSIL2A_20150725T103000",
                "provider_product_id": "S2A_MSIL2A_20150725T103000.SAFE",
                "sensor": "sentinel2",
                "acquisition_datetime": "2015-07-25T10:30:00Z",
                "cloud_cover": 5.0,
                "collection": "sentinel-2-l2a",
            },
            {
                "scene_id": "S2A_MSIL2A_20150908T103021_N0204_R108",
                "provider_product_id": "S2A_MSIL2A_20150908T103021_N0204_R108.SAFE",
                "sensor": "sentinel2",
                "acquisition_datetime": "2015-09-08T10:30:21Z",
                "cloud_cover": 1.0,
                "collection": "sentinel-2-l2a",
            },
            {
                "scene_id": "S2A_MSIL2A_20151025T103000",
                "provider_product_id": "S2A_MSIL2A_20151025T103000.SAFE",
                "sensor": "sentinel2",
                "acquisition_datetime": "2015-10-25T10:30:00Z",
                "cloud_cover": 92.0,
                "collection": "sentinel-2-l2a",
            },
        ],
        "error": None,
    }

    report = reconcile_historical_archive_completeness(
        plot_id="plot_2015",
        geometry_hash=gh,
        worldline_events=wl_events,
        local_scene_dirs=[local_safe],
        rejected_scenes=rejected,
        provider_catalog_result=provider_catalog,
        target_start_date="2015-06-23",
        target_end_date="2016-01-20",
        gap_threshold_days=20,
    )

    assert report["reconciliation_contract_version"] == RECONCILIATION_CONTRACT_VERSION
    assert set(report["status_counts"].keys()) == set(ARCHIVE_STATUS_TAXONOMY)
    assert report["status_counts"][ARCHIVE_STATUS_AVAILABLE_AND_ASSIMILATED] == 5
    assert report["status_counts"][ARCHIVE_STATUS_AVAILABLE_BUT_REJECTED] == 1
    assert report["status_counts"][ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED] == 1
    assert report["status_counts"][ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED] == 1
    assert report["status_counts"][ARCHIVE_STATUS_UNAVAILABLE_FROM_PROVIDER] == 1
    assert report["status_counts"][ARCHIVE_STATUS_UNKNOWN_AVAILABILITY] == 0

    assert report["earliest_assimilated_date"] == "2015-07-01"
    assert report["latest_assimilated_date"] == "2016-01-10"
    assert report["covers_2015_baseline"] is True
    assert report["backfill_backlog_count"] == 2  # 1 not downloaded + 1 downloaded not processed
    assert report["longest_observation_gap_days"] == 51

    # Verify all 4 interior gaps classified accurately
    gap_map = {(g["gap_start_date"], g["gap_end_date"]): g for g in report["gap_diagnostics"]}
    assert gap_map[("2015-07-01", "2015-08-15")]["classification"] == GAP_CLASS_ACQUISITION_BACKLOG
    assert gap_map[("2015-08-15", "2015-10-01")]["classification"] == GAP_CLASS_PROCESSING_BACKLOG
    assert gap_map[("2015-10-01", "2015-11-20")]["classification"] == GAP_CLASS_QUALITY_REJECTION_GAP
    assert gap_map[("2015-11-20", "2016-01-10")]["classification"] == GAP_CLASS_UNAVAILABLE_FROM_PROVIDER
    assert gap_map[("2015-11-20", "2016-01-10")]["provider_catalog_verified"] is True

    # Annual coverage matrix covers 2015..2016
    assert "2015" in report["annual_coverage"]
    assert "2016" in report["annual_coverage"]
    assert report["annual_coverage"]["2015"]["assimilated_count"] == 4
    assert report["annual_coverage"]["2015"]["sensors"] == ["sentinel1", "sentinel2"]
    assert report["annual_coverage"]["2016"]["assimilated_count"] == 1


def test_v42c_unqueried_or_failed_catalog_never_claims_unavailable_from_provider():
    """When provider catalog is unqueried or failed, empty gaps MUST be unknown_availability."""
    gh = "gh_unknown_gap"
    wl_events = [
        _wl_obs_event("S2A_20220301", "2022-03-01T10:30:00Z", geometry_hash=gh),
        _wl_obs_event("S2A_20220515", "2022-05-15T10:30:00Z", geometry_hash=gh),
    ]

    # Case A: provider_catalog_result is None (not queried)
    rep_none = reconcile_historical_archive_completeness(
        plot_id="plot_unk",
        geometry_hash=gh,
        worldline_events=wl_events,
        provider_catalog_result=None,
        target_start_date="2022-03-01",
        target_end_date="2022-05-15",
        gap_threshold_days=20,
    )
    assert rep_none["covers_2015_baseline"] is False
    assert rep_none["status_counts"][ARCHIVE_STATUS_UNAVAILABLE_FROM_PROVIDER] == 0
    assert rep_none["status_counts"][ARCHIVE_STATUS_UNKNOWN_AVAILABILITY] == 1
    assert rep_none["gap_diagnostics"][0]["classification"] == GAP_CLASS_UNKNOWN_AVAILABILITY
    assert rep_none["gap_diagnostics"][0]["provider_catalog_verified"] is False
    # Annual matrix STILL starts at 2015 through 2022
    assert list(rep_none["annual_coverage"].keys()) == [str(y) for y in range(2015, 2023)]

    # Case B: provider catalog query FAILED
    rep_failed = reconcile_historical_archive_completeness(
        plot_id="plot_unk",
        geometry_hash=gh,
        worldline_events=wl_events,
        provider_catalog_result={
            "queried": True,
            "query_succeeded": False,
            "provider": "copernicus_cdse_stac",
            "start_date": "2022-03-01",
            "end_date": "2022-05-15",
            "items": [],
            "error": "TimeoutError: timed out",
        },
        target_start_date="2022-03-01",
        target_end_date="2022-05-15",
        gap_threshold_days=20,
    )
    assert rep_failed["provider_catalog_queried"] is True
    assert rep_failed["provider_catalog_succeeded"] is False
    assert rep_failed["status_counts"][ARCHIVE_STATUS_UNAVAILABLE_FROM_PROVIDER] == 0
    assert rep_failed["status_counts"][ARCHIVE_STATUS_UNKNOWN_AVAILABILITY] == 1
    assert rep_failed["gap_diagnostics"][0]["classification"] == GAP_CLASS_UNKNOWN_AVAILABILITY


# ===========================================================================
# 2. V4.2-B Tests: Copernicus CDSE Client, Open-Meteo ERA5 Client, Adapter
# ===========================================================================

def test_v42b_cdse_catalogue_client_pagination_normalization_and_error_handling():
    """Verify CDSE STAC client follows paginated next links, normalizes items, and handles failures cleanly."""
    calls: List[Dict[str, Any]] = []

    def _mock_post(url: str, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        calls.append({"url": url, "payload": dict(payload), "timeout": timeout})
        if "token" not in payload:
            return {
                "type": "FeatureCollection",
                "features": [
                    {
                        "id": "S2A_MSIL2A_20150704T103026",
                        "collection": "sentinel-2-l2a",
                        "properties": {
                            "datetime": "2015-07-04T10:30:26Z",
                            "eo:cloud_cover": 8.5,
                            "productIdentifier": "S2A_MSIL2A_20150704T103026.SAFE",
                        },
                    }
                ],
                "links": [
                    {
                        "rel": "next",
                        "href": COPERNICUS_CDSE_STAC_SEARCH_URL,
                        "method": "POST",
                        "merge": True,
                        "body": {"token": "page_2_cursor"},
                    }
                ],
            }
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "id": "S1A_IW_GRDH_1SDV_20150712T060100",
                    "collection": "sentinel-1-grd",
                    "properties": {
                        "datetime": "2015-07-12T06:01:00Z",
                    },
                },
                # Duplicate of page 1 item to verify deduplication
                {
                    "id": "S2A_MSIL2A_20150704T103026",
                    "collection": "sentinel-2-l2a",
                    "properties": {
                        "datetime": "2015-07-04T10:30:26Z",
                        "eo:cloud_cover": 8.5,
                    },
                },
            ],
            "links": [],
        }

    client = CopernicusCDSECatalogueClient(http_post_fn=_mock_post, max_pages=5)
    res = client.search_plot_archive(
        _test_polygon(),
        start_date="2015-06-23",
        end_date="2015-07-31",
    )

    assert res["queried"] is True
    assert res["query_succeeded"] is True
    assert res["provider"] == "copernicus_cdse_stac"
    assert res["pages_fetched"] == 2
    assert res["error"] is None
    assert len(calls) == 2
    assert calls[0]["url"] == COPERNICUS_CDSE_STAC_SEARCH_URL
    assert calls[0]["payload"]["collections"] == ["sentinel-2-l2a", "sentinel-1-grd"]
    assert calls[1]["payload"]["token"] == "page_2_cursor"

    assert len(res["items"]) == 2
    s2_item, s1_item = res["items"]
    assert s2_item["scene_id"] == "S2A_MSIL2A_20150704T103026"
    assert s2_item["provider_product_id"] == "S2A_MSIL2A_20150704T103026.SAFE"
    assert s2_item["sensor"] == "sentinel2"
    assert s2_item["cloud_cover"] == pytest.approx(8.5)
    assert s2_item["collection"] == "sentinel-2-l2a"

    assert s1_item["scene_id"] == "S1A_IW_GRDH_1SDV_20150712T060100"
    assert s1_item["sensor"] == "sentinel1"
    assert s1_item["cloud_cover"] is None
    assert s1_item["collection"] == "sentinel-1-grd"

    # Error handling when HTTP raises
    def _failing_post(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        raise RuntimeError("cdse_unreachable")

    err_client = CopernicusCDSECatalogueClient(http_post_fn=_failing_post)
    err_res = err_client.search_plot_archive(_test_polygon(), start_date="2015-06-23", end_date="2015-07-31")
    assert err_res["queried"] is True
    assert err_res["query_succeeded"] is False
    assert err_res["items"] == []
    assert "cdse_unreachable" in str(err_res["error"])


def test_v42b_open_meteo_era5_client_strict_5d_causal_available_at_and_cache(tmp_path: Path):
    """Verify ERA5 client stamps strict +5d 00:00:00Z available_at and integrates with fail-closed bitemporal filter."""
    captured: List[Dict[str, Any]] = []

    def _mock_get(url: str, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        captured.append({"url": url, "params": dict(params)})
        return {
            "daily": {
                "time": ["2026-07-01", "2026-07-05", "2026-07-10"],
                "temperature_2m_max": [31.2, 34.0, 36.5],
                "temperature_2m_min": [18.0, 20.0, 21.5],
                "precipitation_sum": [0.0, 12.5, 0.0],
                "et0_fao_evapotranspiration": [4.8, 4.1, 5.6],
            }
        }

    client = OpenMeteoERA5RefreshClient(http_get_fn=_mock_get)
    cache_path = tmp_path / "weather_cache.json"
    res = client.refresh_weather_cache(
        _test_polygon(),
        cache_path,
        start_date="2026-07-01",
        end_date="2026-07-10",
    )

    assert res["queried"] is True
    assert res["query_succeeded"] is True
    assert res["days_fetched"] == 3
    assert captured[0]["url"] == OPEN_METEO_ERA5_ARCHIVE_URL
    assert "et0_fao_evapotranspiration" in captured[0]["params"]["daily"]

    wx = res["daily_weather"]
    # Exact +5d ERA5 causal publication lag at 00:00:00Z
    assert wx["2026-07-01"]["available_at"] == "2026-07-06T00:00:00Z"
    assert wx["2026-07-05"]["available_at"] == "2026-07-10T00:00:00Z"
    assert wx["2026-07-10"]["available_at"] == "2026-07-15T00:00:00Z"
    assert wx["2026-07-05"]["precipitation_mm"] == pytest.approx(12.5)
    assert wx["2026-07-05"]["et0_mm"] == pytest.approx(4.1)

    # Cache persisted cleanly
    saved = json.loads(cache_path.read_text(encoding="utf-8"))
    assert set(saved["daily_weather"].keys()) == {"2026-07-01", "2026-07-05", "2026-07-10"}

    # Verify strict P1-04 causal availability in CausalInterventionEvaluator at K = 2026-07-10T12:00:00Z:
    # 2026-07-01 (avail Jul 6) and 2026-07-05 (avail Jul 10 00:00Z) are admitted,
    # while 2026-07-10 (avail Jul 15 00:00Z > K) MUST be excluded!
    evaluator = CausalInterventionEvaluator()
    ev_res = evaluator.evaluate_interventions_and_events(
        trajectory=[],
        daily_weather=wx,
        management_events=[],
        valid_time_T="2026-07-10T12:00:00Z",
        knowledge_cutoff_K="2026-07-10T12:00:00Z",
        strict_bitemporal=True,
    )
    assert ev_res["summary_counts"]["filtered_weather_days"] == 2
    excluded_wx = [e for e in ev_res["excluded_bitemporal_events"] if e["record_type"] == "weather_day"]
    assert len(excluded_wx) == 1
    assert excluded_wx[0]["date"] == "2026-07-10"
    assert excluded_wx[0]["reason"] == "after_knowledge_cutoff_K"


def test_v42b_satellite_catalogue_acquisition_adapter_offline_vs_mocked_online(tmp_path: Path):
    """Verify protocol compliance, truthful offline/online flags, optional download_fn, and weather refresh."""
    plot_id = "plot_adapt"
    gh = "gh_adapt_v42"
    store = _DummySceneStore(tmp_path / "scenes" / plot_id)

    # Pre-existing local scene (uncommitted)
    _write_local_scene(
        Path(store.base_dir),
        scene_id="S2A_LOCAL_20250601",
        acq_iso="2025-06-01T10:30:00Z",
    )
    wl_events = [
        _wl_obs_event("S2A_ASSIM_20250501", "2025-05-01T10:30:00Z", geometry_hash=gh),
    ]

    def _mock_stac(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "features": [
                {
                    "id": "S2A_ASSIM_20250501",
                    "collection": "sentinel-2-l2a",
                    "properties": {"datetime": "2025-05-01T10:30:00Z", "eo:cloud_cover": 3.0},
                },
                {
                    "id": "S2A_LOCAL_20250601",
                    "collection": "sentinel-2-l2a",
                    "properties": {"datetime": "2025-06-01T10:30:00Z", "eo:cloud_cover": 4.0},
                },
                {
                    "id": "S2A_REMOTE_20250625",
                    "collection": "sentinel-2-l2a",
                    "properties": {"datetime": "2025-06-25T10:30:00Z", "eo:cloud_cover": 2.0},
                },
            ],
            "links": [],
        }

    def _mock_era5(url: str, params: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "daily": {
                "time": ["2025-06-01", "2025-06-02"],
                "temperature_2m_max": [29.0, 30.0],
                "temperature_2m_min": [17.0, 18.0],
                "precipitation_sum": [0.0, 4.0],
                "et0_fao_evapotranspiration": [4.5, 4.6],
            }
        }

    adapter = SatelliteCatalogueAcquisitionAdapter(
        catalogue_client=CopernicusCDSECatalogueClient(http_post_fn=_mock_stac),
        weather_client=OpenMeteoERA5RefreshClient(http_get_fn=_mock_era5),
    )

    # Protocol conformance check
    assert isinstance(adapter, ObservationAcquisitionAdapter)
    disc_direct = adapter.discover_scenes(plot_id, store, geometry_hash=gh)
    assert disc_direct["acquisition_mode"] == "local_scene_store_scan"
    assert disc_direct["external_satellite_download_performed"] is False
    assert len(disc_direct["scenes"]) == 1

    # 1. Offline mode (query_external_catalog=False)
    offline_res = adapter.reconcile_and_discover(
        plot_id,
        _test_polygon(),
        store,
        wl_events,
        geometry_hash=gh,
        start_date="2025-05-01",
        end_date="2025-07-01",
        query_external_catalog=False,
    )
    assert offline_res["acquisition_mode"] == "local_scene_store_scan"
    assert offline_res["external_catalogue_queried"] is False
    assert offline_res["external_catalogue_succeeded"] is False
    assert offline_res["external_satellite_download_performed"] is False
    assert offline_res["weather_refreshed"] is False
    assert [s["scene_id"] for s in offline_res["scenes"]] == ["S2A_LOCAL_20250601"]
    assert offline_res["archive_completeness"]["status_counts"][ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED] == 1
    assert offline_res["archive_completeness"]["status_counts"][ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED] == 0

    # 2. Online catalog reconciliation WITHOUT download_fn -> NEVER claims external download!
    cat_only_res = adapter.reconcile_and_discover(
        plot_id,
        _test_polygon(),
        store,
        wl_events,
        geometry_hash=gh,
        start_date="2025-05-01",
        end_date="2025-07-01",
        query_external_catalog=True,
        download_fn=None,
    )
    assert cat_only_res["acquisition_mode"] == "catalogue_reconciled_local_scan"
    assert cat_only_res["external_catalogue_queried"] is True
    assert cat_only_res["external_catalogue_succeeded"] is True
    assert cat_only_res["external_satellite_download_performed"] is False
    assert cat_only_res["archive_completeness"]["status_counts"][ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED] == 1

    # 3. Online catalog reconciliation WITH download_fn + weather refresh -> downloads remote scene & refreshes weather!
    downloaded_calls: List[str] = []

    def _mock_download(item: Mapping[str, Any], target_dir: Path) -> Path:
        sid = str(item["scene_id"])
        downloaded_calls.append(sid)
        return _write_local_scene(
            target_dir,
            scene_id=sid,
            acq_iso=str(item["acquisition_datetime"]),
            sensor=str(item["sensor"]),
        )

    wx_cache = tmp_path / "refreshed_weather.json"
    dl_res = adapter.reconcile_and_discover(
        plot_id,
        _test_polygon(),
        store,
        wl_events,
        geometry_hash=gh,
        start_date="2025-05-01",
        end_date="2025-07-01",
        query_external_catalog=True,
        download_fn=_mock_download,
        refresh_weather=True,
        weather_cache_path=wx_cache,
    )
    assert downloaded_calls == ["S2A_REMOTE_20250625"]
    assert dl_res["acquisition_mode"] == "catalogue_reconciled_with_external_download"
    assert dl_res["external_satellite_download_performed"] is True
    assert dl_res["downloaded_scene_count"] == 1
    assert dl_res["weather_refreshed"] is True
    assert wx_cache.is_file()
    assert {s["scene_id"] for s in dl_res["scenes"]} == {"S2A_LOCAL_20250601", "S2A_REMOTE_20250625"}
    # After download, missing count drops to 0 and downloaded_but_not_processed rises to 2!
    assert dl_res["archive_completeness"]["status_counts"][ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED] == 0
    assert dl_res["archive_completeness"]["status_counts"][ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED] == 2


# ===========================================================================
# 3. V4.2-E Tests: 6-Stage Structured Historical Event Lifecycle
# ===========================================================================

def test_v42e_six_stage_lifecycle_bitemporal_cutoff_and_append_only_hypothesis_revision():
    """Verify all 6 stages, weights summing to 1.0, zero post-cutoff revision leakage, and append-only revision."""
    evaluator = CausalInterventionEvaluator()

    # Dry summer weather (zero rain) with ERA5 +5d causal availability
    weather = _build_era5_weather("2026-06-20", 60, rain_days={}, tmax=31.0, et0=4.5, lag_days=5)

    # Trajectory:
    # - 2026-07-01 -> 2026-07-08: unexplained canopy_water surge (+0.09) during completely dry weather!
    # - 2026-07-15 (+7d after event): strong follow-up rebound in NDVI (+0.07), NDMI (+0.09), vigor (+0.08)
    # - 2026-07-22 (+14d after event): sustained high NDVI (+0.09), NDMI (+0.10), vigor (+0.10)
    # - 2026-08-07 (+30d after event): maintained high canopy state
    trajectory = [
        {
            "scene_id": "S2_E0",
            "source": "sentinel2",
            "acquisition_time": "2026-06-24T10:30:00Z",
            "committed_at": "2026-06-24T12:00:00Z",
            "obs_channels": {"ndvi": 0.50, "ndmi": 0.11},
            "posterior_state_means": {"vigor": 0.50, "root_zone_water": 0.25, "canopy_water": 0.26},
        },
        {
            "scene_id": "S2_E1",
            "source": "sentinel2",
            "acquisition_time": "2026-07-01T10:30:00Z",
            "committed_at": "2026-07-01T12:00:00Z",
            "obs_channels": {"ndvi": 0.49, "ndmi": 0.10},
            "posterior_state_means": {"vigor": 0.49, "root_zone_water": 0.24, "canopy_water": 0.25},
        },
        {
            "scene_id": "S2_E2_ANOM",
            "source": "sentinel2",
            "acquisition_time": "2026-07-08T10:30:00Z",
            "committed_at": "2026-07-08T12:00:00Z",
            "obs_channels": {"ndvi": 0.51, "ndmi": 0.16},
            "posterior_state_means": {"vigor": 0.51, "root_zone_water": 0.29, "canopy_water": 0.34},
        },
        {
            "scene_id": "S2_E3_P7D",
            "source": "sentinel2",
            "acquisition_time": "2026-07-15T10:30:00Z",
            "committed_at": "2026-07-15T12:00:00Z",
            "obs_channels": {"ndvi": 0.58, "ndmi": 0.25},
            "posterior_state_means": {"vigor": 0.59, "root_zone_water": 0.34, "canopy_water": 0.40},
        },
        {
            "scene_id": "S2_E4_P14D",
            "source": "sentinel2",
            "acquisition_time": "2026-07-22T10:30:00Z",
            "committed_at": "2026-07-22T12:00:00Z",
            "obs_channels": {"ndvi": 0.60, "ndmi": 0.26},
            "posterior_state_means": {"vigor": 0.61, "root_zone_water": 0.35, "canopy_water": 0.41},
        },
        {
            "scene_id": "S2_E5_P30D",
            "source": "sentinel2",
            "acquisition_time": "2026-08-07T10:30:00Z",
            "committed_at": "2026-08-07T12:00:00Z",
            "obs_channels": {"ndvi": 0.59, "ndmi": 0.24},
            "posterior_state_means": {"vigor": 0.60, "root_zone_water": 0.33, "canopy_water": 0.39},
        },
    ]

    soil = {"soil_texture": "clay_loam"}

    # --- Query 1: Early cutoff K1 = 2026-07-13T12:00:00Z (after anomaly on Jul 8 & its ERA5 lag, BEFORE +7d Jul 15) ---
    k1 = "2026-07-13T12:00:00Z"
    res_k1 = evaluator.evaluate_interventions_and_events(
        trajectory=trajectory,
        daily_weather=weather,
        management_events=[],
        valid_time_T=k1,
        knowledge_cutoff_K=k1,
        soil_context=soil,
    )

    assert res_k1["summary_counts"]["structured_event_lifecycles_count"] == len(res_k1["structured_event_lifecycles"])
    assert res_k1["summary_counts"]["transferable_learning_signals_count"] == len(res_k1["transferable_learning_signals"])
    assert len(res_k1["detected_anomalies"]) == 1

    anom_k1 = res_k1["detected_anomalies"][0]
    assert anom_k1["anomaly_type"] == "canopy_water_surge"
    lc_k1 = anom_k1["event_lifecycle"]

    # Stage 1: Physical Change
    s1 = lc_k1["stage_1_physical_change"]
    assert s1["variable_or_channel"] == "canopy_water"
    assert s1["delta"] == pytest.approx(0.09, abs=1e-6)
    assert s1["magnitude"] == pytest.approx(0.09, abs=1e-6)
    assert s1["modality"] == "hydrological"
    assert isinstance(s1["z_score"], float)
    assert s1["rate_per_day"] > 0.0

    # Stage 2: Ranked Competing Hypotheses (all 7 present, rationales present, exact sum == 1.0)
    s2_k1 = lc_k1["stage_2_competing_hypotheses"]
    assert len(s2_k1) == len(COMPETING_HYPOTHESIS_CATALOG)
    assert {h["hypothesis"] for h in s2_k1} == set(COMPETING_HYPOTHESIS_CATALOG)
    assert sum(h["prior_plausibility"] for h in s2_k1) == pytest.approx(1.0, abs=1e-6)
    assert [h["rank"] for h in s2_k1] == list(range(1, 8))
    assert all(isinstance(h["physical_rationale"], str) and len(h["physical_rationale"]) > 10 for h in s2_k1)
    assert s2_k1[0]["hypothesis"] == "irrigation_event"

    # Stage 3: Physical Context
    s3_k1 = lc_k1["stage_3_physical_context"]
    assert s3_k1["soil_texture"] == "clay_loam"
    assert s3_k1["precip_mm"] == pytest.approx(0.0)
    assert s3_k1["et0_mm"] > 0.0
    assert s3_k1["tmax_max_c"] == pytest.approx(31.0)
    assert s3_k1["pre_event_latent_state"]["vigor"] == pytest.approx(0.49)
    assert s3_k1["pre_event_latent_state"]["root_zone_water"] == pytest.approx(0.24)
    assert s3_k1["pre_event_latent_state"]["canopy_water"] == pytest.approx(0.25)

    # Stage 4: Subsequent Observations at K1 MUST all be pending_after_cutoff (ZERO future leakage!)
    s4_k1 = lc_k1["stage_4_subsequent_observations"]
    for h_key in ("+7d", "+14d", "+30d"):
        assert s4_k1["horizons"][h_key]["status"] == "pending_after_cutoff"
        assert s4_k1["horizons"][h_key]["delta_ndvi"] is None
    assert s4_k1["observed_horizons_count"] == 0
    assert s4_k1["pending_horizons_count"] == 3

    # Stage 5: No post-event revision applied at K1!
    s5_k1 = lc_k1["stage_5_hypothesis_revision"]
    assert s5_k1["rewrites_historical_knowledge"] is False
    assert s5_k1["revision_applied"] is False
    assert s5_k1["revision_log"] == []
    for h in s5_k1["revised_hypotheses"]:
        assert h["plausibility_delta"] == pytest.approx(0.0)
        assert h["support_direction"] == "unchanged"

    # Stage 6: Transferable Learning Signal
    s6_k1 = lc_k1["stage_6_transferable_learning_signals"]
    assert s6_k1["event_type"] == "canopy_water_surge"
    assert s6_k1["pre_vigor"] == pytest.approx(0.49)
    assert s6_k1["post_delta_ndvi"] is None
    assert s6_k1["post_delta_ndmi"] is None
    assert s6_k1["causal_proof_claimed"] is False

    # --- Query 2: Later cutoff K2 = 2026-07-25T00:00:00Z (+7d and +14d observed, +30d still pending!) ---
    k2 = "2026-07-25T00:00:00Z"
    res_k2 = evaluator.evaluate_interventions_and_events(
        trajectory=trajectory,
        daily_weather=weather,
        management_events=[],
        valid_time_T=k2,
        knowledge_cutoff_K=k2,
        soil_context=soil,
    )

    # Locate the same Jul-8 canopy_water_surge event
    anom_k2 = next(a for a in res_k2["detected_anomalies"] if a["detected_at"] == anom_k1["detected_at"])
    lc_k2 = anom_k2["event_lifecycle"]

    # Historical Stage 2 priors MUST remain identical to K1 (never rewritten!)
    assert lc_k2["stage_2_competing_hypotheses"] == s2_k1
    assert lc_k2["stage_5_hypothesis_revision"]["prior_hypotheses"] == s2_k1

    # Stage 4: +7d & +14d observed, +30d STILL pending_after_cutoff!
    s4_k2 = lc_k2["stage_4_subsequent_observations"]
    assert s4_k2["horizons"]["+7d"]["status"] == "observed"
    assert s4_k2["horizons"]["+14d"]["status"] == "observed"
    assert s4_k2["horizons"]["+30d"]["status"] == "pending_after_cutoff"
    assert s4_k2["horizons"]["+7d"]["delta_ndvi"] == pytest.approx(0.07, abs=1e-5)
    assert s4_k2["horizons"]["+14d"]["delta_ndmi"] == pytest.approx(0.10, abs=1e-5)

    # Stage 5: Append-only revision_log records +7d and +14d revisions & strengthens irrigation_event!
    s5_k2 = lc_k2["stage_5_hypothesis_revision"]
    assert s5_k2["rewrites_historical_knowledge"] is False
    assert s5_k2["revision_applied"] is True
    assert s5_k2["as_of_cutoff"] == "2026-07-25T00:00:00+00:00"
    assert len(s5_k2["revision_log"]) == 2
    assert [e["horizon_key"] for e in s5_k2["revision_log"]] == ["+7d", "+14d"]
    assert all(e["rewrites_historical_knowledge"] is False for e in s5_k2["revision_log"])
    assert sum(h["revised_plausibility"] for h in s5_k2["revised_hypotheses"]) == pytest.approx(1.0, abs=1e-6)

    irr_rev = next(h for h in s5_k2["revised_hypotheses"] if h["hypothesis"] == "irrigation_event")
    rain_rev = next(h for h in s5_k2["revised_hypotheses"] if h["hypothesis"] == "rainfall_pulse")
    assert irr_rev["revised_plausibility"] > irr_rev["prior_plausibility"]
    assert irr_rev["support_direction"] == "gained"
    assert rain_rev["revised_plausibility"] < rain_rev["prior_plausibility"]
    assert rain_rev["support_direction"] == "lost"

    # Stage 6: Populated post-event deltas, causal_proof_claimed strictly False
    s6_k2 = lc_k2["stage_6_transferable_learning_signals"]
    assert s6_k2["top_hypothesis"] == "irrigation_event"
    assert s6_k2["revised_confidence"] == pytest.approx(irr_rev["revised_plausibility"])
    assert s6_k2["post_delta_ndvi"] == pytest.approx(0.09, abs=1e-5)
    assert s6_k2["post_delta_ndmi"] == pytest.approx(0.10, abs=1e-5)
    assert s6_k2["causal_proof_claimed"] is False

    # Re-querying at K1 still returns identical untouched early snapshot (non-mutation / bitemporal invariance)
    res_k1_repeat = evaluator.evaluate_interventions_and_events(
        trajectory=trajectory,
        daily_weather=weather,
        management_events=[],
        valid_time_T=k1,
        knowledge_cutoff_K=k1,
        soil_context=soil,
    )
    assert res_k1_repeat["detected_anomalies"][0]["event_lifecycle"] == lc_k1


def test_v42e_evaluated_intervention_lifecycle_and_v4_p1_05_invariants_preserved():
    """Verify evaluated interventions also get 6-stage lifecycle and V4-P1-05 fail-closed invariants hold."""
    evaluator = CausalInterventionEvaluator()
    weather = _build_era5_weather("2026-06-25", 45, rain_days={}, tmax=29.0, et0=4.0, lag_days=1)
    trajectory = [
        {
            "scene_id": "S2_I1",
            "source": "sentinel2",
            "acquisition_time": "2026-07-02T10:30:00Z",
            "committed_at": "2026-07-02T12:00:00Z",
            "obs_channels": {"ndvi": 0.50, "ndmi": 0.12},
            "posterior_state_means": {"vigor": 0.51, "root_zone_water": 0.26, "canopy_water": 0.28},
        },
        {
            "scene_id": "S2_I2",
            "source": "sentinel2",
            "acquisition_time": "2026-07-09T10:30:00Z",
            "committed_at": "2026-07-09T12:00:00Z",
            "obs_channels": {"ndvi": 0.49, "ndmi": 0.11},
            "posterior_state_means": {"vigor": 0.50, "root_zone_water": 0.24, "canopy_water": 0.27},
        },
        {
            "scene_id": "S2_I3",
            "source": "sentinel2",
            "acquisition_time": "2026-07-17T10:30:00Z",
            "committed_at": "2026-07-17T12:00:00Z",
            "obs_channels": {"ndvi": 0.57, "ndmi": 0.21},
            "posterior_state_means": {"vigor": 0.58, "root_zone_water": 0.33, "canopy_water": 0.37},
        },
    ]
    mgmt = [
        {
            "event_id": "irr_confirmed_01",
            "type": "irrigation",
            "status": "applied",
            "timestamp": "2026-07-10T06:00:00Z",
            "known_from": "2026-07-10T07:00:00Z",
            "amount_mm": 25.0,
        },
        # Unconfirmed missing status -> MUST NOT default to applied!
        {
            "event_id": "irr_missing_status",
            "type": "irrigation",
            "timestamp": "2026-07-11T06:00:00Z",
            "known_from": "2026-07-11T07:00:00Z",
        },
        # Missing knowledge timestamp -> MUST be excluded under strict_bitemporal=True!
        {
            "event_id": "irr_no_k_ts",
            "type": "irrigation",
            "status": "applied",
            "timestamp": "2026-07-11T08:00:00Z",
        },
    ]

    res = evaluator.evaluate_interventions_and_events(
        trajectory=trajectory,
        daily_weather=weather,
        management_events=mgmt,
        valid_time_T="2026-07-22T00:00:00Z",
        knowledge_cutoff_K="2026-07-22T00:00:00Z",
        soil_context={"soil_texture": "sandy_loam"},
        # Bare is_randomized_control_trial=True MUST still be rejected!
        control_plot_data={"is_randomized_control_trial": True},
        strict_bitemporal=True,
    )

    assert len(res["evaluated_interventions"]) == 1
    assert len(res["unconfirmed_or_inferred_events"]) == 1
    assert res["unconfirmed_or_inferred_events"][0]["event_id"] == "irr_missing_status"
    assert any(
        e.get("event_id") == "irr_no_k_ts" and e.get("reason") == "missing_knowledge_timestamp"
        for e in res["excluded_bitemporal_events"]
    )

    ev = res["evaluated_interventions"][0]
    assert "unverified_rct_flag_rejected" in ev["confounders_detected"]
    assert ev["causal_proof_claimed"] is False

    lc = ev["event_lifecycle"]
    assert lc["event_category"] == "confirmed_intervention"
    assert sum(h["prior_plausibility"] for h in lc["stage_2_competing_hypotheses"]) == pytest.approx(1.0, abs=1e-6)
    assert lc["stage_3_physical_context"]["soil_texture"] == "sandy_loam"
    assert lc["stage_4_subsequent_observations"]["horizons"]["+7d"]["status"] == "observed"
    assert lc["stage_4_subsequent_observations"]["horizons"]["+14d"]["status"] == "pending_after_cutoff"
    assert lc["stage_4_subsequent_observations"]["horizons"]["+30d"]["status"] == "pending_after_cutoff"
    assert lc["stage_5_hypothesis_revision"]["revision_applied"] is True
    assert lc["stage_6_transferable_learning_signals"]["causal_proof_claimed"] is False
    assert res["summary_counts"]["structured_event_lifecycles_count"] >= 1
    assert res["summary_counts"]["transferable_learning_signals_count"] >= 1


# ===========================================================================
# 4. V4.3 Tests: Truncated Catalogue Safety, Exhaustive Partitioned Manifests,
#    & Weather-Enabled External Acquisition Adapter (V42-P1-01 / V42-P1-02)
# ===========================================================================

def test_v43_p1_01_truncated_catalog_never_claims_unavailable_from_provider_and_partitioned_search_completes(tmp_path: Path):
    """V42-P1-01: Truncated catalog marks unexamined gaps unknown_availability; partitioned search bisects to completion."""
    gh = "gh_v43_trunc"
    # Synthetic archive across 2020-01-01..2021-12-31:
    # - 2020 has 6 scenes spread across Q1..Q3 (so full-year query with page_limit=1 & max_pages=3 TRUNCATES!)
    # - 2021 has 0 scenes in Q1-Q2 (genuine provider absence) and 2 scenes in Q4
    synthetic_archive = [
        {"id": "S2A_20200110", "collection": "sentinel-2-l2a", "dt": "2020-01-10T10:30:00Z"},
        {"id": "S1A_20200215", "collection": "sentinel-1-grd", "dt": "2020-02-15T06:00:00Z"},
        {"id": "S2A_20200320", "collection": "sentinel-2-l2a", "dt": "2020-03-20T10:30:00Z"},
        {"id": "S2A_20200505", "collection": "sentinel-2-l2a", "dt": "2020-05-05T10:30:00Z"},
        {"id": "S1A_20200712", "collection": "sentinel-1-grd", "dt": "2020-07-12T06:00:00Z"},
        {"id": "S2A_20200918", "collection": "sentinel-2-l2a", "dt": "2020-09-18T10:30:00Z"},
        {"id": "S2A_20211015", "collection": "sentinel-2-l2a", "dt": "2021-10-15T10:30:00Z"},
        {"id": "S1A_20211120", "collection": "sentinel-1-grd", "dt": "2021-11-20T06:00:00Z"},
    ]

    def _mock_stac_post(url: str, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        dt_range = str(payload["datetime"])
        lo_str, hi_str = dt_range.split("/", 1)
        lo_d = lo_str[:10]
        hi_d = hi_str[:10]
        limit = int(payload.get("limit") or 1)
        page = int(payload.get("page") or 1)

        matched = [it for it in synthetic_archive if lo_d <= it["dt"][:10] <= hi_d]
        start_idx = (page - 1) * limit
        page_items = matched[start_idx : start_idx + limit]
        has_more = (start_idx + limit) < len(matched)

        features = [
            {
                "id": it["id"],
                "collection": it["collection"],
                "properties": {
                    "datetime": it["dt"],
                    "productIdentifier": f"{it['id']}.SAFE",
                },
            }
            for it in page_items
        ]
        links = (
            [{"rel": "next", "href": f"{url}?page={page + 1}", "body": {"page": page + 1}, "merge": True}]
            if has_more
            else []
        )
        return {"type": "FeatureCollection", "features": features, "links": links}

    # Case A: Single unpartitioned search capped at max_pages=3, page_limit=1 -> TRUNCATES after 3 items!
    client = CopernicusCDSECatalogueClient(http_post_fn=_mock_stac_post, max_pages=3, page_limit=1)
    trunc_res = client.search_plot_archive(
        _test_polygon(),
        start_date="2020-01-01",
        end_date="2021-12-31",
        max_pages=3,
        page_limit=1,
    )
    assert trunc_res["query_succeeded"] is True
    assert trunc_res["truncated_by_max_pages"] is True
    assert len(trunc_res["items"]) == 3  # Only got Jan/Feb/Mar 2020; rest unexamined!

    # Worldline has anchors at 2020-01-10 and 2021-12-20; retrieved Feb/Mar scenes confirm backlog in early gap,
    # while unexamined 2021 gap (between 2020-09-18 anchor and 2021-12-20 anchor) has 0 retrieved items!
    wl_events = [
        _wl_obs_event("S2A_20200110", "2020-01-10T10:30:00Z", geometry_hash=gh),
        _wl_obs_event("S2A_20200918", "2020-09-18T10:30:00Z", geometry_hash=gh),
        _wl_obs_event("S2A_20211220", "2021-12-20T10:30:00Z", geometry_hash=gh),
    ]
    rep_trunc = reconcile_historical_archive_completeness(
        plot_id="plot_trunc",
        geometry_hash=gh,
        worldline_events=wl_events,
        provider_catalog_result=trunc_res,
        target_start_date="2020-01-01",
        target_end_date="2021-12-31",
        gap_threshold_days=20,
    )
    assert rep_trunc["catalog_truncated"] is True
    assert rep_trunc["pagination_complete"] is False
    # Truncated catalog MUST NEVER claim unavailable_from_provider!
    assert rep_trunc["status_counts"][ARCHIVE_STATUS_UNAVAILABLE_FROM_PROVIDER] == 0
    assert rep_trunc["status_counts"][ARCHIVE_STATUS_UNKNOWN_AVAILABILITY] >= 1
    gap_map_trunc = {(g["gap_start_date"], g["gap_end_date"]): g for g in rep_trunc["gap_diagnostics"]}
    # First gap has retrieved catalog items -> acquisition_backlog
    assert gap_map_trunc[("2020-01-10", "2020-09-18")]["classification"] == GAP_CLASS_ACQUISITION_BACKLOG
    # Second gap has 0 retrieved items under truncated search -> MUST be unknown_availability with catalog_truncated=True!
    assert gap_map_trunc[("2020-09-18", "2021-12-20")]["classification"] == GAP_CLASS_UNKNOWN_AVAILABILITY
    assert gap_map_trunc[("2020-09-18", "2021-12-20")]["archive_status"] == ARCHIVE_STATUS_UNKNOWN_AVAILABILITY
    assert gap_map_trunc[("2020-09-18", "2021-12-20")]["catalog_truncated"] is True
    assert gap_map_trunc[("2020-09-18", "2021-12-20")]["provider_catalog_verified"] is False

    # Case B: Exhaustive partitioned search automatically bisects truncated 2020 partition until pagination_complete=True!
    manifest = client.search_plot_archive_exhaustive_partitioned(
        _test_polygon(),
        start_date="2020-01-01",
        end_date="2021-12-31",
        partition_days=365,
        min_subdivision_days=30,
        max_pages_per_partition=2,
        page_limit=1,
    )
    assert manifest["queried"] is True
    assert manifest["query_succeeded"] is True
    assert manifest["truncated_by_max_pages"] is False
    assert manifest["pagination_complete"] is True
    assert manifest["incomplete_windows"] == []
    assert len(manifest["verified_covered_windows"]) >= 3  # 2020 had to be bisected!
    assert manifest["unique_item_count"] == len(synthetic_archive)
    assert len(manifest["items"]) == len(synthetic_archive)
    assert manifest["by_sensor_by_year"]["2020"]["sentinel2"] == 4
    assert manifest["by_sensor_by_year"]["2020"]["sentinel1"] == 2
    assert manifest["by_sensor_by_year"]["2021"]["sentinel2"] == 1
    assert manifest["by_sensor_by_year"]["2021"]["sentinel1"] == 1
    assert isinstance(manifest["manifest_sha256"], str) and len(manifest["manifest_sha256"]) == 64

    # Persist and reload manifest atomically
    manifest_path = tmp_path / "manifests" / "plot_trunc_manifest.json"
    saved_path = save_catalogue_manifest(manifest_path, manifest)
    assert saved_path == manifest_path and manifest_path.is_file()
    reloaded = load_catalogue_manifest(manifest_path)
    assert reloaded == manifest

    # Reconcile using complete partitioned manifest:
    # Gap 2020-09-18 -> 2021-09-01 is truly empty across verified_covered_windows -> unavailable_from_provider!
    wl_with_empty_2021 = [
        _wl_obs_event("S2A_20200110", "2020-01-10T10:30:00Z", geometry_hash=gh),
        _wl_obs_event("S2A_20200918", "2020-09-18T10:30:00Z", geometry_hash=gh),
        _wl_obs_event("S2A_20210901", "2021-09-01T10:30:00Z", geometry_hash=gh),
        _wl_obs_event("S2A_20211220", "2021-12-20T10:30:00Z", geometry_hash=gh),
    ]
    rep_complete = reconcile_historical_archive_completeness(
        plot_id="plot_trunc",
        geometry_hash=gh,
        worldline_events=wl_with_empty_2021,
        provider_catalog_result=reloaded,
        target_start_date="2020-01-01",
        target_end_date="2021-12-31",
        gap_threshold_days=20,
    )
    assert rep_complete["catalog_truncated"] is False
    assert rep_complete["pagination_complete"] is True
    assert rep_complete["status_counts"][ARCHIVE_STATUS_UNAVAILABLE_FROM_PROVIDER] == 1
    assert rep_complete["status_counts"][ARCHIVE_STATUS_UNKNOWN_AVAILABILITY] == 0
    gap_map_ok = {(g["gap_start_date"], g["gap_end_date"]): g for g in rep_complete["gap_diagnostics"]}
    assert gap_map_ok[("2020-09-18", "2021-09-01")]["classification"] == GAP_CLASS_UNAVAILABLE_FROM_PROVIDER
    assert gap_map_ok[("2020-09-18", "2021-09-01")]["provider_catalog_verified"] is True
    assert gap_map_ok[("2021-09-01", "2021-12-20")]["classification"] == GAP_CLASS_ACQUISITION_BACKLOG
    assert rep_complete["by_sensor_by_year"]["2020"]["sentinel2"]["assimilated"] == 2
    assert rep_complete["by_sensor_by_year"]["2020"]["sentinel2"]["provider_backlog"] == 2
    assert rep_complete["by_sensor_by_year"]["2020"]["sentinel1"]["provider_backlog"] == 2


def test_v43_p1_02_external_acquisition_adapter_refreshes_weather_when_enabled(tmp_path: Path):
    """V42-P1-02: acquire_uncommitted_scenes refreshes Open-Meteo ERA5 with +5d available_at and degrades gracefully on error."""
    plot_id = "plot_wx_adapt"
    gh = "gh_wx_adapt"
    store = _DummySceneStore(tmp_path / "scenes" / plot_id)
    _write_local_scene(Path(store.base_dir), scene_id="S2A_LOCAL_WX_1", acq_iso="2026-06-10T10:30:00Z")

    def _mock_stac(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "features": [
                {
                    "id": "S2A_LOCAL_WX_1",
                    "collection": "sentinel-2-l2a",
                    "properties": {"datetime": "2026-06-10T10:30:00Z", "eo:cloud_cover": 2.0},
                }
            ],
            "links": [],
        }

    def _mock_era5(url: str, params: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "daily": {
                "time": ["2026-06-01", "2026-06-05"],
                "temperature_2m_max": [30.0, 32.5],
                "temperature_2m_min": [17.0, 19.0],
                "precipitation_sum": [0.0, 6.5],
                "et0_fao_evapotranspiration": [4.4, 4.9],
            }
        }

    wx_cache = tmp_path / "weather" / "era5_cache.json"
    adapter = SatelliteCatalogueAcquisitionAdapter(
        catalogue_client=CopernicusCDSECatalogueClient(http_post_fn=_mock_stac),
        weather_client=OpenMeteoERA5RefreshClient(http_get_fn=_mock_era5),
        default_polygon_geojson=_test_polygon(),
        query_external_catalog=True,
        start_date="2026-06-01",
        end_date="2026-06-15",
        default_refresh_weather=True,
        weather_cache_path=wx_cache,
    )

    out = adapter.acquire_uncommitted_scenes(
        plot_id=plot_id,
        tenant_id="t_wx",
        geometry_hash=gh,
        scene_store=store,
        committed_keys=set(),
    )
    assert out["external_catalogue_queried"] is True
    assert out["external_catalogue_succeeded"] is True
    assert out["weather_refreshed"] is True
    assert out["weather_refresh_error"] is None
    assert len(out["scenes"]) == 1
    assert wx_cache.is_file()
    saved_wx = json.loads(wx_cache.read_text(encoding="utf-8"))
    # Strict +5d ERA5 causal available_at stamping verified!
    assert saved_wx["daily_weather"]["2026-06-01"]["available_at"] == "2026-06-06T00:00:00Z"
    assert saved_wx["daily_weather"]["2026-06-05"]["available_at"] == "2026-06-10T00:00:00Z"

    # Graceful error handling: weather API failure MUST NOT fail scene discovery!
    def _failing_era5(url: str, params: Dict[str, Any]) -> Dict[str, Any]:
        raise RuntimeError("open_meteo_timeout")

    err_adapter = SatelliteCatalogueAcquisitionAdapter(
        catalogue_client=CopernicusCDSECatalogueClient(http_post_fn=_mock_stac),
        weather_client=OpenMeteoERA5RefreshClient(http_get_fn=_failing_era5),
        default_polygon_geojson=_test_polygon(),
        query_external_catalog=True,
        start_date="2026-06-01",
        end_date="2026-06-15",
        default_refresh_weather=True,
        weather_cache_path=tmp_path / "weather" / "should_not_exist.json",
    )
    err_out = err_adapter.acquire_uncommitted_scenes(
        plot_id=plot_id,
        tenant_id="t_wx",
        geometry_hash=gh,
        scene_store=store,
        committed_keys=set(),
    )
    assert err_out["external_catalogue_succeeded"] is True
    assert len(err_out["scenes"]) == 1
    assert err_out["weather_refreshed"] is False
    assert "open_meteo_timeout" in str(err_out["weather_refresh_error"])


# ===========================================================================
# 5. V4.4 Tests: ContentAddressedObservationStore, PersistentAcquisitionQueue,
#    CDSEProcessBandDownloader, & Production Wiring (V4.4-B / V4.4-C / V43-P1-01)
# ===========================================================================

def _build_mock_cdse_tar_bytes(
    *,
    sensor: str,
    provider_product_id: str,
    width: int = 12,
    height: int = 12,
    exact_binding: bool = True,
) -> bytes:
    import io
    import tarfile
    import tifffile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        if sensor == "S2":
            band_arrays = {
                "B02.tif": np.full((height, width), 0.05, dtype=np.float32),
                "B03.tif": np.full((height, width), 0.07, dtype=np.float32),
                "B04.tif": np.full((height, width), 0.08, dtype=np.float32),
                "B05.tif": np.full((height, width), 0.12, dtype=np.float32),
                "B08.tif": np.full((height, width), 0.42, dtype=np.float32),
                "B11.tif": np.full((height, width), 0.18, dtype=np.float32),
                "B12.tif": np.full((height, width), 0.11, dtype=np.float32),
                "SCL.tif": np.full((height, width), 4, dtype=np.uint8),
                "dataMask.tif": np.ones((height, width), dtype=np.uint8),
            }
            id_key = "sentinel2ProductId"
        else:
            band_arrays = {
                "VV.tif": np.full((height, width), 0.14, dtype=np.float32),
                "VH.tif": np.full((height, width), 0.03, dtype=np.float32),
                "dataMask.tif": np.ones((height, width), dtype=np.uint8),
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


def test_v44c_observation_store_global_deduplication_and_fail_closed_quota(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """V4.4-C: Global deduplication across plots (old/cmara), non-mutation of existing .SAFE, checksum & quota guards."""
    import shutil
    from collections import namedtuple
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer05_asmae.history.physical_observation_store import (
        ContentAddressedObservationStore,
        ContentIntegrityError,
        StorageQuotaExceededError,
    )

    store_root = tmp_path / "obs_store"
    obs_store = ContentAddressedObservationStore(
        store_root,
        max_storage_bytes=5_000_000,
        min_free_disk_gb=0.0,
    )

    pid = "S2A_MSIL2A_20150704T103026_N0204_R108_T31SDA.SAFE"
    bands = {
        "B04": np.full((8, 8), 0.08, dtype=np.float32),
        "B08": np.full((8, 8), 0.40, dtype=np.float32),
        "SCL": np.full((8, 8), 4, dtype=np.uint8),
        "DATAMASK": np.ones((8, 8), dtype=np.uint8),
    }
    meta = {
        "scene_id": "S2A_MSIL2A_20150704T103026_N0204_R108_T31SDA",
        "sensor": "S2",
        "source": "sentinel2",
        "acquisition_datetime": "2015-07-04T10:30:26Z",
        "crs": "EPSG:4326",
        "transform": [2.655, 0.0001, 0.0, 36.512, 0.0, -0.0001],
        "width": 8,
        "height": 8,
        "source_reality": "real_raster",
        "cloud_score": 0.0,
        "valid_pixel_fraction": 1.0,
        "quality_score": 1.0,
    }

    assert obs_store.has_product("S2", pid) is False
    put1 = obs_store.put_product(
        sensor="sentinel2",
        provider_product_id=pid,
        bands=bands,
        metadata=meta,
        qa_valid_fraction=1.0,
        exact_product_binding=True,
    )
    assert put1["deduplicated_hit"] is False
    assert obs_store.has_product("S2", pid) is True

    # Second put for overlapping plot hits global dedup without duplicating blob bytes
    put2 = obs_store.put_product(
        sensor="S2",
        provider_product_id=pid,
        bands=bands,
        metadata=meta,
    )
    assert put2["deduplicated_hit"] is True
    assert put2["content_sha256"] == put1["content_sha256"]
    assert put2["blob_dir"] == put1["blob_dir"]

    # Materialize for two distinct plots: old & cmara
    old_dir = tmp_path / "scenes" / "old"
    cmara_dir = tmp_path / "scenes" / "cmara"
    mat_old = obs_store.materialize_for_plot("old", "gh_old", "S2", pid, old_dir)
    mat_cmara = obs_store.materialize_for_plot("cmara", "gh_cmara", "S2", pid, cmara_dir)
    assert mat_old.name == pid
    assert mat_cmara.name == pid
    assert (mat_old / "B04.npz").is_file()
    assert (mat_cmara / "B08.npz").is_file()
    assert (mat_old / "metadata.json").is_file()

    # Compatible with RasterStore.load_band
    rs = RasterStore()
    arr_loaded = rs.load_band(str(mat_cmara / "B08.npz"))
    assert np.allclose(arr_loaded, 0.40)

    # Never mutate existing <id>.SAFE directory if already present
    sentinel_file = mat_old / "do_not_touch.txt"
    sentinel_file.write_text("preserved", encoding="utf-8")
    meta_mtime_before = (mat_old / "metadata.json").stat().st_mtime_ns
    obs_store.materialize_for_plot("old", "gh_old", "S2", pid, old_dir)
    assert sentinel_file.read_text(encoding="utf-8") == "preserved"
    assert (mat_old / "metadata.json").stat().st_mtime_ns == meta_mtime_before

    summary = obs_store.summary()
    assert summary["unique_stored_products"] == 1
    assert summary["plot_projections_count"] == 2
    assert summary["deduplication_ratio"] == pytest.approx(2.0)

    # Quota exceeded fail-closed check
    tiny_store = ContentAddressedObservationStore(
        tmp_path / "tiny_store",
        max_storage_bytes=100,
        min_free_disk_gb=0.0,
    )
    with pytest.raises(StorageQuotaExceededError):
        tiny_store.put_product(
            sensor="S2",
            provider_product_id="S2A_TOO_BIG",
            bands=bands,
            metadata=meta,
        )

    # Low free disk space fail-closed check
    DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: DiskUsage(10_000_000_000, 9_500_000_000, 500_000_000))
    low_disk_store = ContentAddressedObservationStore(
        tmp_path / "low_disk_store",
        max_storage_bytes=500_000_000,
        min_free_disk_gb=1.5,
    )
    with pytest.raises(StorageQuotaExceededError):
        low_disk_store.check_quota(1)

    # Tampered blob fails checksum verification with ContentIntegrityError
    monkeypatch.undo()
    (Path(put1["blob_dir"]) / "B04.npz").write_bytes(b"corrupted-npz-bytes")
    with pytest.raises(ContentIntegrityError):
        obs_store.materialize_for_plot("old", "gh_old_2", "S2", pid, tmp_path / "scenes" / "old2")


def test_v44b_persistent_acquisition_queue_priority_dedup_quality_and_retry(tmp_path: Path):
    """V4.4-B: Persistent SQLite WAL queue priority, quality rejection, idempotency, claim, and retries."""
    from services.agribrain.layer05_asmae.history.acquisition_queue import (
        PersistentAcquisitionQueue,
        STATUS_ADMITTED,
        STATUS_DOWNLOADED,
        STATUS_FAILED_RETRYABLE,
        STATUS_FAILED_TERMINAL,
        STATUS_IN_PROGRESS,
        STATUS_PENDING,
        STATUS_REJECTED_QUALITY,
        STATUS_SKIPPED_ALREADY_LOCAL,
    )

    queue = PersistentAcquisitionQueue(tmp_path / "acquisition_queue.sqlite3")
    manifest = {
        "manifest_sha256": "abc123manifest",
        "items": [
            {
                "scene_id": "S2A_20250601",
                "provider_product_id": "S2A_20250601.SAFE",
                "sensor": "sentinel2",
                "acquisition_datetime": "2025-06-01T10:30:00Z",
                "cloud_cover": 5.0,
            },
            {
                "scene_id": "S2A_20150704",
                "provider_product_id": "S2A_20150704.SAFE",
                "sensor": "sentinel2",
                "acquisition_datetime": "2015-07-04T10:30:00Z",
                "cloud_cover": 10.0,
            },
            {
                "scene_id": "S2A_20160815_CLOUDY",
                "provider_product_id": "S2A_20160815_CLOUDY.SAFE",
                "sensor": "sentinel2",
                "acquisition_datetime": "2016-08-15T10:30:00Z",
                "cloud_cover": 82.0,
            },
            {
                "scene_id": "S1A_20160301_LOCAL",
                "provider_product_id": "S1A_20160301_LOCAL.SAFE",
                "sensor": "sentinel1",
                "acquisition_datetime": "2016-03-01T06:00:00Z",
            },
        ],
    }

    enq_old = queue.enqueue_from_manifest(
        "old",
        "gh_old",
        manifest,
        local_scene_ids=("S1A_20160301_LOCAL",),
        max_s2_cloud_cover=35.0,
        max_attempts=2,
    )
    assert enq_old["enqueued_count"] == 2
    assert enq_old["skipped_already_local_count"] == 1
    assert enq_old["rejected_quality_count"] == 1
    assert enq_old["total_plot_entries"] == 4
    assert enq_old["unique_products_across_queue"] == 4
    assert enq_old["dedup_shared_count"] == 0

    # Overlapping manifest for second plot ("cmara") -> shared product metrics reported
    enq_cmara = queue.enqueue_from_manifest("cmara", "gh_cmara", manifest, max_s2_cloud_cover=35.0)
    assert enq_cmara["total_plot_entries"] == 8
    assert enq_cmara["unique_products_across_queue"] == 4
    assert enq_cmara["dedup_shared_count"] == 4

    # Claim batch for "old": 2015 historical item must be claimed BEFORE 2025 item
    batch1 = queue.claim_next_batch("old", limit=1)
    assert len(batch1) == 1
    assert batch1[0]["provider_product_id"] == "S2A_20150704.SAFE"
    assert batch1[0]["status"] == STATUS_IN_PROGRESS
    assert batch1[0]["attempts"] == 1

    # Requeue stale IN_PROGRESS check (fresh won't requeue; max_age_seconds=0 will)
    assert queue.requeue_stale_in_progress(max_age_seconds=3600.0) == 0
    assert queue.requeue_stale_in_progress(max_age_seconds=0.0) == 1

    # Re-claim, mark downloaded, then mark admitted; verify re-enqueue never clobbers ADMITTED!
    batch_re = queue.claim_next_batch("old", limit=1)
    assert batch_re[0]["provider_product_id"] == "S2A_20150704.SAFE"
    assert batch_re[0]["attempts"] == 2
    queue.mark_downloaded(batch_re[0]["job_id"], bytes_downloaded=1234, content_sha256="deadbeef")
    assert queue.get_job(batch_re[0]["job_id"])["status"] == STATUS_DOWNLOADED
    queue.mark_admitted(batch_re[0]["job_id"])
    assert queue.get_job(batch_re[0]["job_id"])["status"] == STATUS_ADMITTED

    enq_repeat = queue.enqueue_from_manifest("old", "gh_old", manifest, local_scene_ids=("S1A_20160301_LOCAL",))
    assert enq_repeat["already_present_count"] == 4
    assert queue.get_job(batch_re[0]["job_id"])["status"] == STATUS_ADMITTED

    # Retry exhaustion -> FAILED_RETRYABLE then FAILED_TERMINAL
    batch2 = queue.claim_next_batch("old", limit=1)
    assert batch2[0]["provider_product_id"] == "S2A_20250601.SAFE"
    st1 = queue.mark_failed(batch2[0]["job_id"], "429 rate limit", retryable=True)
    assert st1 == STATUS_FAILED_RETRYABLE
    batch2_retry = queue.claim_next_batch("old", limit=1)
    assert len(batch2_retry) == 1
    st2 = queue.mark_failed(batch2_retry[0]["job_id"], "429 rate limit again", retryable=True)
    assert st2 == STATUS_FAILED_TERMINAL
    assert queue.claim_next_batch("old", limit=5) == []

    summary_old = queue.get_queue_summary(plot_id="old")
    assert summary_old["status_counts"][STATUS_ADMITTED] == 1
    assert summary_old["status_counts"][STATUS_FAILED_TERMINAL] == 1
    assert summary_old["status_counts"][STATUS_SKIPPED_ALREADY_LOCAL] == 1
    assert summary_old["status_counts"][STATUS_REJECTED_QUALITY] == 1
    assert summary_old["status_counts"][STATUS_PENDING] == 0
    assert "sentinel2" in summary_old["by_sensor"]
    assert "2015" in summary_old["by_year"]
    assert summary_old["dedup_shared_count"] == 4


def test_v44b_cdse_process_band_downloader_dedup_binding_and_admission_compat(tmp_path: Path):
    """V4.4-B: CDSEProcessBandDownloader decodes TAR, verifies binding, deduplicates across plots, & passes admission checks."""
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer05_asmae.history.acquisition_queue import (
        CDSEProcessBandDownloader,
        RetryableDownloadError,
    )
    from services.agribrain.layer05_asmae.history.physical_observation_store import (
        ContentAddressedObservationStore,
    )
    from services.agribrain.layer05_asmae.history.prospective_forecast_ledger import (
        load_and_hash_scene_rasters_atomic,
    )
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        _resolve_authoritative_scene_metadata,
    )

    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_store",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
    )
    http_calls: List[Dict[str, Any]] = []

    class _MockResponse:
        def __init__(self, status_code: int, content: bytes) -> None:
            self.status_code = status_code
            self.content = content
            self.headers = {"x-request-id": "req-v44-test"}

    def _mock_post(url: str, *, json: Dict[str, Any], headers: Dict[str, Any], timeout: float):
        http_calls.append({"url": url, "payload": json, "headers": headers})
        data_cfg = json["input"]["data"][0]
        sensor = "S2" if data_cfg["type"] == "sentinel-2-l2a" else "S1"
        pid = (
            "S2A_MSIL2A_20150704T103026_N0204_R108_T31SDA"
            if sensor == "S2"
            else "S1A_IW_GRDH_1SDV_20150712T060100"
        )
        return _MockResponse(200, _build_mock_cdse_tar_bytes(sensor=sensor, provider_product_id=pid))

    downloader = CDSEProcessBandDownloader(
        obs_store,
        token_fn=lambda: "mock-oauth-token",
        http_post_fn=_mock_post,
    )

    s2_item = {
        "scene_id": "S2A_MSIL2A_20150704T103026_N0204_R108_T31SDA",
        "provider_product_id": "S2A_MSIL2A_20150704T103026_N0204_R108_T31SDA",
        "sensor": "sentinel2",
        "acquisition_datetime": "2015-07-04T10:30:26Z",
        "cloud_cover": 0.0,
    }
    old_root = tmp_path / "scenes" / "old"
    dl_old = downloader.download_item(
        s2_item,
        old_root,
        polygon_geojson=_test_polygon(),
        plot_id="old",
        geometry_hash="gh_old",
    )
    assert dl_old["deduplicated_hit"] is False
    assert dl_old["http_request_performed"] is True
    assert dl_old["exact_product_binding"] is True
    assert len(http_calls) == 1

    mat_path = Path(dl_old["materialized_dir"])
    meta = json.loads((mat_path / "metadata.json").read_text(encoding="utf-8"))
    assert meta["native_evidence_status"] in {"CAPTURED_UNQUALIFIED", "UNATTESTED"}
    assert isinstance(meta["content_hash"], str) and len(meta["content_hash"]) == 64
    assert isinstance(meta["provider_response_hash"], str) and len(meta["provider_response_hash"]) == 64
    assert meta["binding_proof"]["exact_match"] is True

    # Verify SceneProductStore compatibility with canonical admission hashing & metadata validation
    class _StoreProxy:
        def __init__(self, base: Path) -> None:
            self.base_dir = str(base)
            self.raster_store = RasterStore()

    proxy = _StoreProxy(old_root)
    computed_hash, safe_dir, loaded_bands = load_and_hash_scene_rasters_atomic(
        proxy,
        "old",
        {"scene_id": s2_item["scene_id"], "provider_product_id": s2_item["provider_product_id"]},
    )
    assert computed_hash.startswith("sha256:")
    auth_meta = _resolve_authoritative_scene_metadata(
        safe_dir,
        proxy,
        {"scene_id": s2_item["scene_id"]},
        preloaded_bands=loaded_bands,
    )
    assert auth_meta["authoritative_metadata_verified"] is True
    assert auth_meta["source"] == "sentinel2"

    # Second plot ("cmara") downloads same product -> deduplicated_hit=True, ZERO extra HTTP calls!
    cmara_root = tmp_path / "scenes" / "cmara"
    dl_cmara = downloader.download_item(
        s2_item,
        cmara_root,
        polygon_geojson=_test_polygon(),
        plot_id="cmara",
        geometry_hash="gh_cmara",
    )
    assert dl_cmara["deduplicated_hit"] is True
    assert dl_cmara["http_request_performed"] is False
    assert len(http_calls) == 1
    assert (Path(dl_cmara["materialized_dir"]) / "B04.npz").is_file()

    # S1 download verification
    s1_item = {
        "scene_id": "S1A_IW_GRDH_1SDV_20150712T060100",
        "provider_product_id": "S1A_IW_GRDH_1SDV_20150712T060100",
        "sensor": "sentinel1",
        "acquisition_datetime": "2015-07-12T06:01:00Z",
    }
    dl_s1 = downloader.download_item(
        s1_item,
        old_root,
        polygon_geojson=_test_polygon(),
        plot_id="old",
        geometry_hash="gh_old",
    )
    assert dl_s1["sensor"] == "S1"
    assert dl_s1["exact_product_binding"] is True
    assert (Path(dl_s1["materialized_dir"]) / "VV.npz").is_file()

    # HTTP 429 raises RetryableDownloadError
    dl_429 = CDSEProcessBandDownloader(
        obs_store,
        token_fn=lambda: "mock-oauth-token",
        http_post_fn=lambda *_a, **_kw: _MockResponse(429, b""),
    )
    with pytest.raises(RetryableDownloadError):
        dl_429.download_item(
            {
                "scene_id": "S2A_429_TEST",
                "provider_product_id": "S2A_429_TEST",
                "sensor": "sentinel2",
                "acquisition_datetime": "2015-08-01T10:30:00Z",
            },
            old_root,
            polygon_geojson=_test_polygon(),
            plot_id="old",
            geometry_hash="gh_old",
        )


def test_v44_persisted_manifest_consumption_and_main_wiring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """V43-P1-01: Adapter uses persisted manifest without bounded STAC call; _build_external_acquisition_adapter wires downloader."""
    from services.agribrain.app.main import _build_external_acquisition_adapter
    from services.agribrain.layer05_asmae.history.archive_completeness import (
        DEFAULT_CDSE_COLLECTIONS,
        MANIFEST_KIND_FROZEN_BACKFILL,
        compute_catalogue_request_identity,
        extract_geojson_bbox,
    )
    from services.agribrain.layer05_asmae.history.acquisition_queue import (
        CDSEProcessBandDownloader,
        PersistentAcquisitionQueue,
    )
    from services.agribrain.layer05_asmae.history.physical_observation_store import (
        ContentAddressedObservationStore,
    )

    plot_id = "old"
    gh = "gh_persisted_manifest"
    poly = _test_polygon()
    store = _DummySceneStore(tmp_path / "real_scenes" / plot_id)
    obs_store = ContentAddressedObservationStore(
        tmp_path / "obs_store",
        max_storage_bytes=50_000_000,
        min_free_disk_gb=0.0,
    )
    queue = PersistentAcquisitionQueue(tmp_path / "acquisition_queue.sqlite3")
    manifest_path = tmp_path / "manifests" / f"{plot_id}_cdse_2015_manifest.json"
    req_id = compute_catalogue_request_identity(
        provider="copernicus_cdse_stac",
        collections=list(DEFAULT_CDSE_COLLECTIONS),
        polygon_geojson=poly,
        tenant_id="t_v44",
        plot_id=plot_id,
        geometry_hash=gh,
    )
    manifest = {
        "manifest_kind": MANIFEST_KIND_FROZEN_BACKFILL,
        "queried": True,
        "query_succeeded": True,
        "provider": "copernicus_cdse_stac",
        "collections": list(DEFAULT_CDSE_COLLECTIONS),
        "bbox": extract_geojson_bbox(poly),
        "tenant_id": "t_v44",
        "plot_id": plot_id,
        "geometry_hash": gh,
        "request_identity": req_id,
        "discovered_at": datetime.now(timezone.utc).isoformat(),
        "start_date": "2015-06-23",
        "end_date": "2016-12-31",
        "truncated_by_max_pages": False,
        "pagination_complete": True,
        "verified_covered_windows": [{"start_date": "2015-06-23", "end_date": "2016-12-31"}],
        "items": [
            {
                "scene_id": "S2A_MSIL2A_20150704T103026_N0204_R108_T31SDA",
                "provider_product_id": "S2A_MSIL2A_20150704T103026_N0204_R108_T31SDA",
                "sensor": "sentinel2",
                "acquisition_datetime": "2015-07-04T10:30:26Z",
                "cloud_cover": 2.0,
                "collection": "sentinel-2-l2a",
            },
            {
                "scene_id": "S1A_IW_GRDH_1SDV_20150712T060100",
                "provider_product_id": "S1A_IW_GRDH_1SDV_20150712T060100",
                "sensor": "sentinel1",
                "acquisition_datetime": "2015-07-12T06:01:00Z",
                "collection": "sentinel-1-grd",
            },
        ],
    }
    save_catalogue_manifest(manifest_path, manifest)

    def _fail_if_called_stac(_url: str, _payload: Dict[str, Any]) -> Dict[str, Any]:
        raise AssertionError("search_plot_archive should NOT be called when pagination_complete manifest exists")

    class _MockResponse:
        status_code = 200
        headers = {"x-request-id": "req-manifest"}

        def __init__(self, content: bytes) -> None:
            self.content = content

    def _mock_post(_url: str, *, json: Dict[str, Any], headers: Dict[str, Any], timeout: float):
        is_s2 = json["input"]["data"][0]["type"] == "sentinel-2-l2a"
        pid = (
            "S2A_MSIL2A_20150704T103026_N0204_R108_T31SDA"
            if is_s2
            else "S1A_IW_GRDH_1SDV_20150712T060100"
        )
        return _MockResponse(_build_mock_cdse_tar_bytes(sensor="S2" if is_s2 else "S1", provider_product_id=pid))

    downloader = CDSEProcessBandDownloader(
        obs_store,
        token_fn=lambda: "mock-token",
        http_post_fn=_mock_post,
    )
    adapter = SatelliteCatalogueAcquisitionAdapter(
        catalogue_client=CopernicusCDSECatalogueClient(http_post_fn=_fail_if_called_stac),
        default_polygon_geojson=poly,
        query_external_catalog=True,
        download_fn=downloader.download_item,
        end_date="2016-12-31",
        default_refresh_weather=False,
        manifest_path=manifest_path,
        acquisition_queue=queue,
        observation_store=obs_store,
        max_downloads_per_cycle=2,
        tenant_id="t_v44",
    )

    out = adapter.acquire_uncommitted_scenes(
        plot_id=plot_id,
        tenant_id="t_v44",
        geometry_hash=gh,
        scene_store=store,
        committed_keys=set(),
    )
    assert out["used_persisted_manifest"] is True
    assert out["external_catalogue_queried"] is True
    assert out["external_catalogue_succeeded"] is True
    assert out["external_satellite_download_performed"] is True
    assert len(out["downloaded_scene_ids"]) == 2
    assert len(out["scenes"]) == 2
    assert out["queue_summary"]["status_counts"]["DOWNLOADED"] == 2

    # Verify _build_external_acquisition_adapter in main.py wires non-None download_fn when credentials are set
    ctx_stub = {
        "artifacts_dir": str(tmp_path / "artifacts"),
        "polygon_geojson": _test_polygon(),
    }
    monkeypatch.setenv("AGRIBRAIN_OFFLINE", "0")
    monkeypatch.setenv("SENTINEL_HUB_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("SENTINEL_HUB_CLIENT_SECRET", "test-client-secret")
    wired = _build_external_acquisition_adapter(
        ctx_stub,
        plot_id="old",
        tenant_id="t_v44",
        farm_id="f_v44",
        query_external_catalog=True,
        refresh_weather=True,
    )
    assert wired.download_fn is not None
    assert wired.manifest_path == (tmp_path / "artifacts" / "archive_catalogue_manifests" / "old_cdse_2015_manifest.json")
    assert wired.acquisition_queue is not None
    assert wired.observation_store is not None

    # Offline mode keeps download_fn=None
    monkeypatch.setenv("AGRIBRAIN_OFFLINE", "1")
    offline_wired = _build_external_acquisition_adapter(
        ctx_stub,
        plot_id="old",
        tenant_id="t_v44",
        farm_id="f_v44",
        query_external_catalog=False,
        refresh_weather=False,
    )
    assert offline_wired.download_fn is None


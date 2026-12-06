"""V45-Gate2-Wave2B Fencing & Independent External Anchor Mirror Qualification Tests.

Covers:
  1. Unified ``LeaseLostError`` inheritance across scheduler, worldline,
     reconstructor, prospective ledger, and acquisition queue.
  2. End-to-end fencing propagation in ``AutonomousWorldModelLifecycle.run_cycle``
     blocking stale generations / lost leases at every write boundary.
  3. Cross-geometry watermark isolation in ``HistoricalStateReconstructor``.
  4. ``farm_id`` and non-default ``namespace`` isolation in checkpoints and
     ``ProspectiveForecastLedger`` (plus confirmation ``'default'`` preserves
     the exact 4-part partition layout).
  5. ``ProspectiveForecastLedger.advance_fencing_watermark`` rejecting
     ``gen_int < cur_min``.
  6. Independent external anchor mirror (``V45-F``: clean chain, tamper
     detection, truncation/rollback detection, and key-rotation verification).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import numpy as np
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from services.agribrain.common.plot_namespace import LeaseLostError as SharedLeaseLostError
from services.agribrain.geometry_contract import compute_geometry_hash
from services.agribrain.layer0.archive.raster_store import RasterStore
from services.agribrain.layer05_asmae.history import (
    acquisition_queue,
    autonomous_scheduler,
    historical_state_reconstructor,
    prospective_forecast_ledger,
)
from services.agribrain.layer05_asmae.history.autonomous_lifecycle import (
    AutonomousWorldModelLifecycle,
)
from services.agribrain.layer05_asmae.history.historical_state_reconstructor import (
    HistoricalStateReconstructor,
    StaleFencingGenerationError,
)
from services.agribrain.layer05_asmae.history.prospective_forecast_ledger import (
    IntegrityTamperError,
    ProspectiveForecastLedger,
    ProspectiveLedgerError,
)
from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
    ProspectiveObservationScoringPipeline,
)
from services.agribrain.world_model import canonical_worldline
from services.agribrain.world_model.canonical_worldline import (
    CanonicalWorldlineService,
    WorldlineEventProposal,
)


# ---------------------------------------------------------------------------
# Local Helpers (test-only, no shared harness edits)
# ---------------------------------------------------------------------------


class _LocalSceneStore:
    def __init__(self, base_dir: Path) -> None:
        self.base_dir = str(base_dir)
        base_dir.mkdir(parents=True, exist_ok=True)
        self.raster_store = RasterStore()


def _make_polygon(lon_offset: float = 0.0) -> Dict[str, Any]:
    lon0 = 2.655 + lon_offset
    lon1 = 2.660 + lon_offset
    return {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[
                [lon0, 36.507],
                [lon1, 36.507],
                [lon1, 36.512],
                [lon0, 36.512],
                [lon0, 36.507],
            ]],
        },
    }


def _write_s2_scene(
    scene_store: _LocalSceneStore,
    *,
    scene_id: str,
    acq_iso: str,
    base_ndvi: float = 0.56,
    lon_offset: float = 0.0,
) -> Path:
    H_r, W_r = 16, 16
    lon0 = 2.655 + lon_offset
    lon1 = 2.660 + lon_offset
    dx = (lon1 - lon0) / W_r
    dy = (36.512 - 36.507) / H_r
    transform = [lon0, dx, 0.0, 36.512, 0.0, -dy]
    yy, xx = np.meshgrid(np.linspace(-1.0, 1.0, H_r), np.linspace(-1.0, 1.0, W_r), indexing="ij")
    target_ndvi = np.clip(base_ndvi + 0.04 * xx - 0.02 * yy, 0.15, 0.88)
    b04 = np.full((H_r, W_r), 0.08, dtype=np.float32)
    b08 = (b04 * (1.0 + target_ndvi) / np.maximum(0.05, 1.0 - target_ndvi)).astype(np.float32)
    b11 = (b08 * 0.62).astype(np.float32)
    scl = np.full((H_r, W_r), 4, dtype=np.int16)

    sdir = Path(scene_store.base_dir) / scene_id
    sdir.mkdir(parents=True, exist_ok=True)
    rs = scene_store.raster_store
    rs.save_band(str(sdir / "B04.npz"), b04)
    rs.save_band(str(sdir / "B08.npz"), b08)
    rs.save_band(str(sdir / "B11.npz"), b11)
    rs.save_band(str(sdir / "SCL.npz"), scl)
    (sdir / "metadata.json").write_text(
        json.dumps({
            "scene_id": scene_id,
            "sensor": "sentinel2",
            "source": "sentinel2",
            "acquisition_datetime": acq_iso,
            "cloud_score": 0.03,
            "valid_pixel_fraction": 0.98,
            "quality_score": 0.96,
            "crs": "EPSG:4326",
            "transform": transform,
            "width": W_r,
            "height": H_r,
        }),
        encoding="utf-8",
    )
    return sdir


def _build_weather(start_day: str, num_days: int) -> Dict[str, Dict[str, Any]]:
    d0 = datetime.fromisoformat(f"{start_day}T00:00:00+00:00").date()
    out: Dict[str, Dict[str, Any]] = {}
    for i in range(num_days):
        d = d0 + timedelta(days=i)
        out[d.isoformat()] = {
            "precipitation_mm": 0.0,
            "precipitation": 0.0,
            "et0_mm": 3.5,
            "et0": 3.5,
            "temp_max_c": 25.0,
            "temp_max": 25.0,
            "temp_min": 14.0,
            "temp_mean_c": 19.5,
            "available_at": (d + timedelta(days=1)).isoformat() + "T00:00:00+00:00",
        }
    return out


def _commit_obs_event(
    wl: CanonicalWorldlineService,
    *,
    plot_id: str,
    tenant_id: str,
    farm_id: str,
    geometry_hash: str,
    scene_id: str,
    acquired_at: str,
    committed_at: str,
    ndvi_mean: float = 0.58,
    namespace: str = "default",
    fencing_generation: Optional[int] = None,
) -> Dict[str, Any]:
    c_hash = "sha256:" + hashlib.sha256(f"{plot_id}:{scene_id}:{acquired_at}".encode("utf-8")).hexdigest()
    proposal = WorldlineEventProposal(
        event_type="OBSERVATION_QUALIFIED",
        geometry_hash=geometry_hash,
        geometry_version=geometry_hash,
        evidence_set_hash=c_hash,
        payload={
            "observation_qualified": {
                "schema_version": "observation_qualified_v1",
                "observation_role": "qualified_satellite_observation",
                "geometry_hash": geometry_hash,
                "scene_id": scene_id,
                "source": "sentinel2",
                "product_level": "L2A",
                "acquisition_time": acquired_at,
                "cloud_score": 0.03,
                "quality_score": 0.96,
                "valid_pixel_fraction": 0.98,
                "raw_resolution_m": 10.0,
                "source_content_hash": c_hash,
                "metrics": {"ndvi_mean": ndvi_mean},
            }
        },
        model_version="asmae_archive_observation_v1",
        calibration_version="unassimilated_observation_v1",
        authority_contract_version="auth_copernicus_v1",
        authority_ref="stac_sentinel2",
        state_schema_version="observation_qualified_v1",
        observation_or_valid_time=acquired_at,
    )
    with patch("services.agribrain.world_model.canonical_worldline._now", return_value=committed_at):
        return wl.commit_proposal(
            plot_id=plot_id,
            proposal=proposal,
            tenant_id=tenant_id,
            farm_id=farm_id,
            namespace=namespace,
            geometry_hash=geometry_hash,
            effective_at=acquired_at,
            fencing_generation=fencing_generation,
        )


def _make_issuance_kwargs(
    *,
    forecast_id: str,
    plot_id: str = "plot_fencing",
    tenant_id: str = "tenant_fencing",
    farm_id: str = "farm_fencing",
    geometry_hash: str = "geom_fencing_001",
    namespace: str = "default",
    issued_at: str = "2026-07-01T12:00:00+00:00",
    target_valid_time: str = "2026-07-08T12:00:00+00:00",
    horizon_days: int = 7,
) -> Dict[str, Any]:
    return {
        "forecast_id": forecast_id,
        "plot_id": plot_id,
        "tenant_id": tenant_id,
        "farm_id": farm_id,
        "geometry_hash": geometry_hash,
        "namespace": namespace,
        "issued_at": issued_at,
        "knowledge_cutoff_time": issued_at,
        "target_valid_time": target_valid_time,
        "horizon_days": horizon_days,
        "model_version": "asmae_hist_cross_layer_v5",
        "calibration_version": "asmae_causal_spatial_cal_v10",
        "state_schema_version": "asmae_state_v1_13",
        "input_manifest_hash": "a" * 64,
        "observation_lineage_hash": "b" * 64,
        "crop_chronology_hash": "c" * 64,
        "weather_lineage_hash": "d" * 64,
        "specialist_config_hash": "e" * 64,
        "complete_model_state": {"state_means": {"vigor": 0.62}},
        "crop_posterior": {"crop": "citrus"},
        "weather_forecast": {"horizon_days": horizon_days},
        "channel_calibration": {"ndvi": {"eff_n": 10.0}},
        "specialist_outputs": {"water_stress": 0.12},
        "bma_weights": {"asmae_causal_calibrated": 0.9, "causal_doy_climatology": 0.1},
        "predicted_channels": {
            "ndvi": {
                "mean": 0.61,
                "raw_mean": 0.59,
                "bma_mean": 0.60,
                "sigma": 0.05,
                "raw_sigma": 0.08,
                "bma_sigma": 0.07,
                "y_pers": 0.56,
                "y_clim": 0.55,
            }
        },
    }


# ---------------------------------------------------------------------------
# 1. Unified LeaseLostError Inheritance Across All 5 Components
# ---------------------------------------------------------------------------


def test_unified_lease_lost_error_inheritance_across_all_components(tmp_path: Path):
    """Unified LeaseLostError inheritance across scheduler, worldline, reconstructor, ledger, and queue."""
    assert issubclass(autonomous_scheduler.LeaseLostError, SharedLeaseLostError)
    assert issubclass(canonical_worldline.LeaseLostError, SharedLeaseLostError)
    assert issubclass(historical_state_reconstructor.StaleFencingGenerationError, SharedLeaseLostError)
    assert issubclass(acquisition_queue.LeaseLostError, SharedLeaseLostError)

    ledger_fencing_exc = (
        getattr(prospective_forecast_ledger, "LeaseLostError", None)
        or getattr(prospective_forecast_ledger, "StaleFencingGenerationError", None)
        or ProspectiveLedgerError
    )
    assert issubclass(ledger_fencing_exc, SharedLeaseLostError)

    # Also verify runtime fencing error raised by ProspectiveForecastLedger is a SharedLeaseLostError
    ledger = ProspectiveForecastLedger(tmp_path / "ledger_inherit", require_worldline_proof=True)
    ledger.advance_fencing_watermark(
        plot_id="p_inh",
        tenant_id="t_inh",
        farm_id="f_inh",
        geometry_hash="g_inh",
        fencing_generation=4,
    )
    with pytest.raises(SharedLeaseLostError):
        ledger.advance_fencing_watermark(
            plot_id="p_inh",
            tenant_id="t_inh",
            farm_id="f_inh",
            geometry_hash="g_inh",
            fencing_generation=2,
        )


# ---------------------------------------------------------------------------
# 2. End-to-End Fencing Propagation in autonomous_lifecycle.run_cycle
# ---------------------------------------------------------------------------


def test_lifecycle_run_cycle_fencing_propagation_blocks_stale_at_every_write_boundary(tmp_path: Path):
    """End-to-end fencing propagation in autonomous_lifecycle.run_cycle blocks stale generation at every write boundary."""
    poly = _make_polygon()
    geom_hash = compute_geometry_hash(poly)
    tid, fid, pid = "tenant_lc_fence", "farm_lc_fence", "plot_lc_fence"
    weather = _build_weather("2026-06-20", 175)

    def _new_stack(name: str):
        ss = _LocalSceneStore(tmp_path / name / "scenes")
        wl = CanonicalWorldlineService(root=tmp_path / name / "wl", require_durable_anchor=False)
        recon = HistoricalStateReconstructor(
            worldline=wl,
            checkpoint_root=tmp_path / name / "cp",
            scene_store=ss,
            n_ensemble=6,
        )
        ledger = ProspectiveForecastLedger(tmp_path / name / "ledger", require_worldline_proof=True)
        pipeline = ProspectiveObservationScoringPipeline(worldline=wl, ledger=ledger)
        lc = AutonomousWorldModelLifecycle(
            worldline=wl,
            reconstructor=recon,
            ledger=ledger,
            scoring_pipeline=pipeline,
            scene_store=ss,
        )
        return ss, wl, recon, ledger, pipeline, lc

    # A. Pre-advanced watermarks on worldline / reconstructor / ledger each block stale run_cycle(gen=1)
    for component_name in ("worldline", "reconstructor", "ledger"):
        ss, wl, recon, ledger, _pipeline, lc = _new_stack(f"pre_{component_name}")
        _write_s2_scene(ss, scene_id=f"S2_PRE_{component_name}", acq_iso="2026-07-05T10:30:00+00:00")
        if component_name == "worldline":
            wl.advance_fencing_watermark(
                plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom_hash, fencing_generation=5,
            )
        elif component_name == "reconstructor":
            recon.advance_fencing_watermark(
                plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom_hash, fencing_generation=5,
            )
        else:
            ledger.advance_fencing_watermark(
                plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom_hash, fencing_generation=5,
            )

        with pytest.raises(SharedLeaseLostError):
            lc.run_cycle(
                tenant_id=tid,
                farm_id=fid,
                plot_id=pid,
                geometry_hash=geom_hash,
                polygon_geojson=poly,
                daily_weather=weather,
                issue_next_forecasts=False,
                fencing_generation=1,
            )
        assert wl.load_all_events(plot_id=pid, tenant_id=tid, namespace="default") == []
        assert recon.load_checkpoint_index(pid, tid, "default", geometry_hash=geom_hash, farm_id=fid).get("active_chain", []) == []

    # B. Mid-cycle lease loss right before Stage 2 (admit), Stage 3 (reconcile), Stage 4 (reconstruct), Stage 5 (issuance)
    # Seed a prior observation + forecast so Stage 3, 4, 5 all have real write work to perform.
    for fail_stage in ("admit", "pre_assimilation_scoring", "assimilation", "next_cycle_issuance"):
        ss, wl, recon, ledger, _pipeline, lc = _new_stack(f"mid_{fail_stage}")
        _write_s2_scene(ss, scene_id=f"S2_MID_{fail_stage}_1", acq_iso="2026-07-02T10:30:00+00:00")
        with patch("services.agribrain.world_model.canonical_worldline._now", return_value="2026-07-02T15:00:00+00:00"):
            lc.run_cycle(
                tenant_id=tid,
                farm_id=fid,
                plot_id=pid,
                geometry_hash=geom_hash,
                polygon_geojson=poly,
                daily_weather=weather,
                as_of_time="2026-07-03T12:00:00+00:00",
                issue_next_forecasts=True,
                forecast_horizons_days=(7,),
                fencing_generation=2,
            )
        # Seed a pending issuance whose target window covers the next scene and add a new scene
        iss_kw = _make_issuance_kwargs(
            forecast_id=f"fc_mid_{fail_stage}",
            plot_id=pid,
            tenant_id=tid,
            farm_id=fid,
            geometry_hash=geom_hash,
            issued_at="2026-07-04T12:00:00+00:00",
            target_valid_time="2026-07-11T12:00:00+00:00",
        )
        ledger.record_forecast_issuance(
            **iss_kw,
            server_now_override=datetime(2026, 7, 4, 12, 0, tzinfo=timezone.utc),
            fencing_generation=2,
        )
        _write_s2_scene(ss, scene_id=f"S2_MID_{fail_stage}_2", acq_iso="2026-07-11T10:30:00+00:00")

        events_before = len(wl.load_all_events(plot_id=pid, tenant_id=tid, namespace="default"))
        cp_before = recon.load_checkpoint_index(pid, tid, "default", geometry_hash=geom_hash, farm_id=fid).get("active_chain", [])
        scope = ledger._resolve_scope(plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom_hash)
        iss_before = len(ledger._read_jsonl(ledger._issuance_path(scope)))
        scr_before = len(ledger._read_jsonl(ledger._scores_path(scope)))

        stage_to_trigger = {
            "admit": "discover",
            "pre_assimilation_scoring": "admit",
            "assimilation": "pre_assimilation_scoring",
            "next_cycle_issuance": "assimilation",
        }[fail_stage]
        lease_state = {"lost": False}

        def _stage_cb(stage_name: str, _data: Dict[str, Any]) -> None:
            if stage_name == stage_to_trigger:
                lease_state["lost"] = True

        def _guard() -> int:
            if lease_state["lost"]:
                raise SharedLeaseLostError(f"lease_lost_before_{fail_stage}")
            return 3

        with patch("services.agribrain.world_model.canonical_worldline._now", return_value="2026-07-11T11:30:00+00:00"):
            with pytest.raises(SharedLeaseLostError, match=f"lease_lost_before_{fail_stage}"):
                lc.run_cycle(
                    tenant_id=tid,
                    farm_id=fid,
                    plot_id=pid,
                    geometry_hash=geom_hash,
                    polygon_geojson=poly,
                    daily_weather=weather,
                    as_of_time="2026-07-12T12:00:00+00:00",
                    issue_next_forecasts=True,
                    forecast_horizons_days=(7,),
                    stage_callback=_stage_cb,
                    fencing_guard=_guard,
                    fencing_generation=3,
                )

        if fail_stage == "admit":
            assert len(wl.load_all_events(plot_id=pid, tenant_id=tid, namespace="default")) == events_before
        if fail_stage in ("admit", "pre_assimilation_scoring"):
            assert len(ledger._read_jsonl(ledger._scores_path(scope))) == scr_before
        if fail_stage in ("admit", "pre_assimilation_scoring", "assimilation"):
            assert recon.load_checkpoint_index(pid, tid, "default", geometry_hash=geom_hash, farm_id=fid).get("active_chain", []) == cp_before
        assert len(ledger._read_jsonl(ledger._issuance_path(scope))) == iss_before

    # C. Control: active gen=4 succeeds end-to-end
    ss_ok, wl_ok, recon_ok, ledger_ok, _p_ok, lc_ok = _new_stack("ok_ctrl")
    _write_s2_scene(ss_ok, scene_id="S2_OK_CTRL", acq_iso="2026-07-05T10:30:00+00:00")
    with patch("services.agribrain.world_model.canonical_worldline._now", return_value="2026-07-05T15:00:00+00:00"):
        receipt = lc_ok.run_cycle(
            tenant_id=tid,
            farm_id=fid,
            plot_id=pid,
            geometry_hash=geom_hash,
            polygon_geojson=poly,
            daily_weather=weather,
            as_of_time="2026-07-06T12:00:00+00:00",
            issue_next_forecasts=True,
            forecast_horizons_days=(7,),
            fencing_generation=4,
        )
    assert receipt["fencing_generation"] == 4
    assert receipt["admitted_scene_count"] == 1
    assert len(receipt["next_cycle_issuances"]) >= 1
    assert len(wl_ok.load_all_events(plot_id=pid, tenant_id=tid, namespace="default")) >= 1
    assert len(recon_ok.load_checkpoint_index(pid, tid, "default", geometry_hash=geom_hash, farm_id=fid).get("active_chain", [])) >= 1


# ---------------------------------------------------------------------------
# 3. Cross-Geometry Watermark Isolation in HistoricalStateReconstructor
# ---------------------------------------------------------------------------


def test_historical_reconstructor_cross_geometry_watermark_isolation(tmp_path: Path):
    """Cross-geometry watermark isolation in HistoricalStateReconstructor."""
    poly_a = _make_polygon(lon_offset=0.0)
    poly_b = _make_polygon(lon_offset=0.02)
    geom_a = compute_geometry_hash(poly_a)
    geom_b = compute_geometry_hash(poly_b)
    assert geom_a != geom_b

    tid, fid, pid = "tenant_xgeom", "farm_xgeom", "plot_xgeom"
    weather = _build_weather("2026-06-25", 20)

    wl = CanonicalWorldlineService(root=tmp_path / "wl_xgeom", require_durable_anchor=False)
    recon = HistoricalStateReconstructor(
        worldline=wl,
        checkpoint_root=tmp_path / "cp_xgeom",
        n_ensemble=6,
    )
    _commit_obs_event(
        wl, plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom_a,
        scene_id="S2_XA", acquired_at="2026-07-01T10:30:00+00:00", committed_at="2026-07-01T12:00:00+00:00",
    )
    _commit_obs_event(
        wl, plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom_b,
        scene_id="S2_XB", acquired_at="2026-07-02T10:30:00+00:00", committed_at="2026-07-02T12:00:00+00:00",
    )

    recon.advance_fencing_watermark(
        plot_id=pid, tenant_id=tid, farm_id=fid, namespace="default", geometry_hash=geom_a, fencing_generation=10,
    )

    # geom_a blocks stale gen=5 on both advance_fencing_watermark and reconstruct
    with pytest.raises(StaleFencingGenerationError, match="stale_fencing_generation_blocked_at_checkpoint_write_boundary"):
        recon.advance_fencing_watermark(
            plot_id=pid, tenant_id=tid, farm_id=fid, namespace="default", geometry_hash=geom_a, fencing_generation=5,
        )
    with pytest.raises(StaleFencingGenerationError, match="stale_fencing_generation_blocked_at_checkpoint_write_boundary"):
        recon.reconstruct(
            plot_id=pid,
            geometry_hash=geom_a,
            tenant_id=tid,
            farm_id=fid,
            namespace="default",
            valid_time_T="2026-07-05T00:00:00+00:00",
            knowledge_cutoff_K="2026-07-05T00:00:00+00:00",
            daily_weather=weather,
            polygon_geojson=poly_a,
            fencing_generation=5,
        )

    # geom_b MUST succeed with gen=1 despite geom_a having watermark=10
    res_b = recon.reconstruct(
        plot_id=pid,
        geometry_hash=geom_b,
        tenant_id=tid,
        farm_id=fid,
        namespace="default",
        valid_time_T="2026-07-05T00:00:00+00:00",
        knowledge_cutoff_K="2026-07-05T00:00:00+00:00",
        daily_weather=weather,
        polygon_geojson=poly_b,
        fencing_generation=1,
    )
    assert res_b["status"] == "COMPLETED"
    assert res_b["observation_count"] == 1


# ---------------------------------------------------------------------------
# 4. farm_id & Non-Default namespace Isolation + 'default' 4-Part Layout
# ---------------------------------------------------------------------------


def test_farm_id_and_namespace_isolation_in_checkpoints_and_prospective_ledger(tmp_path: Path):
    """farm_id & non-default namespace isolation in checkpoints and prospective ledger, plus 'default' 4-part layout."""
    poly = _make_polygon()
    geom_hash = compute_geometry_hash(poly)
    tid, pid = "tenant_iso", "plot_iso"
    farm_a, farm_b = "farm_alpha", "farm_beta"
    ns_default, ns_shadow = "default", "shadow_replay_ns"

    # --- A. HistoricalStateReconstructor checkpoints & watermarks ---
    wl = CanonicalWorldlineService(root=tmp_path / "wl_iso", require_durable_anchor=False)
    recon = HistoricalStateReconstructor(
        worldline=wl,
        checkpoint_root=tmp_path / "cp_iso",
        n_ensemble=6,
    )
    weather = _build_weather("2026-06-25", 20)
    for f_id in (farm_a, farm_b):
        for ns in (ns_default, ns_shadow):
            _commit_obs_event(
                wl, plot_id=pid, tenant_id=tid, farm_id=f_id, namespace=ns, geometry_hash=geom_hash,
                scene_id=f"S2_{f_id}_{ns}", acquired_at="2026-07-01T10:30:00+00:00",
                committed_at="2026-07-01T12:00:00+00:00",
            )

    recon.advance_fencing_watermark(
        plot_id=pid, tenant_id=tid, farm_id=farm_a, namespace=ns_default, geometry_hash=geom_hash, fencing_generation=10,
    )
    # farm_a / default at gen=10 must NOT block farm_b / default or farm_a / shadow_ns at gen=1
    res_fb = recon.reconstruct(
        plot_id=pid, geometry_hash=geom_hash, tenant_id=tid, farm_id=farm_b, namespace=ns_default,
        valid_time_T="2026-07-05T00:00:00+00:00", knowledge_cutoff_K="2026-07-05T00:00:00+00:00",
        daily_weather=weather, polygon_geojson=poly, fencing_generation=1,
    )
    res_ns = recon.reconstruct(
        plot_id=pid, geometry_hash=geom_hash, tenant_id=tid, farm_id=farm_a, namespace=ns_shadow,
        valid_time_T="2026-07-05T00:00:00+00:00", knowledge_cutoff_K="2026-07-05T00:00:00+00:00",
        daily_weather=weather, polygon_geojson=poly, fencing_generation=1,
    )
    assert res_fb["status"] == "COMPLETED"
    assert res_ns["status"] == "COMPLETED"

    dir_fa_def = recon._plot_cp_dir(pid, tid, ns_default, geometry_hash=geom_hash, farm_id=farm_a, create=False)
    dir_fb_def = recon._plot_cp_dir(pid, tid, ns_default, geometry_hash=geom_hash, farm_id=farm_b, create=False)
    dir_fa_shd = recon._plot_cp_dir(pid, tid, ns_shadow, geometry_hash=geom_hash, farm_id=farm_a, create=False)
    assert len({dir_fa_def.resolve(), dir_fb_def.resolve(), dir_fa_shd.resolve()}) == 3

    # --- B. ProspectiveForecastLedger layout, isolation & watermarks ---
    ledger = ProspectiveForecastLedger(tmp_path / "ledger_iso", require_worldline_proof=True)

    from services.agribrain.layer05_asmae.history.world_model_contracts import collision_safe_scope_token

    rel_default = ledger._canonical_rel_scope(
        tenant_id=tid, farm_id=farm_a, plot_id=pid, geometry_hash=geom_hash, namespace="default",
    )
    assert len(rel_default.parts) == 4
    assert rel_default.parts[0] == collision_safe_scope_token("t", tid)
    assert rel_default.parts[1] == collision_safe_scope_token("f", farm_a)
    assert rel_default.parts[2] == collision_safe_scope_token("p", pid)
    assert rel_default.parts[3] == collision_safe_scope_token("g", geom_hash)

    rel_shadow = ledger._canonical_rel_scope(
        tenant_id=tid, farm_id=farm_a, plot_id=pid, geometry_hash=geom_hash, namespace=ns_shadow,
    )
    assert len(rel_shadow.parts) == 5
    assert rel_shadow.parts[:4] == rel_default.parts
    assert rel_shadow.parts[4] == collision_safe_scope_token("ns", ns_shadow)

    ledger.record_forecast_issuance(
        **_make_issuance_kwargs(
            forecast_id="fc_fa_def", plot_id=pid, tenant_id=tid, farm_id=farm_a, geometry_hash=geom_hash, namespace="default",
        ),
        fencing_generation=10,
    )
    ledger.record_forecast_issuance(
        **_make_issuance_kwargs(
            forecast_id="fc_fb_def", plot_id=pid, tenant_id=tid, farm_id=farm_b, geometry_hash=geom_hash, namespace="default",
        ),
        fencing_generation=1,
    )
    ledger.record_forecast_issuance(
        **_make_issuance_kwargs(
            forecast_id="fc_fa_shd", plot_id=pid, tenant_id=tid, farm_id=farm_a, geometry_hash=geom_hash, namespace=ns_shadow,
        ),
        fencing_generation=1,
    )

    info_fa_def = ledger.verify_chain_integrity(plot_id=pid, tenant_id=tid, farm_id=farm_a, geometry_hash=geom_hash, namespace="default")
    info_fb_def = ledger.verify_chain_integrity(plot_id=pid, tenant_id=tid, farm_id=farm_b, geometry_hash=geom_hash, namespace="default")
    info_fa_shd = ledger.verify_chain_integrity(plot_id=pid, tenant_id=tid, farm_id=farm_a, geometry_hash=geom_hash, namespace=ns_shadow)
    assert info_fa_def["issuance_count"] == 1 and info_fa_def["chain_valid"] is True
    assert info_fb_def["issuance_count"] == 1 and info_fb_def["chain_valid"] is True
    assert info_fa_shd["issuance_count"] == 1 and info_fa_shd["chain_valid"] is True
    assert info_fa_def["issuance_head_sha256"] != info_fa_shd["issuance_head_sha256"]


# ---------------------------------------------------------------------------
# 5. ProspectiveForecastLedger.advance_fencing_watermark Rejecting gen_int < cur_min
# ---------------------------------------------------------------------------


def test_prospective_ledger_advance_fencing_watermark_rejects_regressive_generation(tmp_path: Path):
    """ProspectiveForecastLedger.advance_fencing_watermark rejects gen_int < cur_min."""
    ledger = ProspectiveForecastLedger(tmp_path / "ledger_wm", require_worldline_proof=True)
    kw = dict(plot_id="p_wm", tenant_id="t_wm", farm_id="f_wm", geometry_hash="g_wm", namespace="default")

    assert ledger.advance_fencing_watermark(**kw, fencing_generation=5) == 5
    assert ledger.advance_fencing_watermark(**kw, fencing_generation=5) == 5

    with pytest.raises(ProspectiveLedgerError, match="stale_fencing_generation_blocked_at_write_boundary:4<5"):
        ledger.advance_fencing_watermark(**kw, fencing_generation=4)

    with pytest.raises(ProspectiveLedgerError, match="invalid_negative_fencing_generation"):
        ledger.advance_fencing_watermark(**kw, fencing_generation=-1)

    with pytest.raises(ProspectiveLedgerError, match="invalid_fencing_generation_type"):
        ledger.advance_fencing_watermark(**kw, fencing_generation=True)  # type: ignore[arg-type]

    scope = ledger._resolve_scope(**kw)
    with sqlite3.connect(str(ledger._sqlite_path(scope))) as conn:
        row = conn.execute("SELECT min_generation FROM scope_fencing_watermarks").fetchone()
        assert row is not None and int(row[0]) == 5

    assert ledger.advance_fencing_watermark(**kw, fencing_generation=7) == 7


# ---------------------------------------------------------------------------
# 6. Independent External Anchor Mirror (V45-F)
# ---------------------------------------------------------------------------


def test_v45f_external_anchor_mirror_clean_tamper_truncation_and_key_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """V45-F: Independent external anchor mirror clean chain, tamper, truncation/rollback, and key rotation."""
    ledger_root = tmp_path / "ledger_v45f"
    anchor_root = tmp_path / "anchors_v45f"
    mirror_root = tmp_path / "external_mirror_v45f"

    # Mirror inside root_dir or anchor_root MUST be rejected
    with pytest.raises(ProspectiveLedgerError, match="external_anchor_mirror_root_must_be_outside"):
        ProspectiveForecastLedger(
            ledger_root, anchor_root=anchor_root, external_anchor_mirror_root=ledger_root / "nested_mirror",
        )
    with pytest.raises(ProspectiveLedgerError, match="external_anchor_mirror_root_must_be_outside"):
        ProspectiveForecastLedger(
            ledger_root, anchor_root=anchor_root, external_anchor_mirror_root=anchor_root / "nested_mirror",
        )

    # Generate two Ed25519 keys for rotation test (k1 -> k2)
    priv1 = ed25519.Ed25519PrivateKey.generate()
    priv1_pem = priv1.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub1_pem = priv1.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")

    priv2 = ed25519.Ed25519PrivateKey.generate()
    priv2_pem = priv2.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub2_pem = priv2.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")

    k1_file = tmp_path / "ed25519_k1.json"
    k1_file.write_text(json.dumps({"anchor_key_id": "ed-k1", "private_key_pem": priv1_pem}), encoding="utf-8")
    k2_file = tmp_path / "ed25519_k2.json"
    k2_file.write_text(
        json.dumps({
            "anchor_key_id": "ed-k2",
            "previous_key_id": "ed-k1",
            "key_rotated_at": "2026-07-02T00:00:00+00:00",
            "private_key_pem": priv2_pem,
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGRIBRAIN_LEDGER_ANCHOR_KEY_FILE", str(k1_file))
    wl = CanonicalWorldlineService(root=tmp_path / "wl_v45f", require_durable_anchor=False)
    ledger = ProspectiveForecastLedger(
        ledger_root,
        anchor_root=anchor_root,
        external_anchor_mirror_root=mirror_root,
        require_worldline_proof=True,
        require_production_anchor=True,
    )
    tid, fid, pid, gh = "t_v45f", "f_v45f", "p_v45f", "g_v45f"

    # Issuance #1 signed with ed-k1
    iss1_dt = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    tgt1_dt = iss1_dt + timedelta(days=7)
    ledger.record_forecast_issuance(
        **_make_issuance_kwargs(
            forecast_id="fc_v45f_1", plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh,
            issued_at=iss1_dt.isoformat(), target_valid_time=tgt1_dt.isoformat(),
        ),
        server_now_override=iss1_dt,
    )

    # Rotate key to ed-k2 and issue #2 + score #1 using keyring-enabled writer so historical ed-k1 chain verifies on append
    monkeypatch.setenv("AGRIBRAIN_LEDGER_ANCHOR_KEY_FILE", str(k2_file))
    keyring_pub = {"ed-k1": pub1_pem, "ed-k2": pub2_pem}
    ledger_rotated = ProspectiveForecastLedger(
        ledger_root,
        anchor_root=anchor_root,
        external_anchor_mirror_root=mirror_root,
        require_worldline_proof=True,
        require_production_anchor=True,
        verification_public_keys=keyring_pub,
    )
    iss2_dt = datetime(2026, 7, 2, 12, 0, tzinfo=timezone.utc)
    ledger_rotated.record_forecast_issuance(
        **_make_issuance_kwargs(
            forecast_id="fc_v45f_2", plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh,
            issued_at=iss2_dt.isoformat(),
            target_valid_time=(iss2_dt + timedelta(days=14)).isoformat(),
            horizon_days=14,
        ),
        server_now_override=iss2_dt,
    )
    _commit_obs_event(
        wl, plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh,
        scene_id="S2_V45F_1", acquired_at=tgt1_dt.isoformat(),
        committed_at=(tgt1_dt + timedelta(hours=2)).isoformat(), ndvi_mean=0.63,
    )
    ledger_rotated.reconcile_with_worldline(
        plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh,
        worldline=wl, as_of_time=(tgt1_dt + timedelta(hours=3)).isoformat(),
    )

    # Without ed-k1 in verification keyring, historical receipt #1 MUST fail verification
    with pytest.raises(IntegrityTamperError, match="unknown Ed25519 key_id: ed-k1"):
        ledger.verify_external_anchor_chain(
            plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh, require_mirror=True,
        )

    # With both ed-k1 and ed-k2 in keyring, clean chain & mirror parity verify!
    chain_info = ledger_rotated.verify_chain_integrity(
        plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh,
    )
    assert chain_info["chain_valid"] is True
    assert chain_info["external_anchor_present"] is True
    assert chain_info["anchor_verified"] is True
    assert chain_info["external_mirror_configured"] is True
    assert chain_info["external_mirror_verified"] is True
    assert chain_info["anchor_receipt_count"] == 3
    assert chain_info["mirror_receipt_count"] == 3
    assert chain_info["key_id"] == "ed-k2"
    assert chain_info["previous_key_id"] == "ed-k1"
    assert set(chain_info["verified_key_ids"]) == {"ed-k1", "ed-k2"}

    scope = ledger._resolve_scope(plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh)
    primary_anchor_path = scope.anchor_path
    primary_receipts_path = ledger._anchor_receipts_path(scope)
    mirror_anchor_path = ledger._mirror_anchor_path(scope)
    mirror_receipts_path = ledger._mirror_receipts_path(scope)
    assert mirror_anchor_path is not None and mirror_receipts_path is not None

    orig_p_anchor = primary_anchor_path.read_text(encoding="utf-8")
    orig_p_receipts = primary_receipts_path.read_text(encoding="utf-8")
    orig_m_anchor = mirror_anchor_path.read_text(encoding="utf-8")
    orig_m_receipts = mirror_receipts_path.read_text(encoding="utf-8")

    # Tamper detection on mirror anchor
    tampered_m = json.loads(orig_m_anchor)
    tampered_m["issuance_count"] = 999
    mirror_anchor_path.write_text(json.dumps(tampered_m), encoding="utf-8")
    with pytest.raises(IntegrityTamperError):
        ledger.verify_external_anchor_chain(
            plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh,
            verification_public_keys=keyring_pub, require_mirror=True,
        )
    mirror_anchor_path.write_text(orig_m_anchor, encoding="utf-8")

    # Truncation / rollback detection: roll primary back to receipt #2 while mirror holds #3
    p_lines = orig_p_receipts.splitlines()
    assert len(p_lines) == 3
    prev_r_doc = json.loads(p_lines[1])
    rolled_back_anchor = {
        k: v for k, v in prev_r_doc.items()
        if k not in ("receipt_seq", "prev_receipt_sha256", "receipt_sha256")
    }
    primary_anchor_path.write_text(json.dumps(rolled_back_anchor), encoding="utf-8")
    primary_receipts_path.write_text("\n".join(p_lines[:2]) + "\n", encoding="utf-8")
    with pytest.raises(IntegrityTamperError):
        ledger.verify_external_anchor_chain(
            plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh,
            verification_public_keys=keyring_pub, require_mirror=True,
        )
    primary_anchor_path.write_text(orig_p_anchor, encoding="utf-8")
    primary_receipts_path.write_text(orig_p_receipts, encoding="utf-8")

    # Truncation on mirror receipts while primary has all 3
    m_lines = orig_m_receipts.splitlines()
    mirror_receipts_path.write_text("\n".join(m_lines[:2]) + "\n", encoding="utf-8")
    with pytest.raises(IntegrityTamperError):
        ledger.verify_external_anchor_chain(
            plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh,
            verification_public_keys=keyring_pub, require_mirror=True,
        )
    mirror_receipts_path.write_text(orig_m_receipts, encoding="utf-8")

    # Sanity check: restored state verifies cleanly
    restored = ledger.verify_external_anchor_chain(
        plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh,
        verification_public_keys=keyring_pub, require_mirror=True,
    )
    assert restored["chain_valid"] is True
    assert restored["external_mirror_verified"] is True


# ---------------------------------------------------------------------------
# 7. Gate 2 Adversarial Closure: Unfenced Ledger Block, LeaseClaimToken, Scope Parity
# ---------------------------------------------------------------------------


def test_ledger_blocks_unfenced_cross_scope_and_contradictory_fencing_and_accepts_lease_token_end_to_end(
    tmp_path: Path,
):
    from services.agribrain.common.plot_namespace import LeaseClaimToken, compute_domain_scope_hash

    poly = _make_polygon()
    geom_hash = compute_geometry_hash(poly)
    tid, fid, pid = "tenant_fence_strict", "farm_fence_strict", "plot_fence_strict"
    weather = _build_weather("2026-06-20", 175)

    # 1. Case-insensitive "DEFAULT" parity between compute_plot_scope_hash and compute_domain_scope_hash
    assert autonomous_scheduler.compute_plot_scope_hash(
        tid, fid, pid, geom_hash, "DEFAULT"
    ) == compute_domain_scope_hash(tid, fid, pid, geom_hash, "DEFAULT")

    ledger = ProspectiveForecastLedger(tmp_path / "ledger_strict", require_worldline_proof=True)
    ledger.advance_fencing_watermark(
        plot_id=pid,
        tenant_id=tid,
        farm_id=fid,
        geometry_hash=geom_hash,
        fencing_generation=5,
        require_complete_scope=True,
    )

    # 2. Unfenced issuance (fencing_generation=None, fencing_guard=None) MUST fail after watermark > 0
    with pytest.raises(SharedLeaseLostError, match="unfenced_write_blocked_at_write_boundary"):
        ledger.record_forecast_issuance(
            **_make_issuance_kwargs(
                forecast_id="fc_unfenced_blocked",
                plot_id=pid,
                tenant_id=tid,
                farm_id=fid,
                geometry_hash=geom_hash,
            ),
            server_now_override=datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc),
        )

    # 3. Contradictory guard_gen=1 vs explicit fencing_generation=6 MUST fail closed
    with pytest.raises(SharedLeaseLostError, match="fencing_generation_mismatch"):
        ledger.record_forecast_issuance(
            **_make_issuance_kwargs(
                forecast_id="fc_contradictory",
                plot_id=pid,
                tenant_id=tid,
                farm_id=fid,
                geometry_hash=geom_hash,
            ),
            fencing_guard=lambda: 1,
            fencing_generation=6,
            server_now_override=datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc),
        )

    # 4. Cross-plot PlotLeaseHandle bound to plot_OTHER MUST fail on plot_fresh
    sched = autonomous_scheduler.AutonomousLifecycleScheduler(tmp_path / "sched_cross")
    sched.register_plot(tid, fid, "plot_OTHER", geom_hash)
    with sched.acquire_plot_lock(tid, fid, "plot_OTHER", geom_hash) as other_lease:
        with pytest.raises(SharedLeaseLostError, match="lease_scope_mismatch"):
            ledger.record_forecast_issuance(
                **_make_issuance_kwargs(
                    forecast_id="fc_wrong_lease",
                    plot_id="plot_fresh",
                    tenant_id=tid,
                    farm_id=fid,
                    geometry_hash=geom_hash,
                ),
                fencing_guard=other_lease.assert_lease_valid,
                server_now_override=datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc),
            )

    # 5. Valid LeaseClaimToken passed as fencing_guard MUST succeed across Stages 1-6 (incl. Stage 3 & Stage 5)
    ss = _LocalSceneStore(tmp_path / "lc_tok_scenes")
    wl = CanonicalWorldlineService(root=tmp_path / "lc_tok_wl", require_durable_anchor=False)
    recon = HistoricalStateReconstructor(
        worldline=wl,
        checkpoint_root=tmp_path / "lc_tok_cp",
        scene_store=ss,
        n_ensemble=6,
    )
    ledger_tok = ProspectiveForecastLedger(tmp_path / "lc_tok_ledger", require_worldline_proof=True)
    pipe = ProspectiveObservationScoringPipeline(worldline=wl, ledger=ledger_tok)
    lc = AutonomousWorldModelLifecycle(
        worldline=wl,
        reconstructor=recon,
        ledger=ledger_tok,
        scoring_pipeline=pipe,
        scene_store=ss,
    )
    _write_s2_scene(ss, scene_id="S2_TOK_1", acq_iso="2026-07-05T10:30:00+00:00")
    scope_hash = compute_domain_scope_hash(tid, fid, pid, geom_hash, "default")
    tok = LeaseClaimToken(
        scope_hash=scope_hash,
        owner_token="owner_tok_1",
        fencing_generation=7,
        expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
    )
    with patch("services.agribrain.world_model.canonical_worldline._now", return_value="2026-07-05T15:00:00+00:00"):
        rec = lc.run_cycle(
            tenant_id=tid,
            farm_id=fid,
            plot_id=pid,
            geometry_hash=geom_hash,
            polygon_geojson=poly,
            daily_weather=weather,
            as_of_time="2026-07-06T12:00:00+00:00",
            issue_next_forecasts=True,
            forecast_horizons_days=(7,),
            fencing_guard=tok,
            fencing_generation=7,
        )
    assert rec["fencing_generation"] == 7
    assert rec["admitted_scene_count"] == 1
    assert len(rec["next_cycle_issuances"]) >= 1

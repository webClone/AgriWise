"""Comprehensive tests for ASMAE V4-B, V4-C, and V4-E:
  - V4-B: AutonomousWorldModelLifecycle (pre-assimilation causal ordering, scene discovery/admission, idempotency, immutability)
  - V4-C: CausalInterventionEvaluator (counterfactual baselines, confounder auditing, bitemporal cutoff, anomalies)
  - V4-E: ControlledScientificLearner (input hygiene, sample floor, chronological split, held-out CRPS gate, shadow mode, rollback)
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import numpy as np
import pytest

from services.agribrain.geometry_contract import compute_geometry_hash
from services.agribrain.layer0.archive.raster_store import RasterStore
from services.agribrain.layer05_asmae.history.autonomous_lifecycle import (
    AutonomousLifecycleReceipt,
    AutonomousWorldModelLifecycle,
)
from services.agribrain.layer05_asmae.history.controlled_learning import (
    ControlledScientificLearner,
    LearningProposalReceipt,
    verify_rollback,
)
from services.agribrain.layer05_asmae.history.historical_state_reconstructor import (
    HistoricalStateReconstructor,
)
from services.agribrain.layer05_asmae.history.intervention_intelligence import (
    CausalInterventionEvaluator,
)
from services.agribrain.layer05_asmae.history.prospective_forecast_ledger import (
    ProspectiveForecastLedger,
)
from services.agribrain.world_model.canonical_worldline import (
    CanonicalWorldlineService,
    WorldlineEventProposal,
)


# ---------------------------------------------------------------------------
# Shared test helpers
# ---------------------------------------------------------------------------

class _LocalSceneStore:
    def __init__(self, base_dir: Path) -> None:
        self.base_dir = str(base_dir)
        base_dir.mkdir(parents=True, exist_ok=True)
        self.raster_store = RasterStore()


def _make_test_polygon() -> Dict[str, Any]:
    return {
        "type": "Feature",
        "properties": {},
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


def _write_s2_scene(
    scene_store: _LocalSceneStore,
    *,
    scene_id: str,
    acq_iso: str,
    base_ndvi: float,
    cloud_score: float = 0.03,
    valid_pixel_fraction: float = 0.98,
    quality_score: float = 0.96,
    sensor: str = "sentinel2",
    corrupt_nan: bool = False,
) -> Path:
    H_r, W_r = 24, 24
    dx = (2.660 - 2.655) / W_r
    dy = (36.512 - 36.507) / H_r
    transform = [2.655, dx, 0.0, 36.512, 0.0, -dy]
    yy, xx = np.meshgrid(np.linspace(-1.0, 1.0, H_r), np.linspace(-1.0, 1.0, W_r), indexing="ij")
    spatial_grad = 0.05 * xx - 0.03 * yy

    sdir = Path(scene_store.base_dir) / scene_id
    sdir.mkdir(parents=True, exist_ok=True)
    target_ndvi = np.clip(base_ndvi + spatial_grad, 0.15, 0.88)
    b04 = np.full((H_r, W_r), 0.08, dtype=np.float32)
    b08 = (b04 * (1.0 + target_ndvi) / np.maximum(0.05, 1.0 - target_ndvi)).astype(np.float32)
    b11 = (b08 * 0.62).astype(np.float32)
    scl = np.full((H_r, W_r), 4, dtype=np.int16)

    if corrupt_nan:
        b08[:, :] = np.nan

    rs = scene_store.raster_store
    rs.save_band(str(sdir / "B04.npz"), b04)
    rs.save_band(str(sdir / "B08.npz"), b08)
    rs.save_band(str(sdir / "B11.npz"), b11)
    rs.save_band(str(sdir / "SCL.npz"), scl)
    (sdir / "metadata.json").write_text(
        json.dumps({
            "scene_id": scene_id,
            "sensor": sensor,
            "source": sensor,
            "acquisition_datetime": acq_iso,
            "cloud_score": cloud_score,
            "valid_pixel_fraction": valid_pixel_fraction,
            "quality_score": quality_score,
            "crs": "EPSG:4326",
            "transform": transform,
            "width": W_r,
            "height": H_r,
        }),
        encoding="utf-8",
    )
    return sdir


def _commit_obs_event(
    wl: CanonicalWorldlineService,
    *,
    plot_id: str,
    tenant_id: str,
    geometry_hash: str,
    scene_id: str,
    source: str,
    acquired_at: str,
    committed_at: str,
    metrics: Dict[str, Any],
) -> Dict[str, Any]:
    c_hash = "sha256:" + hashlib.sha256(f"{plot_id}:{scene_id}:{acquired_at}".encode("utf-8")).hexdigest()
    proposal = WorldlineEventProposal(
        event_type="OBSERVATION_QUALIFIED",
        geometry_version=geometry_hash[:16],
        evidence_set_hash=c_hash,
        payload={
            "observation_qualified": {
                "schema_version": "observation_qualified_v1",
                "observation_role": "qualified_satellite_observation",
                "geometry_hash": geometry_hash,
                "scene_id": scene_id,
                "source": source,
                "product_level": "L2A",
                "acquisition_time": acquired_at,
                "cloud_score": 0.03,
                "quality_score": 0.96,
                "valid_pixel_fraction": 0.98,
                "raw_resolution_m": 10.0,
                "source_content_hash": c_hash,
                "metrics": metrics,
            }
        },
        model_version="asmae_archive_observation_v1",
        calibration_version="unassimilated_observation_v1",
        authority_contract_version="auth_copernicus_v1",
        authority_ref=f"stac_{source}",
        state_schema_version="observation_qualified_v1",
        observation_or_valid_time=acquired_at,
    )
    with patch("services.agribrain.world_model.canonical_worldline._now", return_value=committed_at):
        return wl.commit_proposal(
            plot_id=plot_id,
            proposal=proposal,
            tenant_id=tenant_id,
            namespace="default",
            effective_at=acquired_at,
        )


def _build_weather(start_day: str, num_days: int, *, rain_days: Dict[str, float] | None = None, tmax: float = 25.0, et0: float = 3.5) -> Dict[str, Dict[str, Any]]:
    rain_map = rain_days or {}
    d0 = datetime.fromisoformat(f"{start_day}T00:00:00+00:00").date()
    out: Dict[str, Dict[str, Any]] = {}
    for i in range(num_days):
        d = d0 + timedelta(days=i)
        d_str = d.isoformat()
        out[d_str] = {
            "precipitation_mm": float(rain_map.get(d_str, 0.0)),
            "precipitation": float(rain_map.get(d_str, 0.0)),
            "et0_mm": float(et0),
            "et0": float(et0),
            "temp_max_c": float(tmax),
            "temp_max": float(tmax),
            "temp_min": float(tmax - 11.0),
            "temp_mean_c": float(tmax - 5.5),
            "available_at": (d + timedelta(days=1)).isoformat() + "T00:00:00+00:00",
        }
    return out


# ===========================================================================
# 1. V4-B Tests: Autonomous Observation Lifecycle & Pre-Assimilation Ordering
# ===========================================================================

def test_v4b_pre_assimilation_causal_ordering_discovery_idempotency_and_immutability(tmp_path: Path):
    """V4-B: Discover/admit real .npz S2 scene, score +7d forecast BEFORE reconstruct(), verify idempotency & immutability."""
    poly = _make_test_polygon()
    geom_hash = compute_geometry_hash(poly)
    tenant_id = "tenant_v4b"
    farm_id = "farm_v4b"
    plot_id = "plot_v4b"

    scene_store = _LocalSceneStore(tmp_path / "scenes" / plot_id)
    wl = CanonicalWorldlineService(root=tmp_path / "wl", require_durable_anchor=False)
    ledger = ProspectiveForecastLedger(tmp_path / "ledger", require_worldline_proof=True)

    # Seed 2 historical scenes + weather prior to forecast issuance (2026-11-01)
    weather = _build_weather("2026-10-01", 65)
    for sid, acq_iso, ndvi in [
        ("S2_HIST_20261015", "2026-10-15T10:30:00+00:00", 0.54),
        ("S2_HIST_20261030", "2026-10-30T10:30:00+00:00", 0.58),
    ]:
        _write_s2_scene(scene_store, scene_id=sid, acq_iso=acq_iso, base_ndvi=ndvi)
        acq_dt = datetime.fromisoformat(acq_iso)
        _commit_obs_event(
            wl,
            plot_id=plot_id,
            tenant_id=tenant_id,
            geometry_hash=geom_hash,
            scene_id=sid,
            source="sentinel2",
            acquired_at=acq_iso,
            committed_at=(acq_dt + timedelta(hours=3)).isoformat(),
            metrics={"ndvi_mean": ndvi},
        )

    recon = HistoricalStateReconstructor(
        worldline=wl,
        checkpoint_root=tmp_path / "cp",
        scene_store=scene_store,
        n_ensemble=8,
    )
    init_recon = recon.reconstruct(
        plot_id=plot_id,
        geometry_hash=geom_hash,
        tenant_id=tenant_id,
        daily_weather=weather,
        polygon_geojson=poly,
        emit_worldline_posterior=False,
    )
    initial_cp_id = init_recon["tail_checkpoint_id"]
    assert initial_cp_id is not None

    # Issue a genuine +7d prospective forecast at 2026-11-01T12:00:00Z
    t_issue = "2026-11-01T12:00:00+00:00"
    q_init = recon.query_as_of(
        plot_id=plot_id,
        geometry_hash=geom_hash,
        valid_time_T=t_issue,
        knowledge_cutoff_K=t_issue,
        tenant_id=tenant_id,
        daily_weather=weather,
        polygon_geojson=poly,
        forecast_horizons_days=(7,),
    )
    fc7 = q_init["causal_forecasts"][0]
    iss_obj = ledger.record_forecast_issuance(
        forecast_id="fc_v4b_h7",
        plot_id=plot_id,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=geom_hash,
        issued_at=t_issue,
        knowledge_cutoff_time=t_issue,
        target_valid_time=fc7["target_valid_time"],
        target_window_start=fc7["target_window_start"],
        target_window_end=fc7["target_window_end"],
        issuance_cycle_id="cycle_init_v4b",
        horizon_days=7,
        model_version=q_init["model_version"],
        calibration_version=q_init["calibration_version"],
        state_schema_version="asmae_state_v1_13",
        input_manifest_hash=q_init["input_manifest_hash"],
        observation_lineage_hash=q_init["observation_lineage_hash"],
        crop_chronology_hash=q_init["crop_chronology_hash"],
        weather_lineage_hash=q_init["weather_lineage_hash"],
        specialist_config_hash=q_init["specialist_config_hash"],
        complete_model_state={"state_means": q_init["state_means"]},
        crop_posterior={"crop": "citrus", "crop_identity_verified": False},
        weather_forecast=fc7["weather_forecast"],
        channel_calibration=q_init["channel_calibration"],
        specialist_outputs={},
        bma_weights=fc7["bma_weights"],
        predicted_channels=fc7["predicted_channels"],
    )
    orig_record_sha256 = iss_obj.record_sha256
    orig_ndvi_pred = float(fc7["predicted_channels"]["ndvi"]["mean"])

    # Drop 1 brand-new valid real .npz S2 scene on +7d (2026-11-08) AND 3 invalid scenes (cloudy, mock, NaN)
    _write_s2_scene(
        scene_store,
        scene_id="S2_NEW_20261108",
        acq_iso="2026-11-08T10:30:00+00:00",
        base_ndvi=0.61,
    )
    _write_s2_scene(
        scene_store,
        scene_id="S2_BAD_CLOUDY",
        acq_iso="2026-11-08T10:35:00+00:00",
        base_ndvi=0.20,
        cloud_score=0.72,
    )
    _write_s2_scene(
        scene_store,
        scene_id="S2_BAD_MOCK",
        acq_iso="2026-11-08T10:40:00+00:00",
        base_ndvi=0.65,
        sensor="synthetic_mock",
    )
    _write_s2_scene(
        scene_store,
        scene_id="S2_BAD_NAN",
        acq_iso="2026-11-08T10:45:00+00:00",
        base_ndvi=0.60,
        corrupt_nan=True,
    )

    lifecycle = AutonomousWorldModelLifecycle(
        worldline=wl,
        reconstructor=recon,
        ledger=ledger,
        scene_store=scene_store,
    )

    # Spy on exact execution order: reconcile_with_worldline MUST execute strictly BEFORE reconstruct()
    call_order: List[str] = []
    orig_reconcile = ledger.reconcile_with_worldline
    orig_reconstruct = recon.reconstruct

    def _tracked_reconcile(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        call_order.append("reconcile_with_worldline")
        return orig_reconcile(*args, **kwargs)

    def _tracked_reconstruct(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        call_order.append("reconstruct")
        return orig_reconstruct(*args, **kwargs)

    with (
        patch.object(ledger, "reconcile_with_worldline", side_effect=_tracked_reconcile),
        patch.object(recon, "reconstruct", side_effect=_tracked_reconstruct),
    ):
        cycle_res = lifecycle.run_cycle(
            tenant_id=tenant_id,
            farm_id=farm_id,
            plot_id=plot_id,
            geometry_hash=geom_hash,
            polygon_geojson=poly,
            daily_weather=weather,
            issue_next_forecasts=True,
        )

    # Verify JSON-serializability & receipt cryptographic seal
    serialized = json.dumps(cycle_res)
    assert isinstance(serialized, str) and len(serialized) > 100
    receipt_obj = AutonomousLifecycleReceipt(**cycle_res)
    assert receipt_obj.verify_integrity() is True

    # Stage 1 & 2: Valid scene auto-discovered & admitted; 3 invalid scenes rejected cleanly
    assert cycle_res["discovered_scene_count"] == 4
    assert cycle_res["admitted_scene_count"] == 1
    assert cycle_res["rejected_scene_count"] == 3
    admitted_ev = cycle_res["stages"]["admit"]["admitted_events"][0]
    assert admitted_ev["scene_id"] == "S2_NEW_20261108"
    assert admitted_ev["source_content_hash"].startswith("sha256:")

    # Stage 3 & 4: CRITICAL CAUSAL ORDERING PROOF!
    assert call_order == ["reconcile_with_worldline", "reconstruct"]
    assert cycle_res["scored_before_assimilation"] is True
    assert cycle_res["stages"]["pre_assimilation_scoring"]["checkpoint_unchanged_during_scoring"] is True
    assert cycle_res["stages"]["pre_assimilation_scoring"]["all_scored_issued_before_obs_committed"] is True
    assert cycle_res["pre_assimilation_checkpoint_id"] == initial_cp_id
    assert cycle_res["post_assimilation_checkpoint_id"] is not None
    assert cycle_res["pre_assimilation_checkpoint_id"] != cycle_res["post_assimilation_checkpoint_id"]
    assert cycle_res["scored_now_count"] >= 2  # ndvi + ndmi scored on fc_v4b_h7!

    # Stage 5: Next-cycle live forecasts issued using server UTC clock (+7d, +14d, +30d)
    assert len(cycle_res["next_cycle_issuances"]) == 3
    assert cycle_res["stages"]["next_cycle_issuance"]["issued_at_server_utc"] is not None

    # Immutability proof: assimilation did NOT retroactively mutate scored forecast y_pred or record_sha256
    ndvi_score = next(r for r in cycle_res["scored_receipts"] if r["channel"] == "ndvi")
    assert ndvi_score["forecast_id"] == "fc_v4b_h7"
    assert ndvi_score["issuance_record_sha256"] == orig_record_sha256
    assert ndvi_score["y_pred"] == pytest.approx(orig_ndvi_pred, abs=1e-6)
    assert ndvi_score["worldline_verified"] is True

    chain_verify = ledger.verify_chain_integrity(
        plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geom_hash
    )
    assert chain_verify["chain_valid"] is True

    # Re-run cycle with no new valid scenes -> 100% idempotent, 0 duplicate scores or worldline commits
    wl_count_before = len(wl.load_all_events(plot_id=plot_id, tenant_id=tenant_id))
    cycle_res_2 = lifecycle.run_cycle(
        tenant_id=tenant_id,
        farm_id=farm_id,
        plot_id=plot_id,
        geometry_hash=geom_hash,
        polygon_geojson=poly,
        daily_weather=weather,
        issue_next_forecasts=False,
    )
    assert cycle_res_2["admitted_scene_count"] == 0
    assert cycle_res_2["scored_now_count"] == 0
    assert cycle_res_2["already_scored_skipped"] >= 2
    assert len(wl.load_all_events(plot_id=plot_id, tenant_id=tenant_id)) == wl_count_before


# ===========================================================================
# 2. V4-C Tests: Causal Event & Intervention Intelligence
# ===========================================================================

def test_v4c_clean_vs_rainfall_confounded_irrigation_and_bitemporal_cutoff():
    """V4-C: Clean irrigation vs 20mm rainfall-confounded irrigation + strict bitemporal pending cutoff."""
    evaluator = CausalInterventionEvaluator()

    # Trajectory around irrigation on 2026-07-10
    trajectory = [
        {
            "scene_id": "S2_01",
            "source": "sentinel2",
            "acquisition_time": "2026-07-02T10:30:00+00:00",
            "committed_at": "2026-07-02T12:00:00+00:00",
            "obs_channels": {"ndvi": 0.51, "ndmi": 0.12},
            "posterior_state_means": {"vigor": 0.52, "root_zone_water": 0.28, "canopy_water": 0.30},
        },
        {
            "scene_id": "S2_02",
            "source": "sentinel2",
            "acquisition_time": "2026-07-09T10:30:00+00:00",
            "committed_at": "2026-07-09T12:00:00+00:00",
            "obs_channels": {"ndvi": 0.50, "ndmi": 0.11},
            "posterior_state_means": {"vigor": 0.50, "root_zone_water": 0.25, "canopy_water": 0.29},
        },
        {
            "scene_id": "S2_03",
            "source": "sentinel2",
            "acquisition_time": "2026-07-17T10:30:00+00:00",
            "committed_at": "2026-07-17T12:00:00+00:00",
            "obs_channels": {"ndvi": 0.58, "ndmi": 0.21},
            "posterior_state_means": {"vigor": 0.59, "root_zone_water": 0.33, "canopy_water": 0.38},
        },
    ]
    mgmt = [
        {
            "event_id": "irr_001",
            "type": "irrigation",
            "status": "applied",
            "timestamp": "2026-07-10T06:00:00+00:00",
            "known_from": "2026-07-10T07:00:00+00:00",
            "amount_mm": 25.0,
        }
    ]

    # Case A: Dry weather (no rainfall confounder) -> consistent_with_positive_response, still NO causal proof!
    dry_weather = _build_weather("2026-06-25", 35, rain_days={}, tmax=30.0, et0=4.5)
    clean_res = evaluator.evaluate_interventions_and_events(
        trajectory=trajectory,
        daily_weather=dry_weather,
        management_events=mgmt,
        valid_time_T="2026-07-25T00:00:00+00:00",
        knowledge_cutoff_K="2026-07-25T00:00:00+00:00",
    )
    assert clean_res["contract_version"] == "asmae_intervention_intelligence_v4"
    assert len(clean_res["evaluated_interventions"]) == 1
    ev_clean = clean_res["evaluated_interventions"][0]
    assert ev_clean["epistemic_class"] == "agronomic_event_confirmed"
    assert ev_clean["observed_delta"]["ndvi"] == pytest.approx(0.08, abs=1e-5)
    assert ev_clean["observed_delta"]["ndmi"] == pytest.approx(0.10, abs=1e-5)
    assert ev_clean["expected_no_intervention_delta"]["ndvi"] < 0.0  # drying without irrigation
    assert ev_clean["counterfactual_excess_delta"]["ndvi"] > 0.08
    assert ev_clean["counterfactual_excess_delta"]["ndmi"] > 0.10
    assert "co_occurring_rainfall_confounder" not in ev_clean["confounders_detected"]
    assert "no_untreated_control_plot_counterfactual" in ev_clean["confounders_detected"]
    assert ev_clean["causal_evidence_tier"] == "QUASI_EXPERIMENTAL_PRE_POST_UNCONFOUNDED"
    assert ev_clean["hypothesis_verdict"] == "consistent_with_positive_response"
    assert ev_clean["causal_proof_claimed"] is False
    assert ev_clean["consistency_is_not_proof"] is True

    # Case B: Co-occurring 20mm rainfall on 2026-07-12 -> confounded_ambiguous!
    rainy_weather = _build_weather("2026-06-25", 35, rain_days={"2026-07-12": 20.0}, tmax=28.0, et0=4.0)
    conf_res = evaluator.evaluate_interventions_and_events(
        trajectory=trajectory,
        daily_weather=rainy_weather,
        management_events=mgmt,
        valid_time_T="2026-07-25T00:00:00+00:00",
        knowledge_cutoff_K="2026-07-25T00:00:00+00:00",
    )
    ev_conf = conf_res["evaluated_interventions"][0]
    assert "co_occurring_rainfall_confounder" in ev_conf["confounders_detected"]
    assert ev_conf["causal_evidence_tier"] == "OBSERVATIONAL_HYPOTHESIS_ONLY"
    assert ev_conf["hypothesis_verdict"] == "confounded_ambiguous"
    assert ev_conf["causal_proof_claimed"] is False
    assert ev_conf["consistency_is_not_proof"] is True
    # Heavy rainfall pulse (>= 15mm) also detected as meteorological forcing shock
    rain_shocks = [s for s in conf_res["meteorological_shocks"] if s["shock_type"] == "heavy_rainfall_pulse"]
    assert len(rain_shocks) == 1
    assert rain_shocks[0]["epistemic_class"] == "meteorological_forcing_reanalysis"

    # Case C: Bitemporal cutoff BEFORE post-event observation (T = 2026-07-12, while S2_03 is 2026-07-17)
    # Must NOT leak S2_03 -> pending_followup_observations!
    early_res = evaluator.evaluate_interventions_and_events(
        trajectory=trajectory,
        daily_weather=dry_weather,
        management_events=mgmt,
        valid_time_T="2026-07-12T00:00:00+00:00",
        knowledge_cutoff_K="2026-07-12T00:00:00+00:00",
    )
    ev_early = early_res["evaluated_interventions"][0]
    assert ev_early["post_event_obs"] == {}
    assert ev_early["hypothesis_verdict"] == "pending_followup_observations"
    assert early_res["summary_counts"]["filtered_trajectory_steps"] == 2  # S2_03 strictly excluded!


def test_v4c_meteorological_shocks_and_unexplained_biophysical_anomalies():
    """V4-C: Detects heatwave (>=35C), extended dry spell (>=14d), and unexplained biophysical state anomalies."""
    evaluator = CausalInterventionEvaluator()

    weather = _build_weather("2026-08-01", 20, rain_days={}, tmax=37.5, et0=5.5)
    trajectory = [
        {
            "scene_id": "S2_A1",
            "source": "sentinel2",
            "acquisition_time": "2026-08-02T10:30:00+00:00",
            "committed_at": "2026-08-02T12:00:00+00:00",
            "obs_channels": {"ndvi": 0.62, "ndmi": 0.22},
            "posterior_state_means": {"vigor": 0.64, "root_zone_water": 0.34, "canopy_water": 0.30},
        },
        {
            "scene_id": "S2_A2",
            "source": "sentinel2",
            "acquisition_time": "2026-08-12T10:30:00+00:00",
            "committed_at": "2026-08-12T12:00:00+00:00",
            "obs_channels": {"ndvi": 0.49, "ndmi": 0.14},
            "posterior_state_means": {"vigor": 0.52, "root_zone_water": 0.26, "canopy_water": 0.28},
        },
        {
            "scene_id": "S2_A3",
            "source": "sentinel2",
            "acquisition_time": "2026-08-18T10:30:00+00:00",
            "committed_at": "2026-08-18T12:00:00+00:00",
            "obs_channels": {"ndvi": 0.52, "ndmi": 0.25},
            "posterior_state_means": {"vigor": 0.53, "root_zone_water": 0.27, "canopy_water": 0.37},
        },
    ]

    res = evaluator.evaluate_interventions_and_events(
        trajectory=trajectory,
        daily_weather=weather,
        management_events=[],
        valid_time_T="2026-08-22T00:00:00+00:00",
        knowledge_cutoff_K="2026-08-22T00:00:00+00:00",
    )

    shock_types = {s["shock_type"] for s in res["meteorological_shocks"]}
    assert "heatwave_episode" in shock_types
    assert "extended_dry_spell" in shock_types
    assert all(s["epistemic_class"] == "meteorological_forcing_reanalysis" for s in res["meteorological_shocks"])

    anom_types = {a["anomaly_type"] for a in res["detected_anomalies"]}
    assert {"rapid_vigor_drop", "root_zone_water_depletion", "canopy_water_surge"}.issubset(anom_types)
    assert all(a["epistemic_class"] == "model_hypothesis" for a in res["detected_anomalies"])
    assert all(a["causal_proof_claimed"] is False for a in res["detected_anomalies"])


# ===========================================================================
# 3. V4-E Tests: Controlled Scientific Learning
# ===========================================================================

def _make_verified_score(
    idx: int,
    *,
    y_obs: float,
    y_pred: float,
    pred_sigma: float,
    y_pers: float | None = 0.50,
    worldline_verified: bool = True,
    observation_source: str = "sentinel2",
    expert_errors: Dict[str, float] | None = None,
    channel: str = "ndvi",
    crop_season_id: str = "citrus_2026",
    observation_event_id: str | None = None,
) -> Dict[str, Any]:
    dt = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc) + timedelta(days=idx * 5)
    rec: Dict[str, Any] = {
        "score_id": f"sc_{idx:03d}",
        "forecast_id": f"fc_{idx:03d}",
        "observation_event_id": observation_event_id or f"obs_ev_{idx:03d}",
        "model_version": "asmae_hist_recon_v1",
        "channel": channel,
        "crop_season_id": crop_season_id,
        "observed_at": dt.isoformat(),
        "obs_committed_at": (dt + timedelta(hours=2)).isoformat(),
        "scored_at": (dt + timedelta(hours=3)).isoformat(),
        "worldline_verified": worldline_verified,
        "prospective_qualification_eligible": True,
        "issuance_authority_mode": "LIVE_SERVER_CLOCK_PROSPECTIVE",
        "baseline_frozen_at_issuance": True,
        "verification_mode": "canonical_worldline_verified" if worldline_verified else "caller_supplied_unverified",
        "observation_source": observation_source,
        "y_obs": y_obs,
        "y_pred": y_pred,
        "pred_sigma": pred_sigma,
        "y_pers": y_pers,
    }
    if expert_errors is not None:
        rec["expert_errors"] = expert_errors
    return rec


def test_v4e_sample_floor_and_strict_input_hygiene():
    """V4-E: Below min_verified_samples -> WITHHELD_INSUFFICIENT_EVIDENCE; unverified/mock/in-sample ignored."""
    learner = ControlledScientificLearner()
    init_weights = {"asmae_causal_calibrated": 0.6, "water_balance": 0.2, "phenology_memory": 0.2}

    # 10 genuine verified scores + 10 unverified/bad scores + 5 in-sample residuals -> only 10 eligible (< 15!)
    verified_10 = [
        _make_verified_score(i, y_obs=0.60, y_pred=0.56, pred_sigma=0.03)
        for i in range(10)
    ]
    unverified_10 = [
        _make_verified_score(20 + i, y_obs=0.60, y_pred=0.50, pred_sigma=0.02, worldline_verified=False)
        for i in range(5)
    ] + [
        _make_verified_score(30 + i, y_obs=0.60, y_pred=0.50, pred_sigma=0.02, y_pers=None)
        for i in range(3)
    ] + [
        _make_verified_score(40 + i, y_obs=0.60, y_pred=0.50, pred_sigma=0.02, observation_source="synthetic_mock")
        for i in range(2)
    ]
    in_sample_5 = [
        {
            "acquisition_time": "2026-05-01T10:00:00+00:00",
            "y_obs": 0.60,
            "y_pred": 0.59,
            "pred_sigma": 0.02,
            "is_in_sample": True,
            "is_out_of_sample": False,
        }
        for _ in range(5)
    ]

    res = learner.propose_controlled_update(
        current_bma_weights=init_weights,
        current_q_scale=1.0,
        current_r_scale=1.0,
        prospective_score_receipts=verified_10 + unverified_10,
        historical_walkforward_residuals=in_sample_5,
        min_verified_samples=15,
    )
    assert res["status"] == "WITHHELD_INSUFFICIENT_EVIDENCE"
    assert res["parameters_updated"] is False
    assert res["production_promotion_blocked"] is True
    assert res["eligible_sample_count"] == 10
    assert res["ignored_unverified_count"] == 15
    assert res["candidate_parameters"] == res["previous_parameters"]
    assert res["previous_parameter_hash"] == res["candidate_parameter_hash"]
    assert any("insufficient_verified_samples" in r for r in res["block_reasons"])


def test_v4e_underdispersed_gain_shadow_mode_bounded_step_and_rollback():
    """V4-E: Under-dispersed verified scores improve held-out CRPS -> CANDIDATE_SHADOW_ONLY, bounded <=15% step, deterministic rollback."""
    learner = ControlledScientificLearner()
    init_weights = {
        "asmae_causal_calibrated": 0.40,
        "water_balance": 0.30,
        "phenology_memory": 0.30,
    }

    # 20 chronologically ordered verified scores:
    # Under-dispersed (sigma=0.03, |err| ~ 0.032-0.048 -> mean z^2 ~ 1.8)
    # After bounded +15% Q / +7.5% R scaling (~1.1275x sigma -> ~0.034):
    # - CRPS strictly improves on held-out tail
    # - Held-out coverage_1sigma lands ~0.67 (inside [0.50, 0.90]) and coverage_2sigma == 1.0 (>= 0.80)
    # - Expert "asmae_causal_calibrated" has lowest error so BMA weight shifts toward it (<= 0.15 step, >= 0.05 floor)
    err_pattern = [0.036, -0.042, 0.030, -0.048, 0.062, -0.040, 0.028, -0.064, 0.035, -0.044]
    scores: List[Dict[str, Any]] = []
    for i in range(20):
        base_err = err_pattern[i % len(err_pattern)]
        y_obs = 0.60
        # For held-out tail (last 6): errors [0.028, -0.031, 0.033, -0.032, 0.046, -0.048]
        # Wait: let's design expert errors so baseline BMA error matches base_err and expert 1 is clearly sharper!
        exp_errs = {
            "asmae_causal_calibrated": base_err * 0.45,
            "water_balance": base_err * 1.35,
            "phenology_memory": base_err * 1.45,
        }
        bma_err_base = sum(init_weights[k] * exp_errs[k] for k in init_weights)
        scores.append(
            _make_verified_score(
                i,
                y_obs=y_obs,
                y_pred=y_obs + bma_err_base,
                pred_sigma=0.030,
                expert_errors=exp_errs,
            )
        )

    # 1. plot_qualified=False -> CANDIDATE_SHADOW_ONLY with production_promotion_blocked=True
    shadow_res = learner.propose_controlled_update(
        current_bma_weights=init_weights,
        current_q_scale=1.0,
        current_r_scale=1.0,
        prospective_score_receipts=scores,
        min_verified_samples=15,
        max_relative_step=0.15,
        heldout_validation_fraction=0.30,
        plot_qualified=False,
    )
    assert shadow_res["status"] == "CANDIDATE_SHADOW_ONLY"
    assert shadow_res["parameters_updated"] is True
    assert shadow_res["production_promotion_blocked"] is True
    assert shadow_res["heldout_metrics"]["candidate_crps"] < shadow_res["heldout_metrics"]["baseline_crps"]
    assert shadow_res["heldout_metrics"]["candidate_rmse"] <= shadow_res["heldout_metrics"]["baseline_rmse"] + 1e-6
    assert 0.50 <= shadow_res["heldout_metrics"]["candidate_coverage_1sigma"] <= 0.90
    assert shadow_res["heldout_metrics"]["candidate_coverage_2sigma"] >= 0.80

    # Bounded <= 15% step & BMA invariants
    cand_p = shadow_res["candidate_parameters"]
    assert 1.0 < cand_p["q_scale"] <= 1.15 + 1e-9
    assert 1.0 < cand_p["r_scale"] <= 1.15 + 1e-9
    assert sum(cand_p["bma_weights"].values()) == pytest.approx(1.0, abs=1e-6)
    for exp_k, w_val in cand_p["bma_weights"].items():
        assert w_val >= 0.05 - 1e-9
        assert abs(w_val - init_weights[exp_k]) <= 0.15 + 1e-6
    assert cand_p["bma_weights"]["asmae_causal_calibrated"] > init_weights["asmae_causal_calibrated"]

    # Receipt SHA-256 verification
    rec_obj = LearningProposalReceipt(
        **{**shadow_res, "block_reasons": tuple(shadow_res["block_reasons"])}
    )
    assert rec_obj.verify_integrity() is True

    # Deterministic rollback verification
    rb_check = verify_rollback(shadow_res)
    assert rb_check["rollback_verified"] is True
    assert rb_check["restored_parameter_hash"] == shadow_res["previous_parameter_hash"]
    assert rb_check["restored_parameters"]["q_scale"] == pytest.approx(1.0)
    assert rb_check["restored_parameters"]["bma_weights"]["asmae_causal_calibrated"] == pytest.approx(0.40)

    # Tampered rollback parameters MUST fail verification
    bad_rb = ControlledScientificLearner.verify_rollback(
        shadow_res,
        restored_bma_weights=cand_p["bma_weights"],
        restored_q_scale=cand_p["q_scale"],
        restored_r_scale=cand_p["r_scale"],
    )
    assert bad_rb["rollback_verified"] is False

    # 2. plot_qualified=True -> APPROVED_DIAGNOSTIC_CANDIDATE with production_promotion_blocked=False
    approved_res = learner.propose_controlled_update(
        current_bma_weights=init_weights,
        current_q_scale=1.0,
        current_r_scale=1.0,
        prospective_score_receipts=scores,
        min_verified_samples=15,
        max_relative_step=0.15,
        heldout_validation_fraction=0.30,
        plot_qualified=True,
    )
    assert approved_res["status"] == "APPROVED_DIAGNOSTIC_CANDIDATE"
    assert approved_res["parameters_updated"] is True
    assert approved_res["production_promotion_blocked"] is False
    assert approved_res["block_reasons"] == []


def test_v4e_degrading_update_rejected_on_heldout_tail():
    """V4-E: Candidate trained on early prefix that degrades held-out CRPS/RMSE -> REJECTED_NO_OUT_OF_SAMPLE_GAIN."""
    learner = ControlledScientificLearner()
    init_weights = {"expert_a": 0.50, "expert_b": 0.50}

    # First 14 records (train): strongly under-dispersed (|err|=0.09 vs sigma=0.03) & expert_a accurate
    # Last 6 records (held-out tail): regime shift -> super tight errors (|err|=0.005 vs sigma=0.05) & expert_b accurate!
    # Therefore train proposes inflating Q/R and boosting expert_a, which DEGRADES held-out CRPS & RMSE!
    scores: List[Dict[str, Any]] = []
    for i in range(14):
        scores.append(
            _make_verified_score(
                i,
                y_obs=0.60,
                y_pred=0.51,
                pred_sigma=0.03,
                expert_errors={"expert_a": 0.01, "expert_b": 0.17},
            )
        )
    for i in range(14, 20):
        scores.append(
            _make_verified_score(
                i,
                y_obs=0.60,
                y_pred=0.595,
                pred_sigma=0.05,
                expert_errors={"expert_a": 0.14, "expert_b": 0.005},
            )
        )

    res = learner.propose_controlled_update(
        current_bma_weights=init_weights,
        current_q_scale=1.0,
        current_r_scale=1.0,
        prospective_score_receipts=scores,
        min_verified_samples=15,
        max_relative_step=0.15,
        heldout_validation_fraction=0.30,
        plot_qualified=True,
    )
    assert res["status"] == "REJECTED_NO_OUT_OF_SAMPLE_GAIN"
    assert res["parameters_updated"] is False
    assert res["production_promotion_blocked"] is True
    assert res["effective_parameters"] == res["previous_parameters"]
    assert res["heldout_metrics"]["candidate_crps"] >= res["heldout_metrics"]["baseline_crps"]
    assert len(res["block_reasons"]) >= 1


# ===========================================================================
# 4. V4.1 Operational Convergence Regression Tests (V4-P1-01 .. V4-P1-06 + V4.1-D)
# ===========================================================================

def _signed_v41_headers(
    method: str,
    path: str,
    plot_id: str,
    tenant_id: str,
    farm_id: str,
    *,
    query_pairs: List[tuple[str, str]] | None = None,
    body_bytes: bytes = b"",
) -> Dict[str, str]:
    import time
    import uuid
    from services.agribrain.app.internal_service_auth import compute_request_signature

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


def test_v41_p1_01_fastapi_autonomous_cycle_and_scheduler_status_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V4-P1-01 + V4.1-C: Authenticated HTTP POST /v2/plots/{plot_id}/autonomous-cycle executes cleanly without TypeError."""
    from fastapi.testclient import TestClient
    from services.agribrain.app import main as main_mod
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer0.asmae_scene_products import scene_product_store as sps_mod

    artifacts_dir = tmp_path / "artifacts_v41_http"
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

    tenant_id = "tenant_v41_http"
    farm_id = "farm_v41_http"
    plot_id = "plot_v41_http"
    poly = _make_test_polygon()
    geom_hash = compute_geometry_hash(poly)

    # Create scoped report & weather cache so _resolve_plot_world_model_runtime resolves geometry + weather cleanly
    rpt_dir = artifacts_dir / "archive_pilot_reports" / tenant_id / farm_id / plot_id
    rpt_dir.mkdir(parents=True, exist_ok=True)
    (rpt_dir / "historical_state_intelligence_summary.json").write_text(
        json.dumps({
            "tenant_id": tenant_id,
            "farm_id": farm_id,
            "plot_id": plot_id,
            "geometry_hash": geom_hash,
            "polygon_geojson": poly,
        }),
        encoding="utf-8",
    )
    wx = _build_weather("2026-10-01", 65)
    (rpt_dir / "historical_weather_cache.json").write_text(
        json.dumps({
            "scope_binding": {
                "tenant_id": tenant_id,
                "farm_id": farm_id,
                "plot_id": plot_id,
                "geometry_hash": geom_hash,
            },
            "daily_weather": wx,
        }),
        encoding="utf-8",
    )

    store = _IsolatedSceneProductStore(plot_id)
    _write_s2_scene(store, scene_id="S2_HTTP_01", acq_iso="2026-11-01T10:30:00+00:00", base_ndvi=0.55)
    _write_s2_scene(store, scene_id="S2_HTTP_02", acq_iso="2026-11-08T10:30:00+00:00", base_ndvi=0.59)

    client = TestClient(main_mod.app)

    # 1. discover_from_scene_store=True -> HTTP 200 (previously HTTP 500 TypeError!)
    body1 = json.dumps({"discover_from_scene_store": True, "issue_next_forecasts": True}).encode("utf-8")
    path_cycle = f"/v2/plots/{plot_id}/autonomous-cycle"
    resp1 = client.post(
        path_cycle,
        content=body1,
        headers={
            "Content-Type": "application/json",
            **_signed_v41_headers("POST", path_cycle, plot_id, tenant_id, farm_id, body_bytes=body1),
        },
    )
    assert resp1.status_code == 200, resp1.text
    d1 = resp1.json()
    assert d1["discovered_scene_count"] == 2
    assert d1["admitted_scene_count"] == 2
    assert d1["scored_before_assimilation"] is True
    assert d1["scheduler_status"] == "COMPLETED"
    assert str(d1["scheduler_cycle_id"]).startswith("sched_")
    assert len(d1["next_cycle_issuances"]) == 3

    # 2. discover_from_scene_store=False -> skips local scan cleanly with HTTP 200
    body2 = json.dumps({"discover_from_scene_store": False, "issue_next_forecasts": False}).encode("utf-8")
    resp2 = client.post(
        path_cycle,
        content=body2,
        headers={
            "Content-Type": "application/json",
            **_signed_v41_headers("POST", path_cycle, plot_id, tenant_id, farm_id, body_bytes=body2),
        },
    )
    assert resp2.status_code == 200, resp2.text
    d2 = resp2.json()
    assert d2["discovered_scene_count"] == 0
    assert d2["stages"]["discover"]["discovery_skipped_reason"] == "discover_from_scene_store_disabled"

    # 3. GET /v2/asmae/scheduler/status scoped to tenant_id
    path_sched = "/v2/asmae/scheduler/status"
    resp_sched = client.get(
        f"{path_sched}?plot_id={plot_id}",
        headers=_signed_v41_headers(
            "GET", path_sched, plot_id, tenant_id, farm_id, query_pairs=[("plot_id", plot_id)],
        ),
    )
    assert resp_sched.status_code == 200, resp_sched.text
    sched = resp_sched.json()
    assert sched["sqlite_wal_mode"] is True
    assert sched["completed_count"] >= 2
    assert sched["registered_plot_count"] == 1


def test_v41_p1_02_p1_03_autonomous_admission_rejects_missing_metadata_and_issuance_strict_weather(
    tmp_path: Path,
) -> None:
    """V4-P1-02 & V4-P1-03: Autonomous admission rejects missing optical cloud/SCL (no favorable 0.0/1.0 defaults) and Stage 5 uses canonical issuance with strict_weather_availability."""
    tenant_id = "tenant_v41_strict"
    farm_id = "farm_v41_strict"
    plot_id = "plot_v41_strict"
    poly = _make_test_polygon()
    geom_hash = compute_geometry_hash(poly)

    wl = CanonicalWorldlineService(root=tmp_path / "wl", require_durable_anchor=False)
    scene_store = _LocalSceneStore(tmp_path / "scenes" / plot_id)
    recon = HistoricalStateReconstructor(
        worldline=wl, checkpoint_root=tmp_path / "cp", scene_store=scene_store,
    )
    ledger = ProspectiveForecastLedger(tmp_path / "ledger", require_worldline_proof=True)

    # Create an S2 scene with NO cloud_score, NO SCL.npz, NO CLM.npz -> V4.1 MUST REJECT (no 0.0/1.0 defaults!)
    bad_dir = Path(scene_store.base_dir) / "S2_MISSING_CLOUD_META.SAFE"
    bad_dir.mkdir(parents=True, exist_ok=True)
    b04 = np.full((6, 6), 0.12, dtype=np.float32)
    b08 = np.full((6, 6), 0.45, dtype=np.float32)
    np.savez_compressed(bad_dir / "B04.npz", data=b04)
    np.savez_compressed(bad_dir / "B08.npz", data=b08)
    (bad_dir / "metadata.json").write_text(
        json.dumps({
            "scene_id": "S2_MISSING_CLOUD_META",
            "provider_product_id": "S2_MISSING_CLOUD_META",
            "sensor": "sentinel2",
            "source": "sentinel2",
            "acquisition_datetime": "2026-11-01T10:30:00+00:00",
            "crs": "EPSG:4326",
            "resolution_m": 10.0,
        }),
        encoding="utf-8",
    )
    # Also write 1 valid scene with complete authoritative metadata
    _write_s2_scene(scene_store, scene_id="S2_VALID_STRICT", acq_iso="2026-11-05T10:30:00+00:00", base_ndvi=0.58)

    lifecycle = AutonomousWorldModelLifecycle(
        worldline=wl, reconstructor=recon, ledger=ledger, scene_store=scene_store,
    )

    # Weather WITHOUT available_at -> strict_weather_availability=True must exclude weather records rather than failing open
    wx_no_avail = {
        "2026-11-01": {"tmin_c": 12.0, "tmax_c": 26.0, "precip_mm": 0.0, "et0_mm": 4.0},
        "2026-11-05": {"tmin_c": 12.0, "tmax_c": 26.0, "precip_mm": 0.0, "et0_mm": 4.0},
    }
    res = lifecycle.run_cycle(
        tenant_id=tenant_id,
        farm_id=farm_id,
        plot_id=plot_id,
        geometry_hash=geom_hash,
        polygon_geojson=poly,
        daily_weather=wx_no_avail,
        issue_next_forecasts=True,
        strict_weather_availability=True,
    )
    assert res["admitted_scene_count"] == 1
    assert res["rejected_scene_count"] == 1
    rej_reason = res["stages"]["admit"]["rejected_scenes"][0]["reason"]
    assert "missing_mandatory_authoritative_qualification_metadata" in rej_reason
    # Stage 5 delegated to CanonicalForecastIssuanceService with strict_weather_availability=True
    iss_stage = res["stages"]["next_cycle_issuance"]
    assert iss_stage["strict_weather_availability"] is True
    assert iss_stage["weather_provenance_summary"].get("strict_causal_availability") is True
    assert iss_stage["weather_provenance_summary"].get("days_used", 0) == 0


def test_v41_p1_05_intervention_epistemic_taxonomy_fail_closed_and_rct_gate() -> None:
    """V4-P1-05: Missing status never defaults to applied; missing timestamps fail closed; bare RCT flag never grants causal proof."""
    evaluator = CausalInterventionEvaluator()
    weather_with_avail = _build_weather("2026-06-25", 35, rain_days={}, tmax=30.0, et0=4.5)
    # Add one weather day WITHOUT available_at -> must be excluded under strict_bitemporal=True
    weather_with_avail["2026-07-12"] = {"tmin_c": 15.0, "tmax_c": 29.0, "precip_mm": 30.0, "et0_mm": 3.0}

    traj = [
        {
            "scene_id": "S2_T1",
            "source": "sentinel2",
            "acquisition_time": "2026-07-09T10:30:00+00:00",
            "committed_at": "2026-07-09T12:00:00+00:00",
            "obs_channels": {"ndvi": 0.50, "ndmi": 0.11},
            "posterior_state_means": {"vigor": 0.50, "root_zone_water": 0.25, "canopy_water": 0.29},
        },
        {
            "scene_id": "S2_T2",
            "source": "sentinel2",
            "acquisition_time": "2026-07-17T10:30:00+00:00",
            "committed_at": "2026-07-17T12:00:00+00:00",
            "obs_channels": {"ndvi": 0.58, "ndmi": 0.21},
            "posterior_state_means": {"vigor": 0.59, "root_zone_water": 0.33, "canopy_water": 0.38},
        },
        # Trajectory step WITHOUT committed_at -> must be excluded under strict_bitemporal=True
        {
            "scene_id": "S2_UNCOMMITTED",
            "source": "sentinel2",
            "acquisition_time": "2026-07-18T10:30:00+00:00",
            "obs_channels": {"ndvi": 0.90, "ndmi": 0.50},
            "posterior_state_means": {"vigor": 0.90, "root_zone_water": 0.50, "canopy_water": 0.50},
        },
    ]
    mgmt = [
        # 1. Missing status -> MUST NOT default to applied!
        {"event_id": "irr_no_status", "type": "irrigation", "timestamp": "2026-07-10T06:00:00+00:00", "known_from": "2026-07-10T07:00:00+00:00"},
        # 2. Missing knowledge timestamp -> MUST be excluded under strict_bitemporal=True!
        {"event_id": "irr_no_known_from", "type": "irrigation", "status": "applied", "timestamp": "2026-07-10T06:00:00+00:00"},
        # 3. Confirmed with explicit status + known_from
        {"event_id": "irr_confirmed", "type": "irrigation", "status": "confirmed", "timestamp": "2026-07-10T06:00:00+00:00", "known_from": "2026-07-10T07:00:00+00:00", "amount_mm": 25.0},
    ]

    # Bare is_randomized_control_trial=True boolean WITHOUT protocol metadata MUST NOT claim causal proof!
    res_bare = evaluator.evaluate_interventions_and_events(
        trajectory=traj,
        daily_weather=weather_with_avail,
        management_events=mgmt,
        valid_time_T="2026-07-25T00:00:00+00:00",
        knowledge_cutoff_K="2026-07-25T00:00:00+00:00",
        control_plot_data={"is_randomized_control_trial": True},
        strict_bitemporal=True,
    )
    assert len(res_bare["evaluated_interventions"]) == 1
    assert res_bare["evaluated_interventions"][0]["event_id"] == "irr_confirmed"
    assert res_bare["evaluated_interventions"][0]["causal_proof_claimed"] is False
    assert res_bare["evaluated_interventions"][0]["epistemic_classification"] == "consistent"
    assert "unverified_rct_flag_rejected" in res_bare["evaluated_interventions"][0]["confounders_detected"]
    assert res_bare["summary_counts"]["filtered_trajectory_steps"] == 2
    assert len(res_bare["unconfirmed_or_inferred_events"]) == 1
    assert res_bare["unconfirmed_or_inferred_events"][0]["epistemic_classification"] == "inferred"
    excl_mgmt = [e for e in res_bare["excluded_bitemporal_events"] if e.get("record_type") == "management_event"]
    excl_reasons = {e.get("reason") for e in res_bare["excluded_bitemporal_events"]}
    assert len(excl_mgmt) == 1
    assert "missing_committed_at" in excl_reasons
    assert "missing_available_at" in excl_reasons
    assert set(res_bare["summary_counts"]["by_epistemic_classification"].keys()) == {
        "detected", "inferred", "consistent", "confirmed", "causally_validated",
    }

    # Verified experimental protocol metadata -> causally_validated
    res_rct = evaluator.evaluate_interventions_and_events(
        trajectory=traj,
        daily_weather=weather_with_avail,
        management_events=[mgmt[2]],
        valid_time_T="2026-07-25T00:00:00+00:00",
        knowledge_cutoff_K="2026-07-25T00:00:00+00:00",
        control_plot_data={
            "is_randomized_control_trial": True,
            "rct_protocol_id": "RCT-MITIDJA-2026-01",
            "randomization_assignment_hash": "sha256:" + ("a" * 64),
            "untreated_control_plot_id": "plot_ctrl_01",
            "control_worldline_verified": True,
            "independent_audit_ref": "audit_cert_2026_07",
        },
        strict_bitemporal=True,
    )
    assert res_rct["evaluated_interventions"][0]["causal_proof_claimed"] is True
    assert res_rct["evaluated_interventions"][0]["epistemic_classification"] == "causally_validated"


def test_v41_p1_06_learning_admission_contract_dedup_validation_reuse_and_sequential_replay() -> None:
    """V4-P1-06 & V4.1-D: Strict dataset admission contract, obs deduplication, validation-reuse blocking & real sequential EnKF/KNKF+BMA replay."""
    learner = ControlledScientificLearner()
    init_weights = {"asmae_causal_calibrated": 0.40, "water_balance": 0.30, "phenology_memory": 0.30}
    err_pattern = [0.036, -0.042, 0.030, -0.048, 0.062, -0.040, 0.028, -0.064, 0.035, -0.044]
    scores: List[Dict[str, Any]] = []
    for i in range(20):
        base_err = err_pattern[i % len(err_pattern)]
        exp_errs = {
            "asmae_causal_calibrated": base_err * 0.45,
            "water_balance": base_err * 1.35,
            "phenology_memory": base_err * 1.45,
        }
        bma_err_base = sum(init_weights[k] * exp_errs[k] for k in init_weights)
        scores.append(
            _make_verified_score(
                i, y_obs=0.60, y_pred=0.60 + bma_err_base, pred_sigma=0.030, expert_errors=exp_errs,
            )
        )

    # Duplicate forecast targeting same realized observation (obs_ev_005, ndvi) -> MUST be deduplicated!
    dup_score = dict(scores[5])
    dup_score["forecast_id"] = "fc_dup_same_obs"
    # Historical residual MISSING is_out_of_sample -> MUST be rejected!
    missing_oos = {
        "observation_event_id": "hist_missing_oos",
        "channel": "ndvi",
        "crop_season_id": "citrus_2025",
        "acquisition_time": "2025-06-01T10:00:00+00:00",
        "y_obs": 0.55,
        "y_pred": 0.52,
        "pred_sigma": 0.03,
    }
    res1 = learner.propose_controlled_update(
        current_bma_weights=init_weights,
        current_q_scale=1.0,
        current_r_scale=1.0,
        prospective_score_receipts=scores + [dup_score],
        historical_walkforward_residuals=[missing_oos],
        min_verified_samples=15,
        plot_qualified=False,
    )
    assert res1["execution_mode"] == "REDUCED_ORDER_SCALAR_KALMAN_BMA_REPLAY"
    assert res1["kalman_replay_diagnostics"]["is_full_spatial_ensemble_replay"] is False
    assert res1["dataset_admission_audit"]["deduplicated_observation_count"] == 1
    assert res1["dataset_admission_audit"]["rejected_by_reason"].get("historical_missing_or_false_is_out_of_sample", 0) == 1
    assert res1["eligible_sample_count"] == 20
    assert len(res1["validation_observation_ids"]) == res1["heldout_sample_count"]
    assert len(str(res1["dataset_manifest_hash"])) == 64
    assert "mean_kalman_gain_candidate" in res1["kalman_replay_diagnostics"]

    # Passing previously consumed validation_observation_ids excludes them from validation split!
    res2 = learner.propose_controlled_update(
        current_bma_weights=init_weights,
        current_q_scale=1.0,
        current_r_scale=1.0,
        prospective_score_receipts=scores,
        previously_used_validation_obs_ids=res1["validation_observation_ids"],
        min_verified_samples=15,
        plot_qualified=False,
    )
    assert res2["dataset_admission_audit"]["excluded_reused_validation_count"] == len(res1["validation_observation_ids"])
    assert res2["status"] == "WITHHELD_INSUFFICIENT_EVIDENCE"


def test_v41_p1_04_fastapi_historical_intelligence_propagates_K_and_crop_confirmed_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V4-P1-04: Historical intelligence API with valid_time_T=Sep 1 and knowledge_cutoff_K=Aug 15 excludes qualification scores & crop confirmation between Aug 15 and Sep 1."""
    from fastapi.testclient import TestClient
    from services.agribrain.app import main as main_mod
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer0.asmae_scene_products import scene_product_store as sps_mod
    from services.agribrain.layer05_asmae.history.world_model_contracts import canonical_domain_cache_path

    artifacts_dir = tmp_path / "artifacts_v41_bitemp"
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

    tenant_id = "tenant_v41_bitemp"
    farm_id = "farm_v41_bitemp"
    plot_id = "plot_v41_bitemp"
    poly = _make_test_polygon()
    geom_hash = compute_geometry_hash(poly)

    wl = CanonicalWorldlineService(root=artifacts_dir / "historical_intelligence_worldlines", require_durable_anchor=False)
    store = _IsolatedSceneProductStore(plot_id)
    _write_s2_scene(store, scene_id="S2_BT_01", acq_iso="2026-08-01T10:30:00+00:00", base_ndvi=0.56)
    _write_s2_scene(store, scene_id="S2_BT_02", acq_iso="2026-08-20T10:30:00+00:00", base_ndvi=0.60)
    wx = _build_weather("2026-07-01", 75)

    # Seed worldline with 2 observations: Aug 1 committed Aug 1, Aug 20 committed Aug 20
    for sid, acq, ndvi in [
        ("S2_BT_01", "2026-08-01T10:30:00+00:00", 0.56),
        ("S2_BT_02", "2026-08-20T10:30:00+00:00", 0.60),
    ]:
        h_val = f"sha256:{hashlib.sha256(sid.encode()).hexdigest()}"
        wl.commit_proposal(
            plot_id=plot_id,
            proposal=WorldlineEventProposal(
                event_type="OBSERVATION_QUALIFIED",
                geometry_version=geom_hash[:32],
                evidence_set_hash=h_val,
                payload={"observation_qualified": {
                    "schema_version": "observation_qualified_v1",
                    "observation_role": "qualified_satellite_observation",
                    "geometry_hash": geom_hash,
                    "scene_id": sid,
                    "source": "sentinel2",
                    "product_level": "L2A",
                    "acquisition_time": acq,
                    "cloud_score": 0.05,
                    "quality_score": 0.95,
                    "valid_pixel_fraction": 0.98,
                    "raw_resolution_m": 10.0,
                    "crs": "EPSG:4326",
                    "source_content_hash": h_val,
                    "metrics": {"ndvi_mean": ndvi},
                }},
                model_version="asmae_archive_observation_v1",
                calibration_version="unassimilated_observation_v1",
                authority_contract_version="auth_v41_test",
                authority_ref="verified_scene_store:sentinel2",
                state_schema_version="observation_qualified_v1",
                observation_or_valid_time=acq,
            ),
            tenant_id=tenant_id,
            effective_at=acq,
        )

    # Scoped report + domain cache with crop confirmed on 2026-08-22 (AFTER K=2026-08-15, BEFORE T=2026-09-01!)
    rpt_dir = artifacts_dir / "archive_pilot_reports" / tenant_id / farm_id / plot_id
    rpt_dir.mkdir(parents=True, exist_ok=True)
    (rpt_dir / "historical_state_intelligence_summary.json").write_text(
        json.dumps({
            "tenant_id": tenant_id,
            "farm_id": farm_id,
            "plot_id": plot_id,
            "geometry_hash": geom_hash,
            "polygon_geojson": poly,
            "domain_identity": {
                "crop_identity_verified": True,
                "resolved_crop_code": "citrus",
                "crop_confirmed_at": "2026-08-22T12:00:00+00:00",
                "crop_declared_at": "2026-08-22T12:00:00+00:00",
            },
        }),
        encoding="utf-8",
    )
    (rpt_dir / "historical_weather_cache.json").write_text(
        json.dumps({
            "scope_binding": {"tenant_id": tenant_id, "farm_id": farm_id, "plot_id": plot_id, "geometry_hash": geom_hash},
            "daily_weather": wx,
        }),
        encoding="utf-8",
    )
    dom_path = canonical_domain_cache_path(
        artifacts_dir,
        tenant_id=tenant_id,
        farm_id=farm_id,
        plot_id=plot_id,
        geometry_hash=geom_hash,
    )
    dom_path.parent.mkdir(parents=True, exist_ok=True)
    dom_path.write_text(
        json.dumps({
            "scope_binding": {"tenant_id": tenant_id, "farm_id": farm_id, "plot_id": plot_id, "geometry_hash": geom_hash},
            "plot_doc": {"_id": plot_id, "geometry": poly["geometry"], "soilType": "loam"},
            "soil_analyses": [],
            "crop_cycles": [{
                "cropCode": "citrus",
                "status": "active",
                "plantingDate": "2026-03-01T00:00:00+00:00",
                "declaredAt": "2026-08-22T12:00:00+00:00",
                "createdAt": "2026-08-22T12:00:00+00:00",
                "confirmed": True,
                "labelSource": "farmer_confirmed",
            }],
            "sensor_readings": [],
            "crop_observations": [],
            "crop_tasks": [],
        }),
        encoding="utf-8",
    )

    client = TestClient(main_mod.app)
    path_hi = f"/v2/plots/{plot_id}/historical-intelligence"
    q_pairs = [("as_of", "2026-09-01"), ("knowledge_cutoff", "2026-08-15")]
    resp = client.get(
        f"{path_hi}?as_of=2026-09-01&knowledge_cutoff=2026-08-15",
        headers=_signed_v41_headers("GET", path_hi, plot_id, tenant_id, farm_id, query_pairs=q_pairs),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    cq = body["continuous_prospective_qualification"]
    # K=2026-08-15 MUST be propagated (NOT T=2026-09-01!)
    assert str(cq.get("knowledge_cutoff_K") or "").startswith("2026-08-15")
    eff_cut = cq.get("effective_cutoff")
    if isinstance(eff_cut, dict):
        assert str(eff_cut.get("valid_cutoff") or "").startswith("2026-08-15")
        assert str(eff_cut.get("knowledge_cutoff") or "").startswith("2026-08-15")
    else:
        assert str(eff_cut or "").startswith("2026-08-15")
    assert cq["crop_identity_verified"] is False
    assert cq["qualification_passed"] is False


# ===========================================================================
# 5. V4.2 Scientific Operations End-to-End Tests (V41-P1-01 .. V41-P1-04 & V4.2-D/F)
# ===========================================================================

def test_v42_p1_01_p1_02_e2e_real_ledger_scores_flow_to_13state_replay_and_persist_validation(
    tmp_path: Path,
) -> None:
    """V41-P1-01 + V41-P1-02 + V4.2-D: Real ledger score receipts (lacking model_version) flow via enriched projection into 13-state EnKF/KNKF/BMA replay and persist consumed validation IDs across cycles."""
    from services.agribrain.layer05_asmae.history.autonomous_scheduler import AutonomousLifecycleScheduler
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    tenant_id = "tenant_v42_e2e"
    farm_id = "farm_v42_e2e"
    plot_id = "plot_v42_e2e"
    poly = _make_test_polygon()
    geom_hash = compute_geometry_hash(poly)

    wl = CanonicalWorldlineService(root=tmp_path / "wl", require_durable_anchor=False)
    scene_store = _LocalSceneStore(tmp_path / "scenes" / plot_id)
    recon = HistoricalStateReconstructor(
        worldline=wl, checkpoint_root=tmp_path / "cp", scene_store=scene_store,
    )
    ledger = ProspectiveForecastLedger(
        tmp_path / "ledger", require_worldline_proof=True, enforce_server_issuance_clock=True,
    )
    pipeline = ProspectiveObservationScoringPipeline(
        worldline=wl, ledger=ledger, scene_store=scene_store, reconstructor=recon,
    )
    scheduler = AutonomousLifecycleScheduler(state_dir=tmp_path / "sched")

    # Build 180 days of causal daily weather with strict available_at
    wx = _build_weather("2026-01-01", 220)

    # Seed 16 real issuances + 16 real S2 .npz scenes (spaced 6 days apart) and score via REAL ledger reconcile_with_worldline!
    base_dt = datetime(2026, 2, 1, 10, 30, tzinfo=timezone.utc)
    # Seed initial scene so reconstructor has baseline state
    _write_s2_scene(scene_store, scene_id="S2_INIT_V42", acq_iso="2026-01-20T10:30:00+00:00", base_ndvi=0.52)
    pipeline.admit_verified_scene_to_worldline(
        plot_id=plot_id,
        tenant_id=tenant_id,
        geometry_hash=geom_hash,
        qualified_scene={"scene_id": "S2_INIT_V42", "source": "sentinel2"},
        polygon_geojson=poly,
        scene_store=scene_store,
    )

    err_cycle = [0.036, -0.042, 0.030, -0.048, 0.055, -0.040, 0.028, -0.058]
    for i in range(16):
        iss_dt = base_dt + timedelta(days=i * 6)
        tgt_dt = iss_dt + timedelta(days=7)
        obs_ndvi = 0.56 + 0.02 * np.sin(i * 0.4)
        err = err_cycle[i % len(err_cycle)]
        pred_ndvi = float(obs_ndvi + err)
        fid = f"fc_real_v42_{i:02d}"
        ledger.record_forecast_issuance(
            forecast_id=fid,
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geom_hash,
            issued_at=iss_dt.isoformat(),
            knowledge_cutoff_time=iss_dt.isoformat(),
            target_valid_time=tgt_dt.isoformat(),
            target_window_start=(tgt_dt - timedelta(days=2)).isoformat(),
            target_window_end=(tgt_dt + timedelta(days=2)).isoformat(),
            issuance_cycle_id=f"cyc_v42_{i:02d}",
            horizon_days=7,
            model_version="asmae_hist_recon_v42",
            calibration_version="asmae_cal_v42",
            state_schema_version="asmae_state_v1_13",
            input_manifest_hash=f"sha256:{hashlib.sha256(f'inp_{i}'.encode()).hexdigest()}",
            observation_lineage_hash=f"sha256:{hashlib.sha256(f'obs_{i}'.encode()).hexdigest()}",
            crop_chronology_hash=f"sha256:{hashlib.sha256(f'crop_{i}'.encode()).hexdigest()}",
            weather_lineage_hash=f"sha256:{hashlib.sha256(f'wx_{i}'.encode()).hexdigest()}",
            specialist_config_hash=f"sha256:{hashlib.sha256(f'spec_{i}'.encode()).hexdigest()}",
            complete_model_state={"state_means": {"vigor": 0.55}},
            crop_posterior={"crop_code": "citrus", "crop_identity_verified": True, "crop_season_id": "citrus_2026"},
            weather_forecast={"window_start": iss_dt.date().isoformat(), "window_end": tgt_dt.date().isoformat(), "days": []},
            channel_calibration={"ndvi": {"slope": 1.0, "intercept": 0.0}},
            specialist_outputs={
                "ndvi": {
                    "asmae_causal_calibrated": float(obs_ndvi + err * 0.45),
                    "water_balance": float(obs_ndvi + err * 1.35),
                    "phenology_memory": float(obs_ndvi + err * 1.45),
                }
            },
            bma_weights={"asmae_causal_calibrated": 0.40, "water_balance": 0.30, "phenology_memory": 0.30},
            predicted_channels={
                "ndvi": {
                    "mean": pred_ndvi,
                    "raw_mean": pred_ndvi,
                    "bma_mean": pred_ndvi,
                    "sigma": 0.030,
                    "raw_sigma": 0.032,
                    "bma_sigma": 0.030,
                    "y_pers": 0.50,
                    "y_pers_observed_at": (iss_dt - timedelta(days=1)).isoformat(),
                    "y_clim": 0.53,
                }
            },
            server_now_override=iss_dt,
        )
        sid = f"S2_REAL_V42_{i:02d}"
        _write_s2_scene(scene_store, scene_id=sid, acq_iso=tgt_dt.isoformat(), base_ndvi=float(obs_ndvi))
        pipeline.admit_verified_scene_to_worldline(
            plot_id=plot_id,
            tenant_id=tenant_id,
            geometry_hash=geom_hash,
            qualified_scene={"scene_id": sid, "source": "sentinel2"},
            polygon_geojson=poly,
            scene_store=scene_store,
        )
        ledger.reconcile_with_worldline(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geom_hash,
            worldline=wl,
            scene_store=scene_store,
            polygon_geojson=poly,
        )

    # Confirm raw immutable ledger score receipts on disk do NOT contain model_version (proving V41-P1-01 scenario!)
    raw_chain = ledger.verify_chain_integrity(
        plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geom_hash,
    )
    assert raw_chain["chain_valid"] is True
    raw_scores_path = ledger._scores_path(
        plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geom_hash,
    )
    raw_score_rows = [json.loads(ln) for ln in raw_scores_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(raw_score_rows) >= 16
    assert "model_version" not in raw_score_rows[0]

    # Run managed autonomous lifecycle -> enriches REAL ledger scores via projection, runs 13-state replay, persists validation IDs!
    lifecycle = AutonomousWorldModelLifecycle(
        worldline=wl, reconstructor=recon, ledger=ledger, scene_store=scene_store, pipeline=pipeline,
    )
    m1 = scheduler.run_plot_cycle_managed(
        lifecycle,
        tenant_id=tenant_id,
        farm_id=farm_id,
        plot_id=plot_id,
        geometry_hash=geom_hash,
        force=True,
        raise_on_error=True,
        polygon_geojson=poly,
        daily_weather=wx,
        issue_next_forecasts=False,
        discover_from_scene_store=False,
        min_verified_samples=12,
        current_bma_weights={"asmae_causal_calibrated": 0.40, "water_balance": 0.30, "phenology_memory": 0.30},
    )
    assert m1["status"] == "COMPLETED"
    assert m1["fencing_generation"] == 1
    assert len(m1["checkpointed_stages"]) == 6
    lp1 = m1["receipt"]["learning_proposal"]
    # REAL ledger scores were admitted (NOT rejected for missing model_version!) and evaluated via Tier-3 spatial replay!
    assert lp1["eligible_sample_count"] >= 16
    assert lp1["execution_mode"] == "TIER3_FULL_SPATIAL_ASMAE_ENKF_KNKF_BMA_REPLAY"
    assert lp1["learning_tier"] == 3
    assert lp1["kalman_replay_diagnostics"]["is_full_spatial_ensemble_replay"] is True
    assert lp1["kalman_replay_diagnostics"]["n_states"] == 13
    assert lp1["kalman_replay_diagnostics"]["n_spatial_nodes"] >= 4
    assert len(lp1["validation_observation_ids"]) >= 2

    # Second cycle MUST automatically receive persisted previously_used_validation_obs_ids from SQLite WAL!
    m2 = scheduler.run_plot_cycle_managed(
        lifecycle,
        tenant_id=tenant_id,
        farm_id=farm_id,
        plot_id=plot_id,
        geometry_hash=geom_hash,
        force=True,
        raise_on_error=True,
        polygon_geojson=poly,
        daily_weather=wx,
        issue_next_forecasts=False,
        discover_from_scene_store=False,
        min_verified_samples=12,
        current_bma_weights={"asmae_causal_calibrated": 0.40, "water_balance": 0.30, "phenology_memory": 0.30},
    )
    assert m2["fencing_generation"] == 2
    lp2 = m2["receipt"]["learning_proposal"]
    assert lp2["dataset_admission_audit"]["excluded_reused_validation_count"] >= len(lp1["validation_observation_ids"])


def test_v42_p1_04_fastapi_forbids_relaxed_weather_on_live_cycle_and_supports_run_due(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V41-P1-04 + V4.2-F: HTTP autonomous-cycle forbids caller disabling strict_weather_availability on live cycles and supports tenant-scoped /v2/asmae/scheduler/run-due."""
    from fastapi.testclient import TestClient
    from services.agribrain.app import main as main_mod
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer0.asmae_scene_products import scene_product_store as sps_mod

    artifacts_dir = tmp_path / "artifacts_v42_http"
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

    tenant_id = "tenant_v42_auth"
    farm_id = "farm_v42_auth"
    plot_id = "plot_v42_auth"
    poly = _make_test_polygon()
    geom_hash = compute_geometry_hash(poly)

    rpt_dir = artifacts_dir / "archive_pilot_reports" / tenant_id / farm_id / plot_id
    rpt_dir.mkdir(parents=True, exist_ok=True)
    (rpt_dir / "historical_state_intelligence_summary.json").write_text(
        json.dumps({"tenant_id": tenant_id, "farm_id": farm_id, "plot_id": plot_id, "geometry_hash": geom_hash, "polygon_geojson": poly}),
        encoding="utf-8",
    )
    (rpt_dir / "historical_weather_cache.json").write_text(
        json.dumps({"scope_binding": {"tenant_id": tenant_id, "farm_id": farm_id, "plot_id": plot_id, "geometry_hash": geom_hash}, "daily_weather": _build_weather("2026-10-01", 65)}),
        encoding="utf-8",
    )
    store = _IsolatedSceneProductStore(plot_id)
    _write_s2_scene(store, scene_id="S2_AUTH_01", acq_iso="2026-11-05T10:30:00+00:00", base_ndvi=0.57)

    client = TestClient(main_mod.app)
    path_cycle = f"/v2/plots/{plot_id}/autonomous-cycle"

    # 1. Attempting strict_weather_availability=False on a live cycle MUST return HTTP 422!
    b_bad1 = json.dumps({"strict_weather_availability": False, "issue_next_forecasts": True}).encode("utf-8")
    r_bad1 = client.post(
        path_cycle,
        content=b_bad1,
        headers={"Content-Type": "application/json", **_signed_v41_headers("POST", path_cycle, plot_id, tenant_id, farm_id, body_bytes=b_bad1)},
    )
    assert r_bad1.status_code == 422
    assert "live_prospective_cycle_forbids_relaxed_weather_authority" in r_bad1.text

    # 2. Attempting diagnostic_non_qualifying=True WITH issue_next_forecasts=True MUST return HTTP 422!
    b_bad2 = json.dumps({"diagnostic_non_qualifying": True, "issue_next_forecasts": True}).encode("utf-8")
    r_bad2 = client.post(
        path_cycle,
        content=b_bad2,
        headers={"Content-Type": "application/json", **_signed_v41_headers("POST", path_cycle, plot_id, tenant_id, farm_id, body_bytes=b_bad2)},
    )
    assert r_bad2.status_code == 422
    assert "diagnostic_non_qualifying_cycle_forbids_live_prospective_issuance" in r_bad2.text

    # 3. Diagnostic non-qualifying with issue_next_forecasts=False succeeds (HTTP 200)
    b_diag = json.dumps({"diagnostic_non_qualifying": True, "strict_weather_availability": False, "issue_next_forecasts": False}).encode("utf-8")
    r_diag = client.post(
        path_cycle,
        content=b_diag,
        headers={"Content-Type": "application/json", **_signed_v41_headers("POST", path_cycle, plot_id, tenant_id, farm_id, body_bytes=b_diag)},
    )
    assert r_diag.status_code == 200, r_diag.text
    assert r_diag.json()["execution_authority_mode"] == "DIAGNOSTIC_NON_QUALIFYING"
    assert r_diag.json()["fencing_generation"] >= 1

    # 4. POST /v2/asmae/scheduler/run-due executes cleanly for the authenticated tenant
    path_due = "/v2/asmae/scheduler/run-due"
    b_due = json.dumps({"max_plots": 5}).encode("utf-8")
    r_due = client.post(
        path_due,
        content=b_due,
        headers={"Content-Type": "application/json", **_signed_v41_headers("POST", path_due, plot_id, tenant_id, farm_id, body_bytes=b_due)},
    )
    assert r_due.status_code == 200, r_due.text
    assert "due_count" in r_due.json()

    # 5. GET /v2/asmae/scheduler/status exposes worker_status
    path_sched = "/v2/asmae/scheduler/status"
    r_st = client.get(
        f"{path_sched}?plot_id={plot_id}",
        headers=_signed_v41_headers("GET", path_sched, plot_id, tenant_id, farm_id, query_pairs=[("plot_id", plot_id)]),
    )
    assert r_st.status_code == 200
    assert "worker_status" in r_st.json()


# ===========================================================================
# 6. V4.3 Operational Proof Tests (V42-P1-02..05, 3-Tier Spatial Replay & Event History)
# ===========================================================================

def test_v43_p1_02_unattended_worker_factory_uses_external_satellite_acquisition_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V42-P1-02: Unattended worker lifecycle factory wires SatelliteCatalogueAcquisitionAdapter with weather refresh enabled."""
    from services.agribrain.app import main as main_mod
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer0.asmae_scene_products import scene_product_store as sps_mod
    from services.agribrain.layer05_asmae.history.archive_completeness import (
        SatelliteCatalogueAcquisitionAdapter,
    )

    artifacts_dir = tmp_path / "artifacts_v43_worker"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGRIBRAIN_ARTIFACTS_DIR", str(artifacts_dir))
    monkeypatch.setenv("AGRIBRAIN_OFFLINE", "0")
    monkeypatch.setenv("ASMAE_EXTERNAL_ACQUISITION_ENABLED", "1")

    class _IsoStore:
        def __init__(self, pid: str, run_id: str | None = None, provider_product_id: str | None = None):
            self.base_dir = str(artifacts_dir / "real_scenes" / pid)
            Path(self.base_dir).mkdir(parents=True, exist_ok=True)
            self.raster_store = RasterStore()

    monkeypatch.setattr(sps_mod, "SceneProductStore", _IsoStore)
    poly = _make_test_polygon()
    gh = compute_geometry_hash(poly)
    rpt_dir = artifacts_dir / "archive_pilot_reports" / "t_w" / "f_w" / "p_w"
    rpt_dir.mkdir(parents=True, exist_ok=True)
    (rpt_dir / "historical_state_intelligence_summary.json").write_text(
        json.dumps({"tenant_id": "t_w", "farm_id": "f_w", "plot_id": "p_w", "geometry_hash": gh, "polygon_geojson": poly}),
        encoding="utf-8",
    )

    lc = main_mod._build_autonomous_lifecycle_for_registered_plot({
        "tenant_id": "t_w",
        "farm_id": "f_w",
        "plot_id": "p_w",
        "geometry_hash": gh,
    })
    assert isinstance(lc.acquisition_adapter, SatelliteCatalogueAcquisitionAdapter)
    assert lc.acquisition_adapter._default_query_external_catalog is True
    assert lc.acquisition_adapter._default_refresh_weather is True
    assert lc.acquisition_adapter.weather_cache_path is not None


def test_v43_p1_04_p1_05_causal_init_simultaneous_multichannel_zero_dt_and_event_split() -> None:
    """V42-P1-04 & V42-P1-05: Strictly prior (< first_ts) init, causal weather available_at, zero-dt simultaneous channels, and event-level train/val splits."""
    from services.agribrain.layer05_asmae.history.controlled_learning import (
        ASMAESpatialCandidateModelExecutor,
    )

    learner = ControlledScientificLearner()
    init_weights = {"asmae_causal_calibrated": 0.40, "water_balance": 0.30, "phenology_memory": 0.30}

    # Build 12 acquisition events, EACH with 2 simultaneous channels (ndvi + ndmi) at the EXACT SAME timestamp -> 24 channel records!
    records: List[Dict[str, Any]] = []
    for ev_i in range(12):
        ts_dt = datetime(2026, 3, 1, 10, 30, tzinfo=timezone.utc) + timedelta(days=ev_i * 6)
        obs_id = f"obs_simul_{ev_i:02d}"
        for ch, base_y in [("ndvi", 0.58), ("ndmi", 0.18)]:
            rec = _make_verified_score(
                ev_i * 2 + (0 if ch == "ndvi" else 1),
                y_obs=base_y,
                y_pred=base_y + 0.035,
                pred_sigma=0.025,
                channel=ch,
                observation_event_id=obs_id,
                expert_errors={
                    "asmae_causal_calibrated": 0.015,
                    "water_balance": 0.045,
                    "phenology_memory": 0.050,
                },
            )
            rec["observed_at"] = ts_dt.isoformat()
            rec["obs_committed_at"] = (ts_dt + timedelta(hours=2)).isoformat()
            rec["scored_at"] = (ts_dt + timedelta(hours=3)).isoformat()
            records.append(rec)

    # Trajectory with ONLY a step AT first_ts (2026-03-01T10:30:00Z) -> MUST NOT initialize from it (must use uninformative prior!)
    traj_same_ts = [{
        "acquisition_time": "2026-03-01T10:30:00+00:00",
        "committed_at": "2026-03-01T12:00:00+00:00",
        "posterior_state_means": {"vigor": 0.99},
    }]
    # Weather with 1 day missing available_at -> MUST be excluded!
    wx = _build_weather("2026-02-20", 90)
    wx["2026-03-07"] = {"tmin_c": 10.0, "tmax_c": 25.0, "precip_mm": 40.0, "et0_mm": 3.0}

    spatial_exec = ASMAESpatialCandidateModelExecutor(
        trajectory=traj_same_ts,
        daily_weather=wx,
        polygon_geojson=_make_test_polygon(),
    )
    res = learner.propose_controlled_update(
        current_bma_weights=init_weights,
        prospective_score_receipts=records,
        min_verified_samples=15,
        candidate_model_executor=spatial_exec,
        require_tier3_spatial_qualification=True,
        plot_qualified=False,
    )
    assert res["execution_mode"] == "TIER3_FULL_SPATIAL_ASMAE_ENKF_KNKF_BMA_REPLAY"
    assert res["learning_tier"] == 3
    diag = res["kalman_replay_diagnostics"]
    assert diag["is_full_spatial_ensemble_replay"] is True
    assert diag["n_spatial_nodes"] >= 4
    assert diag["causal_initialization_mode"] == "uninformative_physical_prior_no_prior_step"
    assert diag["weather_days_excluded_causal_availability"] >= 1
    # Simultaneous multi-channel proof: 12 events -> <= 11 physical propagations for 24 channel updates!
    assert diag["channel_updates_executed"] == 24
    assert diag["propagation_steps_executed"] < diag["channel_updates_executed"]
    assert res["dataset_admission_audit"]["event_level_split_enforced"] is True
    assert res["dataset_admission_audit"]["train_event_count"] + res["dataset_admission_audit"]["heldout_event_count"] == 12


def test_v43_p1_03_p1_07_fenced_reconstructor_and_persistent_event_history_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V42-P1-03 + V4.3-G: Reconstructor fencing guard blocks checkpoint write on LeaseLostError; HTTP /event-history returns persisted revisions."""
    from fastapi.testclient import TestClient
    from services.agribrain.app import main as main_mod
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer0.asmae_scene_products import scene_product_store as sps_mod
    from services.agribrain.layer05_asmae.history.autonomous_scheduler import (
        AutonomousLifecycleScheduler,
        LeaseLostError,
        compute_plot_scope_hash,
    )

    artifacts_dir = tmp_path / "artifacts_v43_fence"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGRIBRAIN_ARTIFACTS_DIR", str(artifacts_dir))

    wl = CanonicalWorldlineService(root=artifacts_dir / "historical_intelligence_worldlines", require_durable_anchor=False)
    scene_store = _LocalSceneStore(artifacts_dir / "real_scenes" / "plot_fence")
    recon = HistoricalStateReconstructor(
        worldline=wl, checkpoint_root=artifacts_dir / "historical_intelligence_checkpoints", scene_store=scene_store,
    )
    poly = _make_test_polygon()
    gh = compute_geometry_hash(poly)
    _write_s2_scene(scene_store, scene_id="S2_FENCE_01", acq_iso="2026-11-01T10:30:00+00:00", base_ndvi=0.55)
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )
    pipe = ProspectiveObservationScoringPipeline(worldline=wl, ledger=ProspectiveForecastLedger(artifacts_dir / "ledger", require_worldline_proof=True), scene_store=scene_store, reconstructor=recon)
    pipe.admit_verified_scene_to_worldline(
        plot_id="plot_fence", tenant_id="t_fence", geometry_hash=gh,
        qualified_scene={"scene_id": "S2_FENCE_01", "source": "sentinel2"},
        polygon_geojson=poly, scene_store=scene_store,
    )

    def _expired_guard() -> None:
        raise LeaseLostError("simulated_stale_worker_lease_lost")

    with pytest.raises(LeaseLostError):
        recon.reconstruct(
            plot_id="plot_fence",
            geometry_hash=gh,
            tenant_id="t_fence",
            daily_weather=_build_weather("2026-10-20", 30),
            polygon_geojson=poly,
            fencing_guard=_expired_guard,
        )
    # Zero checkpoints written after LeaseLostError!
    assert len(recon.load_checkpoint_index("plot_fence", "t_fence", "default").get("active_chain") or []) == 0

    # Verify HTTP GET /v2/plots/{plot_id}/event-history returns persisted SQLite WAL event revisions
    class _IsoStore:
        def __init__(self, pid: str, run_id: str | None = None, provider_product_id: str | None = None):
            self.base_dir = str(artifacts_dir / "real_scenes" / pid)
            Path(self.base_dir).mkdir(parents=True, exist_ok=True)
            self.raster_store = RasterStore()

    monkeypatch.setattr(sps_mod, "SceneProductStore", _IsoStore)
    rpt_dir = artifacts_dir / "archive_pilot_reports" / "t_fence" / "f_fence" / "plot_fence"
    rpt_dir.mkdir(parents=True, exist_ok=True)
    (rpt_dir / "historical_state_intelligence_summary.json").write_text(
        json.dumps({"tenant_id": "t_fence", "farm_id": "f_fence", "plot_id": "plot_fence", "geometry_hash": gh, "polygon_geojson": poly}),
        encoding="utf-8",
    )
    sched = AutonomousLifecycleScheduler(state_dir=artifacts_dir / "autonomous_scheduler")
    sc_hash = compute_plot_scope_hash("t_fence", "f_fence", "plot_fence", gh, "default")
    sched.record_event_hypothesis_revisions(
        scope_hash=sc_hash,
        cycle_id="cyc_ev_01",
        intervention_report={
            "effective_cutoff": "2026-11-10T00:00:00+00:00",
            "structured_event_lifecycles": [{
                "event_key": "rapid_vigor_drop:2026-11-05",
                "event_type": "rapid_vigor_drop",
                "epistemic_classification": "inferred",
                "stage_5_hypothesis_revision": {
                    "prior_top_hypothesis": "heat_or_drought_stress",
                    "revised_top_hypothesis": "heat_or_drought_stress",
                    "prior_confidence": 0.45,
                    "revised_confidence": 0.62,
                    "rewrites_historical_knowledge": False,
                },
            }],
        },
    )
    client = TestClient(main_mod.app)
    path_ev = "/v2/plots/plot_fence/event-history"
    r_ev = client.get(
        path_ev,
        headers=_signed_v41_headers("GET", path_ev, "plot_fence", "t_fence", "f_fence"),
    )
    assert r_ev.status_code == 200, r_ev.text
    ev_body = r_ev.json()
    assert ev_body["revision_count"] == 1
    assert ev_body["event_hypothesis_revisions"][0]["event_key"] == "rapid_vigor_drop:2026-11-05"

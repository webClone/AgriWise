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
            "obs_channels": {"ndvi": 0.51, "ndmi": 0.12},
            "posterior_state_means": {"vigor": 0.52, "root_zone_water": 0.28, "canopy_water": 0.30},
        },
        {
            "scene_id": "S2_02",
            "source": "sentinel2",
            "acquisition_time": "2026-07-09T10:30:00+00:00",
            "obs_channels": {"ndvi": 0.50, "ndmi": 0.11},
            "posterior_state_means": {"vigor": 0.50, "root_zone_water": 0.25, "canopy_water": 0.29},
        },
        {
            "scene_id": "S2_03",
            "source": "sentinel2",
            "acquisition_time": "2026-07-17T10:30:00+00:00",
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
            "obs_channels": {"ndvi": 0.62, "ndmi": 0.22},
            "posterior_state_means": {"vigor": 0.64, "root_zone_water": 0.34, "canopy_water": 0.30},
        },
        {
            "scene_id": "S2_A2",
            "source": "sentinel2",
            "acquisition_time": "2026-08-12T10:30:00+00:00",
            "obs_channels": {"ndvi": 0.49, "ndmi": 0.14},
            "posterior_state_means": {"vigor": 0.52, "root_zone_water": 0.26, "canopy_water": 0.28},
        },
        {
            "scene_id": "S2_A3",
            "source": "sentinel2",
            "acquisition_time": "2026-08-18T10:30:00+00:00",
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
) -> Dict[str, Any]:
    dt = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc) + timedelta(days=idx * 5)
    rec: Dict[str, Any] = {
        "score_id": f"sc_{idx:03d}",
        "observed_at": dt.isoformat(),
        "worldline_verified": worldline_verified,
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
    err_pattern = [0.036, -0.042, 0.030, -0.048, 0.038, -0.040, 0.028, -0.045, 0.035, -0.044]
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

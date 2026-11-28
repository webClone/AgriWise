"""Tests for ASMAE V3 Operational Prospective Observation Ingestion, Worldline Verification & Durable Ledger."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services.agribrain.layer05_asmae.history.benchmark_matrix import evaluate_cross_plot_matrix
from services.agribrain.layer05_asmae.history.historical_state_intelligence import HistoricalStateIntelligenceService
from services.agribrain.layer05_asmae.history.historical_state_reconstructor import HistoricalStateReconstructor
from services.agribrain.layer05_asmae.history.prospective_forecast_ledger import (
    WINDOW_STATUS_VALUES,
    CausalIssuanceViolation,
    ImmutableIssuanceError,
    IntegrityTamperError,
    ObservationQualificationError,
    ProspectiveForecastLedger,
    ProspectiveLedgerError,
    RetroactiveOutcomeViolation,
    predeclare_verification_window,
    summarize_cohort_prospective_ledger,
)
from services.agribrain.world_model.canonical_worldline import CanonicalWorldlineService, WorldlineEventProposal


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
    metrics: dict,
    cloud_score: float = 0.05,
    valid_pixel_fraction: float = 0.96,
    quality_score: float = 0.95,
    source_content_hash: str | None = None,
) -> dict:
    c_hash = source_content_hash or hashlib.sha256(f"{plot_id}:{scene_id}:{acquired_at}".encode("utf-8")).hexdigest()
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
                "cloud_score": cloud_score,
                "quality_score": quality_score,
                "valid_pixel_fraction": valid_pixel_fraction,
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
    from unittest.mock import patch

    with patch("services.agribrain.world_model.canonical_worldline._now", return_value=committed_at):
        ev = wl.commit_proposal(
            plot_id=plot_id,
            proposal=proposal,
            tenant_id=tenant_id,
            namespace="default",
            effective_at=acquired_at,
        )
    return ev


def _make_base_issuance_kwargs(
    *,
    forecast_id: str,
    plot_id: str = "plot_v3",
    tenant_id: str = "tenant_v3",
    geometry_hash: str = "geom_v3_001",
    issued_at: str = "2026-11-01T12:00:00+00:00",
    target_valid_time: str = "2026-11-08T12:00:00+00:00",
    horizon_days: int = 7,
) -> dict:
    return {
        "forecast_id": forecast_id,
        "plot_id": plot_id,
        "tenant_id": tenant_id,
        "farm_id": "farm_v3",
        "geometry_hash": geometry_hash,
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


def test_predeclared_target_window_and_worldline_verified_scoring_rejects_spoofs(tmp_path: Path):
    """P1: Predeclared windows, strict worldline verification, rejection of bad sources/geometries/commits, idempotency."""
    wl = CanonicalWorldlineService(root=tmp_path / "wl", require_durable_anchor=False)
    ledger = ProspectiveForecastLedger(tmp_path / "ledger", require_worldline_proof=True)

    iss = ledger.record_forecast_issuance(**_make_base_issuance_kwargs(forecast_id="fc_v3_h7"))
    # Predeclared window automatically computed (+/- 72h for 7d horizon)
    w_start, w_end, w_meta = predeclare_verification_window(
        datetime.fromisoformat(iss.issued_at),
        datetime.fromisoformat(iss.target_valid_time),
        7,
    )
    assert iss.target_window_start == w_start.isoformat()
    assert iss.target_window_end == w_end.isoformat()
    assert iss.target_window_policy == w_meta["target_window_policy"]

    # Direct caller-supplied manual score must fail when require_worldline_proof=True
    with pytest.raises(ObservationQualificationError):
        ledger.attach_realized_observation(
            forecast_id="fc_v3_h7",
            plot_id="plot_v3",
            tenant_id="tenant_v3",
            channel="ndvi",
            observed_at="2026-11-08T10:30:00+00:00",
            obs_committed_at="2026-11-08T18:00:00+00:00",
            observation_content_hash="x" * 64,
            y_obs=0.62,
        )

    # 1. Spoofed synthetic source inside window -> must NOT score
    _commit_obs_event(
        wl, plot_id="plot_v3", tenant_id="tenant_v3", geometry_hash="geom_v3_001",
        scene_id="SYNTH_01", source="synthetic_mock",
        acquired_at="2026-11-08T10:00:00+00:00", committed_at="2026-11-08T14:00:00+00:00",
        metrics={"ndvi_mean": 0.90},
    )
    # 2. Wrong geometry_hash -> must NOT score
    _commit_obs_event(
        wl, plot_id="plot_v3", tenant_id="tenant_v3", geometry_hash="wrong_geom",
        scene_id="S2_WRONG_GEOM", source="sentinel2",
        acquired_at="2026-11-08T10:15:00+00:00", committed_at="2026-11-08T14:15:00+00:00",
        metrics={"ndvi_mean": 0.85},
    )
    # 3. Pre-issuance committed_at -> must NOT score (retroactive)
    _commit_obs_event(
        wl, plot_id="plot_v3", tenant_id="tenant_v3", geometry_hash="geom_v3_001",
        scene_id="S2_RETRO_COMMIT", source="sentinel2",
        acquired_at="2026-11-08T10:20:00+00:00", committed_at="2026-10-31T00:00:00+00:00",
        metrics={"ndvi_mean": 0.80},
    )
    # 4. Cloudy scene -> rejected by quality mask
    _commit_obs_event(
        wl, plot_id="plot_v3", tenant_id="tenant_v3", geometry_hash="geom_v3_001",
        scene_id="S2_CLOUDY", source="sentinel2",
        acquired_at="2026-11-08T10:30:00+00:00", committed_at="2026-11-08T14:30:00+00:00",
        cloud_score=0.82, valid_pixel_fraction=0.25, metrics={"ndvi_mean": 0.15},
    )

    rec_empty = ledger.reconcile_with_worldline(
        plot_id="plot_v3", tenant_id="tenant_v3", worldline=wl, as_of_time="2026-11-09T00:00:00+00:00",
    )
    assert rec_empty["scored_now_count"] == 0
    assert rec_empty["window_dispositions"]["fc_v3_h7"] == "awaiting_qualified_observation"

    # Past expired cloudy window with no clean scene -> explicitly distinguished as observation_rejected
    rec_expired = ledger.reconcile_with_worldline(
        plot_id="plot_v3", tenant_id="tenant_v3", worldline=wl, as_of_time="2026-11-15T00:00:00+00:00",
    )
    assert rec_expired["scored_now_count"] == 0
    assert rec_expired["window_dispositions"]["fc_v3_h7"] == "observation_rejected"

    # 5. Inject genuine qualifying Sentinel-2 future acquisition inside window (offset -1 day from target)
    real_ev = _commit_obs_event(
        wl, plot_id="plot_v3", tenant_id="tenant_v3", geometry_hash="geom_v3_001",
        scene_id="S2_REAL_FUTURE", source="sentinel2",
        acquired_at="2026-11-07T12:00:00+00:00", committed_at="2026-11-07T18:30:00+00:00",
        cloud_score=0.04, valid_pixel_fraction=0.98, quality_score=0.96, metrics={"ndvi_mean": 0.63},
    )
    rec_ok = ledger.reconcile_with_worldline(
        plot_id="plot_v3", tenant_id="tenant_v3", worldline=wl, as_of_time="2026-11-12T00:00:00+00:00",
        prediction_source="bma",
    )
    assert rec_ok["scored_now_count"] == 1
    receipt = rec_ok["scored_receipts"][0]
    assert receipt["worldline_verified"] is True
    assert receipt["verification_mode"] == "canonical_worldline_verified"
    assert receipt["matched_observation_event_id"] == real_ev["event_id"]
    assert receipt["y_obs"] == pytest.approx(0.63)
    assert receipt["y_pred"] == pytest.approx(0.60)  # bma_mean!
    assert receipt["pred_sigma"] == pytest.approx(0.07)  # A04: bound to bma_sigma!
    assert receipt["distribution_sigma_source"] == "bma_sigma"
    assert receipt["actual_lead_days"] == pytest.approx(6.0, abs=0.01)
    assert receipt["window_offset_days"] == pytest.approx(-1.0, abs=0.01)

    # Re-reconcile idempotently -> 0 new scores, 1 skipped
    rec_again = ledger.reconcile_with_worldline(
        plot_id="plot_v3", tenant_id="tenant_v3", worldline=wl, as_of_time="2026-11-12T00:00:00+00:00",
    )
    assert rec_again["scored_now_count"] == 0
    assert rec_again["already_scored_skipped"] == 1

    sm = ledger.summarize(plot_id="plot_v3", tenant_id="tenant_v3")
    assert sm["worldline_verified_score_count"] == 1
    assert sm["unverified_caller_score_count"] == 0
    assert sm["sqlite_verified"] is True
    assert sm["external_anchor_present"] is True
    assert sm["anchor_verified"] is True
    assert set(sm["window_status_counts"].keys()) == set(WINDOW_STATUS_VALUES)
    m = sm["worldline_verified_prospective_metrics"]
    assert m["mae"] is not None and m["bias"] is not None and m["mse_skill_vs_persistence"] is not None
    assert m["effective_sample_count"] == 1


def test_reconstructor_freezes_y_pers_y_clim_and_bma_mean_and_auto_reconciles(tmp_path: Path):
    """P1: HistoricalStateReconstructor query_as_of populates frozen y_pers, bma_mean & windows; Service auto-reconciles."""
    wl = CanonicalWorldlineService(root=tmp_path / "wl", require_durable_anchor=False)
    plot_id = "recon_v3_plot"
    geom = "geom_recon_v3"
    t0 = datetime(2025, 10, 1, 10, 0, tzinfo=timezone.utc)
    weather = {
        (t0 + timedelta(days=i)).date().isoformat(): {
            "precipitation_mm": 0.0, "et0_mm": 3.0, "temp_mean_c": 22.0,
            "temp_max_c": 28.0, "humidity_mean_pct": 55.0, "solar_radiation_mj_m2": 19.0,
        }
        for i in range(-30, 80)
    }
    for d_off, ndvi in [(0, 0.48), (15, 0.54), (30, 0.58)]:
        dt = t0 + timedelta(days=d_off)
        _commit_obs_event(
            wl, plot_id=plot_id, tenant_id="t1", geometry_hash=geom,
            scene_id=f"S2_{d_off}", source="sentinel2",
            acquired_at=dt.isoformat(), committed_at=(dt + timedelta(hours=3)).isoformat(),
            metrics={"ndvi_mean": ndvi, "ndmi_mean": 0.14},
        )

    t_issue = (t0 + timedelta(days=31)).isoformat()
    recon = HistoricalStateReconstructor(worldline=wl, checkpoint_root=tmp_path / "cp", n_ensemble=8)
    recon.reconstruct(plot_id=plot_id, geometry_hash=geom, tenant_id="t1", daily_weather=weather, emit_worldline_posterior=False)
    q = recon.query_as_of(
        plot_id=plot_id,
        geometry_hash=geom,
        valid_time_T=t_issue,
        knowledge_cutoff_K=t_issue,
        tenant_id="t1",
        daily_weather=weather,
        forecast_horizons_days=(7, 14),
    )
    assert len(q["causal_forecasts"]) == 2
    fc7 = q["causal_forecasts"][0]
    assert fc7["horizon_days"] == 7
    assert "target_window_start" in fc7 and "target_window_end" in fc7
    ndvi_fc = fc7["predicted_channels"]["ndvi"]
    assert ndvi_fc["y_pers"] == pytest.approx(0.58, abs=1e-4)
    assert ndvi_fc["bma_mean"] is not None
    assert ndvi_fc["mean"] is not None and ndvi_fc["sigma"] is not None

    ledger_root = tmp_path / "prosp_ledger"
    ledger = ProspectiveForecastLedger(ledger_root, require_worldline_proof=True)
    ledger.record_forecast_issuance(
        forecast_id="fc_from_recon_h7",
        plot_id=plot_id,
        tenant_id="t1",
        farm_id="f1",
        geometry_hash=geom,
        issued_at=t_issue,
        knowledge_cutoff_time=t_issue,
        target_valid_time=fc7["target_valid_time"],
        target_window_start=fc7["target_window_start"],
        target_window_end=fc7["target_window_end"],
        horizon_days=7,
        model_version=q["model_version"],
        calibration_version=q["calibration_version"],
        state_schema_version="asmae_state_v1_13",
        input_manifest_hash=q["input_manifest_hash"],
        observation_lineage_hash=q["observation_lineage_hash"],
        crop_chronology_hash=q["crop_chronology_hash"],
        weather_lineage_hash=q["weather_lineage_hash"],
        specialist_config_hash=q["specialist_config_hash"],
        complete_model_state={"state_means": q["state_means"]},
        crop_posterior=q["crop_context_as_of"],
        weather_forecast={"horizon_days": 7},
        channel_calibration=q["channel_calibration"],
        specialist_outputs={},
        bma_weights=fc7["bma_weights"],
        predicted_channels=fc7["predicted_channels"],
    )

    # New post-issuance scene arrives in worldline -> HistoricalStateIntelligenceService reconciles automatically
    dt_fut = t0 + timedelta(days=38)
    _commit_obs_event(
        wl, plot_id=plot_id, tenant_id="t1", geometry_hash=geom,
        scene_id="S2_FUTURE_38", source="sentinel2",
        acquired_at=dt_fut.isoformat(), committed_at=(dt_fut + timedelta(hours=4)).isoformat(),
        metrics={"ndvi_mean": 0.60, "ndmi_mean": 0.16},
    )
    svc = HistoricalStateIntelligenceService(worldline=wl, checkpoint_root=tmp_path / "cp", n_ensemble=8)
    svc_out = svc.run_full_intelligence(
        plot_id=plot_id,
        geometry_hash=geom,
        tenant_id="t1",
        target_end_date=(dt_fut + timedelta(days=1)).isoformat(),
        daily_weather=weather,
        skip_bootstrap=True,
        compare_ablation=False,
        prospective_ledger_root=ledger_root,
    )
    pr = svc_out["prospective_reconciliation"]
    assert pr is not None
    assert pr["scored_now_count"] >= 1
    assert pr["summary"]["worldline_verified_score_count"] >= 1


def test_durable_locking_interrupted_tail_recovery_and_tamper_anchor(tmp_path: Path, monkeypatch):
    """W3: Concurrent subprocess writers, crash tail recovery, and detached external anchor tamper enforcement."""
    root = tmp_path / "conc_ledger"
    worker_code = (
        "import sys; from pathlib import Path; "
        "from services.agribrain.layer05_asmae.history.prospective_forecast_ledger import ProspectiveForecastLedger, ImmutableIssuanceError; "
        "root = Path(sys.argv[1]); fid = sys.argv[2]; "
        "l = ProspectiveForecastLedger(root); "
        "kw = dict(forecast_id=fid, plot_id='p_conc', tenant_id='t_conc', farm_id='f', geometry_hash='g', "
        "issued_at='2026-11-01T00:00:00+00:00', knowledge_cutoff_time='2026-11-01T00:00:00+00:00', "
        "target_valid_time='2026-11-08T00:00:00+00:00', horizon_days=7, model_version='v5', calibration_version='c10', "
        "state_schema_version='s13', input_manifest_hash='m'*64, observation_lineage_hash='o'*64, crop_chronology_hash='c'*64, "
        "weather_lineage_hash='w'*64, specialist_config_hash='s'*64, complete_model_state={}, crop_posterior={}, "
        "weather_forecast={}, channel_calibration={}, specialist_outputs={}, bma_weights={}, "
        "predicted_channels={'ndvi': {'mean': 0.5, 'bma_mean': 0.5, 'sigma': 0.05, 'y_pers': 0.48}}); "
        "\ntry:\n l.record_forecast_issuance(**kw)\nexcept ImmutableIssuanceError:\n pass\n"
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", worker_code, str(root), f"fc_worker_{i % 3}"])
        for i in range(6)
    ]
    for p in procs:
        assert p.wait(timeout=30) == 0

    ledger = ProspectiveForecastLedger(root)
    info = ledger.verify_chain_integrity(plot_id="p_conc", tenant_id="t_conc")
    assert info["chain_valid"] is True
    assert info["anchor_verified"] is True
    assert info["issuance_count"] == 3  # exact deduplication despite concurrent racing pairs!

    # Simulate interrupted crash leaving partial non-terminated tail + WAL intent file
    iss_path = ledger._issuance_path(plot_id="p_conc", tenant_id="t_conc")
    wal_path = ledger._wal_path(plot_id="p_conc", tenant_id="t_conc")
    wal_path.write_text('{"target":"issuances.jsonl"}', encoding="utf-8")
    orig_bytes = iss_path.read_bytes()
    iss_path.write_bytes(orig_bytes + b'{"forecast_id":"partial_crash_')

    recovered = ledger.verify_chain_integrity(plot_id="p_conc", tenant_id="t_conc")
    assert recovered["chain_valid"] is True
    assert recovered["issuance_count"] == 3

    # Truncating/tampering external anchor or deleting last committed record must trigger IntegrityTamperError
    lines = iss_path.read_text(encoding="utf-8").splitlines(keepends=True)
    iss_path.write_text("".join(lines[:2]), encoding="utf-8")
    with pytest.raises(IntegrityTamperError):
        ledger.verify_chain_integrity(plot_id="p_conc", tenant_id="t_conc")

    # Production mode without anchor secret must fail closed
    monkeypatch.setenv("NODE_ENV", "production")
    monkeypatch.delenv("AGRIBRAIN_LEDGER_ANCHOR_SECRET", raising=False)
    monkeypatch.delenv("AGRIBRAIN_CALIBRATION_TRUST_SECRET", raising=False)
    prod_ledger = ProspectiveForecastLedger(tmp_path / "prod_ledger")
    with pytest.raises(IntegrityTamperError):
        prod_ledger.record_forecast_issuance(**_make_base_issuance_kwargs(forecast_id="prod_blocked"))


def test_epistemic_triad_and_ground_truth_separation_in_matrix():
    """W4: Benchmark matrix separates reconstruction, prospective forecast, and untested causal intervention skill."""
    bm = evaluate_cross_plot_matrix([])
    triad = bm["epistemic_skill_separation"]
    assert triad["causal_intervention_skill"]["status"] == "withheld_untested"
    assert triad["causal_intervention_skill"]["causal_certified"] is False
    assert triad["prospective_forecast_skill"]["prospective_certified"] is False
    assert "confirmed_crop_label_seasons_count" in bm["ground_truth_data_acquisition"]


def test_spatial_verification_withholds_resolution_mismatch_and_scores_aligned_grid():
    """W2 spatial verification: refuse mismatched resolution and evaluate mutually valid pixels on matching grid."""
    iss = {
        "predicted_channels": {
            "ndvi": {
                "effective_resolution_m": 10.0,
                "spatial_grid": [[0.50, 0.60], [0.70, float("nan")]],
            }
        }
    }
    res_mismatch = ProspectiveForecastLedger._compute_aligned_spatial_verification(
        iss,
        {"observation_resolution_m": 30.0, "obs_grid": [[0.52, 0.58], [0.68, 0.40]]},
        "ndvi",
    )
    assert res_mismatch["evaluated"] is False
    assert res_mismatch["status"] == "withheld_resolution_mismatch"

    aligned = ProspectiveForecastLedger._compute_aligned_spatial_verification(
        iss,
        {"observation_resolution_m": 10.0, "obs_grid": [[0.52, 0.58], [0.68, 0.40]]},
        "ndvi",
    )
    assert aligned["evaluated"] is True
    assert aligned["status"] == "evaluated_aligned_support"
    assert aligned["mutually_valid_pixel_count"] == 3
    assert aligned["spatial_mae"] == pytest.approx(0.02, abs=1e-5)
    assert aligned["spatial_pearson_r"] > 0.98


def test_v3b_a02_a03_collision_safe_4part_scope_isolation(tmp_path: Path):
    """A02/A03: Full 4-part (tenant, farm, plot, geometry_hash) partitioning without punctuation collisions."""
    ledger = ProspectiveForecastLedger(tmp_path / "ledger")

    # Punctuation-colliding tokens (a-b vs a:b) MUST resolve to distinct folders
    kw1 = _make_base_issuance_kwargs(forecast_id="fc_1", plot_id="c:d", tenant_id="a-b", geometry_hash="g/1")
    kw1["farm_id"] = "f:1"
    kw2 = _make_base_issuance_kwargs(forecast_id="fc_2", plot_id="c-d", tenant_id="a:b", geometry_hash="g_1")
    kw2["farm_id"] = "f_1"

    iss1 = ledger.record_forecast_issuance(**kw1)
    iss2 = ledger.record_forecast_issuance(**kw2)
    p1 = ledger._issuance_path(plot_id="c:d", tenant_id="a-b", farm_id="f:1", geometry_hash="g/1")
    p2 = ledger._issuance_path(plot_id="c-d", tenant_id="a:b", farm_id="f_1", geometry_hash="g_1")
    assert p1 != p2
    assert iss1.record_sha256 != iss2.record_sha256

    # Same (tenant_id, plot_id) with distinct (farm_id, geometry_hash) stay isolated and reject ambiguous omit
    kw_a = _make_base_issuance_kwargs(forecast_id="fc_farm_a", plot_id="shared_plot", tenant_id="t1", geometry_hash="geom_a")
    kw_a["farm_id"] = "farm_a"
    kw_b = _make_base_issuance_kwargs(forecast_id="fc_farm_b", plot_id="shared_plot", tenant_id="t1", geometry_hash="geom_b")
    kw_b["farm_id"] = "farm_b"
    ledger.record_forecast_issuance(**kw_a)
    ledger.record_forecast_issuance(**kw_b)

    assert ledger.summarize(plot_id="shared_plot", tenant_id="t1", farm_id="farm_a", geometry_hash="geom_a")["issuance_count"] == 1
    assert ledger.summarize(plot_id="shared_plot", tenant_id="t1", farm_id="farm_b", geometry_hash="geom_b")["issuance_count"] == 1
    with pytest.raises(ProspectiveLedgerError, match="ambiguous_ledger_scope"):
        ledger.summarize(plot_id="shared_plot", tenant_id="t1")


def test_v3b_a04_a05_a07_sigma_binding_window_containment_and_weather_fail_closed(tmp_path: Path):
    """A04/A05/A07 & P1 weather fail-closed: enforce sigma binding, window containment, and forcing persistence."""
    ledger = ProspectiveForecastLedger(tmp_path / "ledger", require_worldline_proof=False)

    # A05: target_valid_time outside explicit window must fail closed
    bad_win = _make_base_issuance_kwargs(forecast_id="fc_bad_win")
    bad_win["target_window_start"] = "2026-11-09T00:00:00+00:00"
    bad_win["target_window_end"] = "2026-11-10T00:00:00+00:00"
    with pytest.raises(CausalIssuanceViolation, match="outside verification window"):
        ledger.record_forecast_issuance(**bad_win)

    # A04: missing bma_sigma fails closed when scoring BMA
    no_bma_sig = _make_base_issuance_kwargs(forecast_id="fc_no_bma_sig")
    no_bma_sig["predicted_channels"]["ndvi"].pop("bma_sigma", None)
    ledger.record_forecast_issuance(**no_bma_sig)
    with pytest.raises(ProspectiveLedgerError, match="bma_sigma"):
        ledger.attach_realized_observation(
            forecast_id="fc_no_bma_sig",
            plot_id="plot_v3",
            tenant_id="tenant_v3",
            farm_id="farm_v3",
            geometry_hash="geom_v3_001",
            channel="ndvi",
            observed_at="2026-11-08T12:00:00+00:00",
            obs_committed_at="2026-11-08T16:00:00+00:00",
            observation_content_hash="h" * 64,
            y_obs=0.61,
            prediction_source="bma",
        )

    # Distinct raw_sigma vs bma_sigma vs calibrated sigma binding
    distinct_sig = _make_base_issuance_kwargs(forecast_id="fc_distinct_sig", geometry_hash="geom_distinct")
    distinct_sig["predicted_channels"]["ndvi"]["sigma"] = 0.04
    distinct_sig["predicted_channels"]["ndvi"]["raw_sigma"] = 0.11
    distinct_sig["predicted_channels"]["ndvi"]["bma_sigma"] = 0.085
    ledger.record_forecast_issuance(**distinct_sig)
    raw_rec = ledger.attach_realized_observation(
        forecast_id="fc_distinct_sig",
        plot_id="plot_v3",
        tenant_id="tenant_v3",
        farm_id="farm_v3",
        geometry_hash="geom_distinct",
        channel="ndvi",
        observed_at="2026-11-08T12:00:00+00:00",
        obs_committed_at="2026-11-08T16:00:00+00:00",
        observation_content_hash="h2" * 32,
        y_obs=0.61,
        prediction_source="raw",
    )
    assert raw_rec.pred_sigma == pytest.approx(0.11)
    assert raw_rec.distribution_sigma_source == "raw_sigma"

    # P1 Weather fail-closed on invalid available_at + A07 reconstructor forcing snapshot
    from services.agribrain.layer05_asmae.history.historical_state_reconstructor import (
        build_prospective_weather_series,
        filter_causal_daily_weather_at_cutoff,
        summarize_weather_provenance,
    )

    k_dt = datetime(2025, 10, 20, 12, 0, tzinfo=timezone.utc)
    bad_w = {
        "2025-10-18": {"et0_mm": 3.0, "temp_mean_c": 22.0, "available_at": "NOT_A_TIMESTAMP"},
        "2025-10-19": {"et0_mm": 3.1, "temp_mean_c": 22.5, "available_at": "2025-10-22T00:00:00+00:00"},
        "2025-10-17": {"et0_mm": 2.9, "temp_mean_c": 21.0, "available_at": "2025-10-18T00:00:00+00:00"},
    }
    filtered_w = filter_causal_daily_weather_at_cutoff(
        bad_w, k_dt, knowledge_cutoff_dt=k_dt, enforce_publication_lag=True,
    )
    assert "2025-10-18" not in filtered_w
    assert "2025-10-19" not in filtered_w
    assert "2025-10-17" in filtered_w
    # Even with enforce_publication_lag=False, malformed available_at must still fail closed
    assert "2025-10-18" not in filter_causal_daily_weather_at_cutoff(bad_w, k_dt)
    prov = summarize_weather_provenance(bad_w, knowledge_cutoff_dt=k_dt)
    assert prov["invalid_availability_days"] == 1
    assert prov["days_beyond_reanalysis_lag_at_k"] == 1
    prosp_w = build_prospective_weather_series(bad_w, datetime(2025, 10, 16, tzinfo=timezone.utc), k_dt, knowledge_cutoff_dt=k_dt)
    assert "2025-10-18" not in prosp_w

    # A07: query_as_of emits full daily_forcing + SHA256 digest inside weather_forecast
    wl = CanonicalWorldlineService(root=tmp_path / "wl", require_durable_anchor=False)
    t0 = datetime(2025, 10, 1, 10, 0, tzinfo=timezone.utc)
    good_w = {
        (t0 + timedelta(days=i)).date().isoformat(): {
            "precipitation_mm": 0.0, "et0_mm": 3.0, "temp_mean_c": 22.0,
            "temp_max_c": 27.0, "humidity_mean_pct": 55.0, "solar_radiation_mj_m2": 18.5,
            "available_at": (t0 + timedelta(days=i)).date().isoformat() + "T06:00:00+00:00",
        }
        for i in range(-10, 20)
    }
    _commit_obs_event(
        wl, plot_id="p_a07", tenant_id="t_a07", geometry_hash="g_a07",
        scene_id="S2_A07", source="sentinel2",
        acquired_at=(t0 + timedelta(days=5)).isoformat(),
        committed_at=(t0 + timedelta(days=5, hours=3)).isoformat(),
        metrics={"ndvi_mean": 0.55},
    )
    recon = HistoricalStateReconstructor(worldline=wl, checkpoint_root=tmp_path / "cp", n_ensemble=6)
    q = recon.query_as_of(
        plot_id="p_a07",
        geometry_hash="g_a07",
        valid_time_T=(t0 + timedelta(days=8)).isoformat(),
        knowledge_cutoff_K=(t0 + timedelta(days=8)).isoformat(),
        tenant_id="t_a07",
        daily_weather=good_w,
        forecast_horizons_days=(7,),
    )
    wf_snap = q["causal_forecasts"][0]["weather_forecast"]
    assert wf_snap["forcing_day_count"] >= 1
    assert len(wf_snap["weather_forcing_sha256"]) == 64
    assert isinstance(wf_snap["daily_forcing"], dict) and len(wf_snap["daily_forcing"]) == wf_snap["forcing_day_count"]


def test_v3b_b2_b3_all_6_status_states_sqlite_wal_and_legacy_readonly(tmp_path: Path):
    """B.2/B.3: Exercise all 6 lifecycle statuses, SQLite WAL mode, and read-only pre-V3 legacy support."""
    import sqlite3

    wl = CanonicalWorldlineService(root=tmp_path / "wl", require_durable_anchor=False)
    ledger_root = tmp_path / "b3_ledger"
    ledger = ProspectiveForecastLedger(ledger_root, require_worldline_proof=True)

    pid = "plot_b3"
    tid = "tenant_b3"
    fid_farm = "farm_b3"
    geom = "geom_b3"

    # 1. scored (issued 2026-10-01, target 2026-10-08, win [2026-10-05..2026-10-11], real obs 2026-10-08)
    k1 = _make_base_issuance_kwargs(
        forecast_id="fc_scored", plot_id=pid, tenant_id=tid, geometry_hash=geom,
        issued_at="2026-10-01T12:00:00+00:00", target_valid_time="2026-10-08T12:00:00+00:00", horizon_days=7,
    )
    k1["farm_id"] = fid_farm
    ledger.record_forecast_issuance(**k1)
    _commit_obs_event(
        wl, plot_id=pid, tenant_id=tid, geometry_hash=geom, scene_id="S2_GOOD", source="sentinel2",
        acquired_at="2026-10-08T12:00:00+00:00", committed_at="2026-10-08T18:00:00+00:00", metrics={"ndvi_mean": 0.61},
    )

    # 2. observation_rejected (closed window 2026-10-17..2026-10-23, cloudy scene 2026-10-20)
    k2 = _make_base_issuance_kwargs(
        forecast_id="fc_rejected", plot_id=pid, tenant_id=tid, geometry_hash=geom,
        issued_at="2026-10-13T12:00:00+00:00", target_valid_time="2026-10-20T12:00:00+00:00", horizon_days=7,
    )
    k2["farm_id"] = fid_farm
    ledger.record_forecast_issuance(**k2)
    _commit_obs_event(
        wl, plot_id=pid, tenant_id=tid, geometry_hash=geom, scene_id="S2_CLD_CLOSED", source="sentinel2",
        acquired_at="2026-10-20T12:00:00+00:00", committed_at="2026-10-20T18:00:00+00:00",
        cloud_score=0.90, valid_pixel_fraction=0.10, metrics={"ndvi_mean": 0.10},
    )

    # 3. expired_unscored (closed window 2026-10-26..2026-11-01, 0 events)
    k3 = _make_base_issuance_kwargs(
        forecast_id="fc_expired", plot_id=pid, tenant_id=tid, geometry_hash=geom,
        issued_at="2026-10-22T12:00:00+00:00", target_valid_time="2026-10-29T12:00:00+00:00", horizon_days=7,
    )
    k3["farm_id"] = fid_farm
    ledger.record_forecast_issuance(**k3)

    # 4. awaiting_qualified_observation (open window 2026-11-07..2026-11-13 at as_of=2026-11-10, cloudy scene 2026-11-09)
    k4 = _make_base_issuance_kwargs(
        forecast_id="fc_await_qual", plot_id=pid, tenant_id=tid, geometry_hash=geom,
        issued_at="2026-11-03T12:00:00+00:00", target_valid_time="2026-11-10T12:00:00+00:00", horizon_days=7,
    )
    k4["farm_id"] = fid_farm
    ledger.record_forecast_issuance(**k4)
    _commit_obs_event(
        wl, plot_id=pid, tenant_id=tid, geometry_hash=geom, scene_id="S2_CLD_OPEN", source="sentinel2",
        acquired_at="2026-11-09T12:00:00+00:00", committed_at="2026-11-09T18:00:00+00:00",
        cloud_score=0.88, valid_pixel_fraction=0.20, metrics={"ndvi_mean": 0.12},
    )

    # 5. awaiting_future_observations (open window 2026-11-17..2026-11-23, 0 events)
    k5 = _make_base_issuance_kwargs(
        forecast_id="fc_await_future", plot_id=pid, tenant_id=tid, geometry_hash=geom,
        issued_at="2026-11-09T12:00:00+00:00", target_valid_time="2026-11-20T12:00:00+00:00", horizon_days=11,
    )
    k5["farm_id"] = fid_farm
    ledger.record_forecast_issuance(**k5)

    # 6. incomparable (empty predicted_channels)
    k6 = _make_base_issuance_kwargs(
        forecast_id="fc_incomp", plot_id=pid, tenant_id=tid, geometry_hash=geom,
        issued_at="2026-11-09T12:00:00+00:00", target_valid_time="2026-11-22T12:00:00+00:00", horizon_days=13,
    )
    k6["farm_id"] = fid_farm
    k6["predicted_channels"] = {}
    ledger.record_forecast_issuance(**k6)

    rec = ledger.reconcile_with_worldline(
        plot_id=pid, tenant_id=tid, farm_id=fid_farm, geometry_hash=geom,
        worldline=wl, as_of_time="2026-11-10T18:00:00+00:00", prediction_source="bma",
    )
    disp = rec["window_dispositions"]
    assert disp == {
        "fc_scored": "scored",
        "fc_rejected": "observation_rejected",
        "fc_expired": "expired_unscored",
        "fc_await_qual": "awaiting_qualified_observation",
        "fc_await_future": "awaiting_future_observations",
        "fc_incomp": "incomparable",
    }
    w_counts = rec["summary"]["window_status_counts"]
    assert w_counts == {s: 1 for s in WINDOW_STATUS_VALUES}

    # Verify SQLite WAL mode & exact row counts
    scope = ledger._resolve_scope(plot_id=pid, tenant_id=tid, farm_id=fid_farm, geometry_hash=geom)
    db_path = ledger._sqlite_path(scope)
    assert db_path.is_file()
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("SELECT COUNT(*) FROM issuances").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 1

    # Read-only legacy af09076 partition preservation (does NOT create ledger.sqlite3)
    leg_root = tmp_path / "leg_ledger"
    leg_dir = leg_root / "t_leg" / "p_leg"
    leg_dir.mkdir(parents=True)
    leg_body = {
        "ledger_schema_version": "asmae_prospective_issuance_v1",
        "forecast_id": "fc_legacy_1",
        "plot_id": "p_leg",
        "tenant_id": "t_leg",
        "farm_id": "f_leg",
        "geometry_hash": "gh_leg",
        "issued_at": "2026-11-01T00:00:00+00:00",
        "knowledge_cutoff_time": "2026-11-01T00:00:00+00:00",
        "target_valid_time": "2026-12-01T00:00:00+00:00",
        "target_window_start": "2026-12-01T00:00:00+00:00",
        "target_window_end": "2026-12-05T00:00:00+00:00",
        "horizon_days": 30,
        "predicted_channels": {"ndvi": {"mean": 0.5, "sigma": 0.05}},
        "prev_record_sha256": "0" * 64,
    }
    canon = json.dumps(leg_body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    leg_row = {**leg_body, "record_sha256": hashlib.sha256(canon.encode("utf-8")).hexdigest()}
    (leg_dir / "issuances.jsonl").write_text(json.dumps(leg_row, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")

    cohort_sm = summarize_cohort_prospective_ledger(
        leg_root,
        [{"plot_id": "p_leg", "tenant_id": "t_leg", "farm_id": "f_leg", "geometry_hash": "gh_leg"}],
        as_of_time="2026-11-15T00:00:00+00:00",
    )
    assert cohort_sm["total_issuances"] == 1
    assert cohort_sm["legacy_incomplete_baseline_count"] == 1
    assert cohort_sm["per_plot"][0]["scope_partition_mode"] == "legacy_pre_v3_read_only"
    assert not (leg_dir / "ledger.sqlite3").exists()


def test_v3b_a01_issuance_retry_and_observable_receipts():
    """A01: Bounded retries on transient SQLite/lock IO errors + structured failure receipts without silent drop."""
    import sqlite3
    from services.agribrain.scripts.run_archive_pilot import _record_prospective_issuance_with_retry

    class _FlakyLedger:
        def __init__(self, fail_times: int):
            self.calls = 0
            self.fail_times = fail_times

        def record_forecast_issuance(self, **kwargs):
            self.calls += 1
            if self.calls <= self.fail_times:
                raise sqlite3.OperationalError("database is locked")

    ok_ledger = _FlakyLedger(fail_times=2)
    status_ok, rc_ok = _record_prospective_issuance_with_retry(
        ok_ledger,
        issuance_kwargs={"forecast_id": "fc_retry_ok", "plot_id": "p1", "horizon_days": 7, "weather_forecast": {"weather_forcing_sha256": "abc", "forcing_day_count": 7}},
        max_attempts=3,
        retry_delay_s=0.001,
    )
    assert status_ok == "issued"
    assert rc_ok["attempts"] == 3
    assert rc_ok["weather_forcing_sha256"] == "abc"

    fail_ledger = _FlakyLedger(fail_times=5)
    status_fail, rc_fail = _record_prospective_issuance_with_retry(
        fail_ledger,
        issuance_kwargs={"forecast_id": "fc_retry_fail", "plot_id": "p1", "horizon_days": 14},
        max_attempts=2,
        retry_delay_s=0.001,
    )
    assert status_fail == "failed"
    assert rc_fail["attempts"] == 2
    assert rc_fail["error_type"] == "OperationalError"



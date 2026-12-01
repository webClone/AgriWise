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


def test_v31_single_transaction_begin_immediate_and_sqlite_unique_fork_rejection(tmp_path: Path):
    """V3.1-B Task 1.1-1.3: Multi-thread RLock + BEGIN IMMEDIATE + UNIQUE(prev_*_sha256) prevent chain forks."""
    import sqlite3
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from services.agribrain.layer05_asmae.history.prospective_forecast_ledger import (
        ImmutableScoreError,
        _open_sqlite,
    )

    ledger = ProspectiveForecastLedger(tmp_path / "v31_conc_ledger", require_worldline_proof=False)
    plot_id = "p_v31_race"
    tenant_id = "t_v31_race"
    farm_id = "f_v31_race"
    geom = "geom_v31_race"

    # 1. Multi-thread contention inside same process (12 threads racing on 6 forecast_ids -> 6 linear rows, 6 dupes)
    barrier = threading.Barrier(12)

    def _issue_worker(idx: int) -> str:
        fid = f"fc_thread_{idx % 6}"
        kw = _make_base_issuance_kwargs(
            forecast_id=fid,
            plot_id=plot_id,
            tenant_id=tenant_id,
            geometry_hash=geom,
        )
        kw["farm_id"] = farm_id
        barrier.wait(timeout=10.0)
        try:
            ledger.record_forecast_issuance(**kw)
            return "committed"
        except ImmutableIssuanceError:
            return "duplicate"

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(_issue_worker, range(12)))
    assert outcomes.count("committed") == 6
    assert outcomes.count("duplicate") == 6

    # Multi-thread contention on score appending (12 threads racing on 6 forecast_ids -> 6 linear scores, 6 dupes)
    score_barrier = threading.Barrier(12)

    def _score_worker(idx: int) -> str:
        fid = f"fc_thread_{idx % 6}"
        score_barrier.wait(timeout=10.0)
        try:
            ledger.attach_realized_observation(
                forecast_id=fid,
                plot_id=plot_id,
                tenant_id=tenant_id,
                farm_id=farm_id,
                geometry_hash=geom,
                channel="ndvi",
                observed_at="2026-11-08T12:00:00+00:00",
                obs_committed_at="2026-11-08T18:00:00+00:00",
                observation_content_hash=f"{idx:064x}",
                y_obs=0.60,
            )
            return "scored"
        except ImmutableScoreError:
            return "duplicate_score"

    with ThreadPoolExecutor(max_workers=12) as pool:
        score_outcomes = list(pool.map(_score_worker, range(12)))
    assert score_outcomes.count("scored") == 6
    assert score_outcomes.count("duplicate_score") == 6

    verified = ledger.verify_chain_integrity(
        plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geom
    )
    assert verified["chain_valid"] is True
    assert verified["sqlite_verified"] is True
    assert verified["anchor_verified"] is True
    assert verified["issuance_count"] == 6
    assert verified["score_count"] == 6

    # 2. Direct SQLite connection race bypassing process lock: UNIQUE(prev_record_sha256) & UNIQUE(prev_score_sha256)
    scope = ledger._resolve_scope(plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geom)
    db_path = ledger._sqlite_path(scope)
    with _open_sqlite(db_path) as conn1, _open_sqlite(db_path) as conn2:
        indexes = {
            row[1]
            for tbl in ("issuances", "scores")
            for row in conn1.execute(f"PRAGMA index_list({tbl})").fetchall()
        }
        assert "idx_issuances_prev_record_sha256" in indexes
        assert "idx_scores_prev_score_sha256" in indexes

        iss_head = str(
            conn1.execute("SELECT record_sha256 FROM issuances ORDER BY seq DESC LIMIT 1").fetchone()[0]
        )
        scr_head = str(
            conn1.execute("SELECT score_sha256 FROM scores ORDER BY seq DESC LIMIT 1").fetchone()[0]
        )

        # Simulate two raw writers attempting to fork from the exact same prev_record_sha256 inside separate transactions
        conn1.execute("BEGIN IMMEDIATE;")
        conn1.execute(
            """
            INSERT INTO issuances (
                forecast_id, plot_id, tenant_id, farm_id, geometry_hash,
                issued_at, target_valid_time, target_window_start, target_window_end,
                horizon_days, prev_record_sha256, record_sha256, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "fork_writer_1", plot_id, tenant_id, farm_id, geom,
                "2026-11-01T12:00:00+00:00", "2026-11-08T12:00:00+00:00",
                "2026-11-05T12:00:00+00:00", "2026-11-11T12:00:00+00:00",
                7, iss_head, "1" * 64, "{}",
            ),
        )
        conn1.commit()

        with pytest.raises(sqlite3.IntegrityError):
            conn2.execute("BEGIN IMMEDIATE;")
            try:
                conn2.execute(
                    """
                    INSERT INTO issuances (
                        forecast_id, plot_id, tenant_id, farm_id, geometry_hash,
                        issued_at, target_valid_time, target_window_start, target_window_end,
                        horizon_days, prev_record_sha256, record_sha256, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "fork_writer_2", plot_id, tenant_id, farm_id, geom,
                        "2026-11-01T12:00:00+00:00", "2026-11-08T12:00:00+00:00",
                        "2026-11-05T12:00:00+00:00", "2026-11-11T12:00:00+00:00",
                        7, iss_head, "2" * 64, "{}",
                    ),
                )
                conn2.commit()
            except Exception:
                conn2.rollback()
                raise

        # Same direct fork rejection on scores(prev_score_sha256)
        conn1.execute("BEGIN IMMEDIATE;")
        conn1.execute(
            """
            INSERT INTO scores (
                score_id, forecast_id, channel, issuance_record_sha256,
                prev_score_sha256, score_sha256, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("fork_scr_1", "fork_writer_1", "ndvi", "1" * 64, scr_head, "3" * 64, "{}"),
        )
        conn1.commit()

        with pytest.raises(sqlite3.IntegrityError):
            conn2.execute("BEGIN IMMEDIATE;")
            try:
                conn2.execute(
                    """
                    INSERT INTO scores (
                        score_id, forecast_id, channel, issuance_record_sha256,
                        prev_score_sha256, score_sha256, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    ("fork_scr_2", "fork_writer_1", "ndmi", "1" * 64, scr_head, "4" * 64, "{}"),
                )
                conn2.commit()
            except Exception:
                conn2.rollback()
                raise


def test_v31_crash_recovery_post_sqlite_commit_vs_tamper_truncation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """V3.1-B Task 1.4: Replay committed SQLite tail when .pending_append.json exists; fail closed without it."""
    ledger = ProspectiveForecastLedger(tmp_path / "v31_crash_ledger", require_worldline_proof=False)
    plot_id = "p_crash"
    tenant_id = "t_crash"
    farm_id = "f_crash"
    geom = "geom_crash"

    kw1 = _make_base_issuance_kwargs(forecast_id="fc_c1", plot_id=plot_id, tenant_id=tenant_id, geometry_hash=geom)
    kw1["farm_id"] = farm_id
    ledger.record_forecast_issuance(**kw1)

    # Simulate process crash right AFTER SQLite COMMIT + .pending_append.json write, BEFORE JSONL & anchor flush
    orig_sync = ledger._sync_committed_jsonl_and_anchor

    def _crash_after_sqlite_commit(**kwargs):
        raise RuntimeError("simulated_crash_after_sqlite_commit")

    monkeypatch.setattr(ledger, "_sync_committed_jsonl_and_anchor", _crash_after_sqlite_commit)
    kw2 = _make_base_issuance_kwargs(forecast_id="fc_c2", plot_id=plot_id, tenant_id=tenant_id, geometry_hash=geom)
    kw2["farm_id"] = farm_id
    with pytest.raises(RuntimeError, match="simulated_crash_after_sqlite_commit"):
        ledger.record_forecast_issuance(**kw2)

    scope = ledger._resolve_scope(plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geom)
    wal_path = ledger._wal_path(scope)
    iss_path = ledger._issuance_path(scope)
    assert wal_path.is_file()
    assert len(iss_path.read_text(encoding="utf-8").splitlines()) == 1  # JSONL still has 1 row while SQLite has 2!

    monkeypatch.setattr(ledger, "_sync_committed_jsonl_and_anchor", orig_sync)
    rec_info = ledger.verify_chain_integrity(
        plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geom
    )
    assert rec_info["chain_valid"] is True
    assert rec_info["sqlite_verified"] is True
    assert rec_info["anchor_verified"] is True
    assert rec_info["issuance_count"] == 2
    assert not wal_path.exists()
    assert len(iss_path.read_text(encoding="utf-8").splitlines()) == 2
    assert any(ev.get("action") == "replayed_committed_sqlite_tail_to_jsonl" for ev in ledger._last_recovery_events)

    # Also test crash recovery on score receipt after SQLite COMMIT before scores.jsonl/anchor flush
    ledger.attach_realized_observation(
        forecast_id="fc_c1",
        plot_id=plot_id,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=geom,
        channel="ndvi",
        observed_at="2026-11-08T12:00:00+00:00",
        obs_committed_at="2026-11-08T18:00:00+00:00",
        observation_content_hash="a" * 64,
        y_obs=0.60,
    )
    monkeypatch.setattr(ledger, "_sync_committed_jsonl_and_anchor", _crash_after_sqlite_commit)
    with pytest.raises(RuntimeError, match="simulated_crash_after_sqlite_commit"):
        ledger.attach_realized_observation(
            forecast_id="fc_c2",
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geom,
            channel="ndvi",
            observed_at="2026-11-08T12:00:00+00:00",
            obs_committed_at="2026-11-08T18:00:00+00:00",
            observation_content_hash="b" * 64,
            y_obs=0.59,
        )
    scr_path = ledger._scores_path(scope)
    assert wal_path.is_file()
    assert len(scr_path.read_text(encoding="utf-8").splitlines()) == 1

    monkeypatch.setattr(ledger, "_sync_committed_jsonl_and_anchor", orig_sync)
    rec_scr_info = ledger.verify_chain_integrity(
        plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geom
    )
    assert rec_scr_info["chain_valid"] is True
    assert rec_scr_info["score_count"] == 2
    assert not wal_path.exists()
    assert len(scr_path.read_text(encoding="utf-8").splitlines()) == 2

    # Deliberate truncation of scores.jsonl WITHOUT .pending_append.json MUST raise IntegrityTamperError!
    scr_lines = scr_path.read_text(encoding="utf-8").splitlines(keepends=True)
    scr_path.write_text("".join(scr_lines[:1]), encoding="utf-8")
    assert not wal_path.exists()
    with pytest.raises(IntegrityTamperError):
        ledger.verify_chain_integrity(
            plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geom
        )


def test_v31_query_as_of_freezes_baselines_spatial_surfaces_and_channel_grids_and_pipeline_e2e(tmp_path: Path):
    """V3.1-B Tasks 2 & 3: Frozen baselines/spatial grids at issuance + live NPZ ingestion, scoring & qualification."""
    import numpy as np

    from services.agribrain.geometry_contract import compute_geometry_hash
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    poly = {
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
    geom_hash = compute_geometry_hash(poly)
    plot_id = "plot_v31_spatial"
    tenant_id = "tenant_v31"
    farm_id = "farm_v31"

    class _LocalSceneStore:
        def __init__(self, base_dir: Path) -> None:
            self.base_dir = str(base_dir)
            base_dir.mkdir(parents=True, exist_ok=True)
            self.raster_store = RasterStore()

    scene_store = _LocalSceneStore(tmp_path / "scenes" / plot_id)
    rs = scene_store.raster_store
    H_r, W_r = 24, 24
    dx = (2.660 - 2.655) / W_r
    dy = (36.512 - 36.507) / H_r
    transform = [2.655, dx, 0.0, 36.512, 0.0, -dy]

    yy, xx = np.meshgrid(np.linspace(-1.0, 1.0, H_r), np.linspace(-1.0, 1.0, W_r), indexing="ij")
    spatial_grad = 0.06 * xx - 0.04 * yy  # deterministic spatial gradient across parcel

    def _write_s2_scene(scene_id: str, acq_iso: str, base_ndvi: float) -> Path:
        sdir = Path(scene_store.base_dir) / scene_id
        sdir.mkdir(parents=True, exist_ok=True)
        target_ndvi = np.clip(base_ndvi + spatial_grad, 0.15, 0.88)
        b04 = np.full((H_r, W_r), 0.08, dtype=np.float32)
        b08 = (b04 * (1.0 + target_ndvi) / np.maximum(0.05, 1.0 - target_ndvi)).astype(np.float32)
        b11 = (b08 * 0.62).astype(np.float32)
        scl = np.full((H_r, W_r), 4, dtype=np.int16)
        rs.save_band(str(sdir / "B04.npz"), b04)
        rs.save_band(str(sdir / "B08.npz"), b08)
        rs.save_band(str(sdir / "B11.npz"), b11)
        rs.save_band(str(sdir / "SCL.npz"), scl)
        (sdir / "metadata.json").write_text(
            json.dumps({
                "scene_id": scene_id,
                "sensor": "sentinel2",
                "acquisition_datetime": acq_iso,
                "crs": "EPSG:4326",
                "transform": transform,
                "width": W_r,
                "height": H_r,
            }),
            encoding="utf-8",
        )
        return sdir

    def _write_s1_scene(scene_id: str, acq_iso: str, base_vv_db: float = -11.0) -> Path:
        sdir = Path(scene_store.base_dir) / scene_id
        sdir.mkdir(parents=True, exist_ok=True)
        vv = (base_vv_db + 1.5 * xx - 1.0 * yy).astype(np.float32)
        vh = (vv - 6.0).astype(np.float32)
        rs.save_band(str(sdir / "VV.npz"), vv)
        rs.save_band(str(sdir / "VH.npz"), vh)
        (sdir / "metadata.json").write_text(
            json.dumps({
                "scene_id": scene_id,
                "sensor": "sentinel1",
                "acquisition_datetime": acq_iso,
                "crs": "EPSG:4326",
                "transform": transform,
                "width": W_r,
                "height": H_r,
            }),
            encoding="utf-8",
        )
        return sdir

    wl = CanonicalWorldlineService(root=tmp_path / "wl", require_durable_anchor=False)
    weather = {}
    d_cur = datetime(2025, 10, 1, tzinfo=timezone.utc).date()
    d_end = datetime(2026, 12, 25, tzinfo=timezone.utc).date()
    while d_cur <= d_end:
        weather[d_cur.isoformat()] = {
            "temp_max": 24.0,
            "temp_min": 12.0,
            "precipitation": 2.0 if d_cur.day in (5, 18) else 0.0,
            "et0": 3.1,
            "available_at": (d_cur + timedelta(days=1)).isoformat() + "T00:00:00+00:00",
        }
        d_cur += timedelta(days=1)

    # Prior-year November observations (populates causal DOY climatology y_clim!) + current-year S2 & S1 stack
    hist_schedule = [
        ("S2_20251105", "sentinel2", "2025-11-05T10:30:00+00:00", 0.52),
        ("S2_20251112", "sentinel2", "2025-11-12T10:30:00+00:00", 0.54),
        ("S1_20261010", "sentinel1", "2026-10-10T17:30:00+00:00", -11.5),
        ("S2_20261012", "sentinel2", "2026-10-12T10:30:00+00:00", 0.55),
        ("S1_20261020", "sentinel1", "2026-10-20T17:30:00+00:00", -11.2),
        ("S2_20261022", "sentinel2", "2026-10-22T10:30:00+00:00", 0.58),
        ("S1_20261029", "sentinel1", "2026-10-29T17:30:00+00:00", -10.9),
        ("S2_20261031", "sentinel2", "2026-10-31T10:30:00+00:00", 0.61),
    ]
    for sid, src, acq_iso, val in hist_schedule:
        if src == "sentinel2":
            _write_s2_scene(sid, acq_iso, val)
            metrics = {"ndvi_mean": val}
        else:
            _write_s1_scene(sid, acq_iso, val)
            metrics = {"vv_mean_db": val, "vh_mean_db": val - 6.0}
        acq_dt = datetime.fromisoformat(acq_iso)
        _commit_obs_event(
            wl,
            plot_id=plot_id,
            tenant_id=tenant_id,
            geometry_hash=geom_hash,
            scene_id=sid,
            source=src,
            acquired_at=acq_iso,
            committed_at=(acq_dt + timedelta(hours=3)).isoformat(),
            metrics=metrics,
        )

    recon = HistoricalStateReconstructor(
        worldline=wl,
        checkpoint_root=tmp_path / "cp",
        scene_store=scene_store,
        n_ensemble=10,
    )
    recon.reconstruct(
        plot_id=plot_id,
        geometry_hash=geom_hash,
        tenant_id=tenant_id,
        daily_weather=weather,
        polygon_geojson=poly,
        emit_worldline_posterior=False,
    )

    t_issue = "2026-11-01T12:00:00+00:00"
    q_as_of = recon.query_as_of(
        plot_id=plot_id,
        geometry_hash=geom_hash,
        valid_time_T=t_issue,
        knowledge_cutoff_K=t_issue,
        tenant_id=tenant_id,
        daily_weather=weather,
        polygon_geojson=poly,
        forecast_horizons_days=(7, 14, 30),
    )

    can_grid = q_as_of["canonical_grid"]
    assert can_grid is not None
    H_c, W_c = int(can_grid["height"]), int(can_grid["width"])
    fcs = {fc["horizon_days"]: fc for fc in q_as_of["causal_forecasts"]}
    assert set(fcs.keys()) == {7, 14, 30}

    fc7 = fcs[7]
    fc14 = fcs[14]
    fc30 = fcs[30]

    # Check frozen spatial_forecast_surfaces and lead-time uncertainty growth
    surf_types_7 = {s["surface_type"]: s for s in fc7["spatial_forecast_surfaces"]}
    for expected_st in (
        "ASMAE_VIGOR",
        "ASMAE_CANOPY_WATER",
        "ASMAE_ROOT_ZONE_WATER",
        "ASMAE_LAI",
        "ASMAE_STRUCTURE",
        "ASMAE_SURFACE_WETNESS_EVENT",
    ):
        assert expected_st in surf_types_7
        s_obj = surf_types_7[expected_st]
        assert s_obj["can_render_pixels"] is True
        assert s_obj["epistemic_tag"] == "causal_forward_forecast_diagnostic"
        assert s_obj["horizon_days"] == 7
        assert len(s_obj["values"]) == H_c and len(s_obj["values"][0]) == W_c
        assert len(s_obj["uncertainty"]) == H_c and len(s_obj["uncertainty"][0]) == W_c

    vig_sig_7 = next(s["sigma_mean"] for s in fc7["spatial_forecast_surfaces"] if s["surface_type"] == "ASMAE_VIGOR")
    vig_sig_14 = next(s["sigma_mean"] for s in fc14["spatial_forecast_surfaces"] if s["surface_type"] == "ASMAE_VIGOR")
    vig_sig_30 = next(s["sigma_mean"] for s in fc30["spatial_forecast_surfaces"] if s["surface_type"] == "ASMAE_VIGOR")
    assert vig_sig_7 < vig_sig_14 < vig_sig_30

    # Check frozen baselines & channel spatial grids
    for ch_k in ("ndvi", "ndmi", "sar_vv", "sar_vh"):
        ch_fc = fc7["predicted_channels"][ch_k]
        assert ch_fc["y_pers"] is not None
        assert ch_fc["y_pers_observed_at"] is not None
        assert datetime.fromisoformat(ch_fc["y_pers_observed_at"]) <= datetime.fromisoformat(t_issue)
        assert "spatial_grid" in ch_fc and "spatial_sigma_grid" in ch_fc
        assert len(ch_fc["spatial_grid"]) == H_c and len(ch_fc["spatial_grid"][0]) == W_c
    assert fc7["predicted_channels"]["ndvi"]["y_clim"] is not None

    # Verify CausalIssuanceViolation when y_pers_observed_at > issued_at
    ledger = ProspectiveForecastLedger(tmp_path / "v31_pipe_ledger", require_worldline_proof=True)
    bad_pers_kw = _make_base_issuance_kwargs(
        forecast_id="fc_future_pers",
        plot_id=plot_id,
        tenant_id=tenant_id,
        geometry_hash=geom_hash,
        issued_at=t_issue,
        target_valid_time=fc7["target_valid_time"],
    )
    bad_pers_kw["farm_id"] = farm_id
    bad_pers_kw["predicted_channels"]["ndvi"]["y_pers_observed_at"] = "2026-11-02T00:00:00+00:00"
    with pytest.raises(CausalIssuanceViolation, match="y_pers_observed_at"):
        ledger.record_forecast_issuance(**bad_pers_kw)

    # Record genuine h=7, 14, 30 prospective issuances
    t_issue_dt = datetime.fromisoformat(t_issue)
    for h_d, fc_item in fcs.items():
        ledger.record_forecast_issuance(
            forecast_id=f"prosp_init_h{h_d}",
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geom_hash,
            issued_at=t_issue,
            knowledge_cutoff_time=t_issue,
            target_valid_time=fc_item["target_valid_time"],
            target_window_start=fc_item["target_window_start"],
            target_window_end=fc_item["target_window_end"],
            issuance_cycle_id="cycle_20261101",
            horizon_days=h_d,
            model_version=q_as_of["model_version"],
            calibration_version=q_as_of["calibration_version"],
            state_schema_version="asmae_state_v1_13",
            input_manifest_hash=q_as_of["input_manifest_hash"],
            observation_lineage_hash=q_as_of["observation_lineage_hash"],
            crop_chronology_hash=q_as_of["crop_chronology_hash"],
            weather_lineage_hash=q_as_of["weather_lineage_hash"],
            specialist_config_hash=q_as_of["specialist_config_hash"],
            complete_model_state={
                "state_means": q_as_of["state_means"],
                "spatial_forecast_surfaces": fc_item["spatial_forecast_surfaces"],
            },
            crop_posterior={"crop": "citrus", "crop_identity_verified": False},
            weather_forecast=fc_item["weather_forecast"],
            channel_calibration=q_as_of["channel_calibration"],
            specialist_outputs={},
            bma_weights=fc_item["bma_weights"],
            predicted_channels=fc_item["predicted_channels"],
            server_now_override=t_issue_dt,
        )

    pipeline = ProspectiveObservationScoringPipeline(
        worldline=wl,
        ledger=ledger,
        scene_store=scene_store,
        reconstructor=recon,
    )

    # Initial qualification: awaiting prospective observations
    q_init = pipeline.evaluate_continuous_qualification(
        plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geom_hash
    )
    assert q_init["qualification_passed"] is False
    assert q_init["qualification_status"] == "HOLD_AWAITING_PROSPECTIVE_OBSERVATIONS"

    # Real +7d Sentinel-2 scene lands on disk in scene_store on 2026-11-08
    fut_acq = "2026-11-08T10:30:00+00:00"
    _write_s2_scene("S2_LIVE_20261108", fut_acq, 0.62)

    # Reject caller-forged y_obs kwarg or inside qualified_scene
    with pytest.raises(ObservationQualificationError, match="caller_forged"):
        pipeline.ingest_and_score_observation(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geom_hash,
            polygon_geojson=poly,
            qualified_scene={
                "scene_id": "S2_LIVE_20261108",
                "source": "sentinel2",
                "acquisition_time": fut_acq,
                "y_obs": 0.99,
            },
        )
    with pytest.raises(ObservationQualificationError, match="caller_forged"):
        pipeline.ingest_and_score_observation(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geom_hash,
            polygon_geojson=poly,
            qualified_scene={
                "scene_id": "S2_LIVE_20261108",
                "source": "sentinel2",
                "acquisition_time": fut_acq,
            },
            y_obs=0.99,
        )
    # Reject mock or mismatched source_content_hash
    with pytest.raises(ObservationQualificationError, match="mock"):
        pipeline.ingest_and_score_observation(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geom_hash,
            polygon_geojson=poly,
            qualified_scene={
                "scene_id": "S2_LIVE_20261108",
                "source": "sentinel2",
                "acquisition_time": fut_acq,
                "source_content_hash": "hash_mock",
            },
        )
    with pytest.raises(ObservationQualificationError, match="mismatch"):
        pipeline.ingest_and_score_observation(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geom_hash,
            polygon_geojson=poly,
            qualified_scene={
                "scene_id": "S2_LIVE_20261108",
                "source": "sentinel2",
                "acquisition_time": fut_acq,
                "source_content_hash": "sha256:" + ("f" * 64),
            },
        )

    # Genuine ingestion + scoring + next-cycle issuance
    live_res = pipeline.ingest_and_score_observation(
        plot_id=plot_id,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=geom_hash,
        polygon_geojson=poly,
        qualified_scene={
            "scene_id": "S2_LIVE_20261108",
            "source": "sentinel2",
            "acquisition_time": fut_acq,
            "cloud_score": 0.02,
            "quality_score": 0.98,
            "valid_pixel_fraction": 0.99,
            "resolution_m": 10.0,
            # Deliberately pass spoofed metrics scalar to prove pipeline strips it & uses real NPZ pixels!
            "metrics": {"ndvi_mean": -0.95},
        },
        issue_next_forecasts=True,
        daily_weather=weather,
    )
    assert live_res["observation_already_committed"] is False
    assert live_res["source_content_hash"].startswith("sha256:")
    assert live_res["extracted_channels"]["ndvi"] > 0.50  # loaded from real NPZ, NOT spoofed -0.95!
    assert live_res["scored_now_count"] == 2  # ndvi + ndmi on prosp_init_h7!
    assert len(live_res["next_cycle_issuances"]) == 3  # +7d, +14d, +30d next cycle

    ndvi_rec = next(r for r in live_res["scored_receipts"] if r["channel"] == "ndvi")
    assert ndvi_rec["worldline_verified"] is True
    assert ndvi_rec["baseline_frozen_at_issuance"] is True
    assert ndvi_rec["raster_content_hash_reverified"] is True
    assert ndvi_rec["persistence_squared_error"] is not None
    sp_v = ndvi_rec["spatial_verification"]
    assert sp_v is not None and sp_v["evaluated"] is True
    assert sp_v["grid_identity_verified"] is True
    assert isinstance(sp_v.get("grid_identity_hash"), str) and len(sp_v["grid_identity_hash"]) == 64
    assert sp_v["spatial_rmse"] is not None and sp_v["spatial_mae"] is not None
    assert sp_v["spatial_pearson_r"] is not None and sp_v["spatial_pearson_r"] > 0.75
    assert live_res["qualification"]["qualification_status"] == "HOLD_INSUFFICIENT_INDEPENDENT_CYCLES"
    assert live_res["qualification"]["spatial_verified_score_count"] >= 1

    # Duplicate re-delivery of the exact same scene -> 100% idempotent, zero duplicate worldline events or scores
    wl_count_before = len(wl.load_all_events(plot_id=plot_id, tenant_id=tenant_id))
    dup_res = pipeline.ingest_and_score_observation(
        plot_id=plot_id,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=geom_hash,
        polygon_geojson=poly,
        qualified_scene={
            "scene_id": "S2_LIVE_20261108",
            "source": "sentinel2",
            "acquisition_time": fut_acq,
            "cloud_score": 0.02,
            "quality_score": 0.98,
            "valid_pixel_fraction": 0.99,
            "resolution_m": 10.0,
        },
    )
    assert dup_res["observation_already_committed"] is True
    assert dup_res["observation_event_id"] == live_res["observation_event_id"]
    assert dup_res["scored_now_count"] == 0
    assert dup_res["already_scored_skipped"] >= 2
    assert len(wl.load_all_events(plot_id=plot_id, tenant_id=tenant_id)) == wl_count_before


def test_v31_continuous_qualification_gates_progression(tmp_path: Path):
    """V3.1-B Task 3.3: Verify continuous qualification gates across 12+ cycles, 2+ horizon buckets, skill & crop gate."""
    from unittest.mock import patch

    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    wl = CanonicalWorldlineService(root=tmp_path / "wl_q", require_durable_anchor=False)
    ledger = ProspectiveForecastLedger(tmp_path / "ledger_q", require_worldline_proof=True)
    pipeline = ProspectiveObservationScoringPipeline(worldline=wl, ledger=ledger)

    plot_id = "plot_qual_12"
    tenant_id = "tenant_qual"
    farm_id = "farm_qual"
    geom = "geom_qual_01"
    base_dt = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)

    # Issue and worldline-score 12 independent cycles across 2 horizon buckets (7d and 14d) where model beats persistence
    for cyc in range(12):
        iss_dt = base_dt + timedelta(days=cyc * 15)
        for h_days in (7, 14):
            target_dt = iss_dt + timedelta(days=h_days)
            kw = _make_base_issuance_kwargs(
                forecast_id=f"fc_q_{cyc}_h{h_days}",
                plot_id=plot_id,
                tenant_id=tenant_id,
                geometry_hash=geom,
                issued_at=iss_dt.isoformat(),
                target_valid_time=target_dt.isoformat(),
                horizon_days=h_days,
            )
            kw["farm_id"] = farm_id
            kw["issuance_cycle_id"] = f"cycle_{cyc:02d}"
            kw["crop_posterior"] = {
                "crop": "citrus",
                "crop_identity_verified": False,
                "crop_season_id": "citrus_cycle_2025" if cyc < 6 else "citrus_cycle_2026",
            }
            # True obs will be 0.62 -> model mean 0.61 (err=0.01, |z|=0.2) beats frozen y_pers=0.52 (err=0.10)!
            kw["predicted_channels"]["ndvi"] = {
                "mean": 0.61 if cyc < 10 else 0.68,  # 10/12 within 1sigma (~0.833), 12/12 within 2sigma (1.0)
                "raw_mean": 0.60,
                "bma_mean": 0.61,
                "sigma": 0.05,
                "raw_sigma": 0.06,
                "bma_sigma": 0.05,
                "y_pers": 0.52,
                "y_pers_observed_at": (iss_dt - timedelta(days=2)).isoformat(),
                "y_clim": 0.54,
            }
            ledger.record_forecast_issuance(**kw, server_now_override=iss_dt)

            ev = _commit_obs_event(
                wl,
                plot_id=plot_id,
                tenant_id=tenant_id,
                geometry_hash=geom,
                scene_id=f"S2_Q_{cyc}_H{h_days}",
                source="sentinel2",
                acquired_at=target_dt.isoformat(),
                committed_at=(target_dt + timedelta(hours=4)).isoformat(),
                metrics={"ndvi_mean": 0.62},
            )
            with patch(
                "services.agribrain.layer05_asmae.history.prospective_scoring_pipeline.datetime"
            ) as mock_dt:
                mock_dt.now.return_value = target_dt + timedelta(hours=5)
                mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
                pipeline.ingest_and_score_observation(
                    plot_id=plot_id,
                    tenant_id=tenant_id,
                    farm_id=farm_id,
                    geometry_hash=geom,
                    observation_event_id=ev["event_id"],
                    as_of_time=(target_dt + timedelta(hours=5)).isoformat(),
                )

    # All statistical gates met, but crop_identity_verified is False on issuances -> MUST hold on crop identity!
    q_unverified_crop = pipeline.evaluate_continuous_qualification(
        plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=geom
    )
    assert q_unverified_crop["qualification_passed"] is False
    assert q_unverified_crop["qualification_status"] == "HOLD_UNVERIFIED_CROP_IDENTITY"
    assert q_unverified_crop["effective_independent_cycle_count"] == 12
    assert q_unverified_crop["verified_score_count"] == 24
    assert q_unverified_crop["mse_skill_vs_frozen_persistence"] > 0.5
    assert "unverified_crop_identity" in q_unverified_crop["block_reasons"]

    # V43-P1-05: Passing crop_identity_verified=True at scoring time MUST NOT promote unverified issuances!
    q_cannot_promote = pipeline.evaluate_continuous_qualification(
        plot_id=plot_id,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=geom,
        crop_identity_verified=True,
    )
    assert q_cannot_promote["qualification_passed"] is False
    assert q_cannot_promote["qualification_status"] == "HOLD_UNVERIFIED_CROP_IDENTITY"
    assert q_cannot_promote["per_issuance_bitemporal_chronology_enforced"] is True

    # When issuances themselves carry verified crop identity + timely crop_confirmed_at, all gates pass!
    plot_id_ver = "plot_qual_12_verified"
    for cyc in range(12):
        iss_dt = base_dt + timedelta(days=cyc * 15)
        for h_days in (7, 14):
            target_dt = iss_dt + timedelta(days=h_days)
            kw = _make_base_issuance_kwargs(
                forecast_id=f"fc_qv_{cyc}_h{h_days}",
                plot_id=plot_id_ver,
                tenant_id=tenant_id,
                geometry_hash=geom,
                issued_at=iss_dt.isoformat(),
                target_valid_time=target_dt.isoformat(),
                horizon_days=h_days,
            )
            kw["farm_id"] = farm_id
            kw["issuance_cycle_id"] = f"cycle_v_{cyc:02d}"
            kw["crop_posterior"] = {
                "crop": "citrus",
                "crop_identity_verified": True,
                "crop_confirmed_at": iss_dt.isoformat(),
                "crop_season_id": "citrus_cycle_2025" if cyc < 6 else "citrus_cycle_2026",
            }
            kw["predicted_channels"]["ndvi"] = {
                "mean": 0.61 if cyc < 10 else 0.68,
                "raw_mean": 0.60,
                "bma_mean": 0.61,
                "sigma": 0.05,
                "raw_sigma": 0.06,
                "bma_sigma": 0.05,
                "y_pers": 0.52,
                "y_pers_observed_at": (iss_dt - timedelta(days=2)).isoformat(),
                "y_clim": 0.54,
            }
            ledger.record_forecast_issuance(**kw, server_now_override=iss_dt)

            ev = _commit_obs_event(
                wl,
                plot_id=plot_id_ver,
                tenant_id=tenant_id,
                geometry_hash=geom,
                scene_id=f"S2_QV_{cyc}_H{h_days}",
                source="sentinel2",
                acquired_at=target_dt.isoformat(),
                committed_at=(target_dt + timedelta(hours=4)).isoformat(),
                metrics={"ndvi_mean": 0.62},
            )
            with patch(
                "services.agribrain.layer05_asmae.history.prospective_scoring_pipeline.datetime"
            ) as mock_dt:
                mock_dt.now.return_value = target_dt + timedelta(hours=5)
                mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
                pipeline.ingest_and_score_observation(
                    plot_id=plot_id_ver,
                    tenant_id=tenant_id,
                    farm_id=farm_id,
                    geometry_hash=geom,
                    observation_event_id=ev["event_id"],
                    as_of_time=(target_dt + timedelta(hours=5)).isoformat(),
                )

    q_passed = pipeline.evaluate_continuous_qualification(
        plot_id=plot_id_ver,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=geom,
    )
    assert q_passed["qualification_passed"] is True
    assert q_passed["qualification_status"] == "QUALIFIED_PROSPECTIVE_WORLD_MODEL"
    assert q_passed["block_reasons"] == []


def test_v31_workspace_legacy_18_issuances_strict_byte_for_byte_preservation(tmp_path: Path):
    """V3.1-B Task 5: Real workspace pre-V3 18 cohort issuances stay read-only with unchanged SHA-256 digests."""
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    repo_root = Path(__file__).resolve().parents[4]
    ws_ledger_root = repo_root / "services" / "agribrain" / "artifacts" / "prospective_forecast_ledger"
    legacy_tenant_dir = ws_ledger_root / "697ddd3bd4195b809226a67b"
    if not legacy_tenant_dir.is_dir():
        pytest.skip("Workspace pre-V3 prospective_forecast_ledger cohort directory not present")

    def _snapshot_digests(base: Path) -> dict[str, str]:
        snap: dict[str, str] = {}
        for f in sorted(base.rglob("*")):
            if f.is_file():
                snap[str(f.relative_to(base))] = hashlib.sha256(f.read_bytes()).hexdigest()
        return snap

    before_digests = _snapshot_digests(legacy_tenant_dir)
    plot_scopes = []
    for p_dir in sorted(legacy_tenant_dir.iterdir()):
        iss_f = p_dir / "issuances.jsonl"
        if p_dir.is_dir() and iss_f.is_file():
            first_row = json.loads(iss_f.read_text(encoding="utf-8").splitlines()[0])
            plot_scopes.append({
                "plot_id": first_row["plot_id"],
                "tenant_id": first_row["tenant_id"],
                "farm_id": first_row.get("farm_id"),
                "geometry_hash": first_row.get("geometry_hash"),
            })

    assert len(plot_scopes) == 6
    # Verify all 18 pre-V3 legacy issuance lines remain present on disk in legacy_tenant_dir
    legacy_line_count = sum(
        len([ln for ln in (p_dir / "issuances.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()])
        for p_dir in sorted(legacy_tenant_dir.iterdir())
        if p_dir.is_dir() and (p_dir / "issuances.jsonl").is_file()
    )
    assert legacy_line_count == 18

    cohort_summary = summarize_cohort_prospective_ledger(ws_ledger_root, plot_scopes)
    assert cohort_summary["chain_integrity_valid"] is True
    assert cohort_summary["total_issuances"] >= 18
    legacy_plot_count = sum(
        1 for p_entry in cohort_summary["per_plot"] if p_entry["scope_partition_mode"] == "legacy_pre_v3_read_only"
    )
    v4_wal_plot_count = sum(
        1 for p_entry in cohort_summary["per_plot"] if p_entry["scope_partition_mode"] == "v3_4part_sqlite_wal"
    )
    assert legacy_plot_count + v4_wal_plot_count == 6
    if legacy_plot_count == 6:
        assert cohort_summary["legacy_incomplete_baseline_count"] == 18
    else:
        for p_entry in cohort_summary["per_plot"]:
            if p_entry["scope_partition_mode"] == "v3_4part_sqlite_wal":
                assert p_entry["sqlite_verified"] is True
                assert p_entry["issuance_count"] >= 3

    empty_wl = CanonicalWorldlineService(root=tmp_path / "empty_wl", require_durable_anchor=False)
    ws_ledger = ProspectiveForecastLedger(ws_ledger_root, require_worldline_proof=True)
    for sc in plot_scopes:
        rec = ws_ledger.reconcile_with_worldline(
            plot_id=sc["plot_id"],
            tenant_id=sc["tenant_id"],
            farm_id=sc["farm_id"],
            geometry_hash=sc["geometry_hash"],
            worldline=empty_wl,
        )
        assert rec["scored_now_count"] == 0

    pipeline = ProspectiveObservationScoringPipeline(worldline=empty_wl, ledger=ws_ledger)
    qual = pipeline.evaluate_continuous_qualification(plot_scopes=plot_scopes)
    assert qual["qualification_passed"] is False

    # Critical invariant: legacy pre-V3 18 issuances directory MUST remain 100% byte-for-byte untouched!
    after_digests = _snapshot_digests(legacy_tenant_dir)
    assert after_digests == before_digests





def test_v4_p1_01_prevent_prospective_backdating_and_exclude_historical_simulations(tmp_path: Path):
    """P1-01: Reject backdated live issuances, quarantine historical backtests, and enforce server UTC clock."""
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    wl = CanonicalWorldlineService(root=tmp_path / "wl_p101", require_durable_anchor=False)
    strict_ledger = ProspectiveForecastLedger(
        tmp_path / "ledger_p101",
        require_worldline_proof=True,
        enforce_server_issuance_clock=True,
    )

    # 1. Backdated issuance on clock-enforced ledger MUST raise CausalIssuanceViolation
    backdated_kw = _make_base_issuance_kwargs(
        forecast_id="fc_backdated_rejected",
        plot_id="p_p101",
        tenant_id="t_p101",
        geometry_hash="g_p101",
        issued_at="2025-10-02T12:00:00+00:00",
        target_valid_time="2025-10-09T12:00:00+00:00",
        horizon_days=7,
    )
    backdated_kw["farm_id"] = "f_p101"
    with pytest.raises(CausalIssuanceViolation, match="prospective_issuance_backdating_forbidden"):
        strict_ledger.record_forecast_issuance(**backdated_kw)

    # 2. Explicit allow_historical_backtest=True is permitted but stamped NON_PROSPECTIVE & excluded from qualification
    pipeline = ProspectiveObservationScoringPipeline(worldline=wl, ledger=strict_ledger)
    base_dt = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)
    for cyc in range(12):
        iss_dt = base_dt + timedelta(days=cyc * 15)
        for h_days in (7, 14):
            target_dt = iss_dt + timedelta(days=h_days)
            kw = _make_base_issuance_kwargs(
                forecast_id=f"fc_sim_{cyc}_h{h_days}",
                plot_id="p_p101",
                tenant_id="t_p101",
                geometry_hash="g_p101",
                issued_at=iss_dt.isoformat(),
                target_valid_time=target_dt.isoformat(),
                horizon_days=h_days,
            )
            kw["farm_id"] = "f_p101"
            kw["issuance_cycle_id"] = f"sim_cyc_{cyc:02d}"
            kw["crop_posterior"] = {"crop": "citrus", "crop_identity_verified": True}
            kw["predicted_channels"]["ndvi"] = {
                "mean": 0.61 if cyc < 10 else 0.68,
                "raw_mean": 0.60,
                "bma_mean": 0.61,
                "sigma": 0.05,
                "raw_sigma": 0.06,
                "bma_sigma": 0.05,
                "y_pers": 0.50,
                "y_pers_observed_at": (iss_dt - timedelta(days=2)).isoformat(),
                "y_clim": 0.53,
            }
            iss_rec = strict_ledger.record_forecast_issuance(**kw, allow_historical_backtest=True)
            assert iss_rec.issuance_authority_mode == "HISTORICAL_SIMULATION_NON_PROSPECTIVE"
            assert iss_rec.prospective_qualification_eligible is False
            assert iss_rec.server_recorded_at is not None

            ev = _commit_obs_event(
                wl,
                plot_id="p_p101",
                tenant_id="t_p101",
                geometry_hash="g_p101",
                scene_id=f"S2_SIM_{cyc}_{h_days}",
                source="sentinel2",
                acquired_at=target_dt.isoformat(),
                committed_at=(target_dt + timedelta(hours=3)).isoformat(),
                metrics={"ndvi_mean": 0.62},
            )
            pipeline.ingest_and_score_observation(
                plot_id="p_p101",
                tenant_id="t_p101",
                farm_id="f_p101",
                geometry_hash="g_p101",
                observation_event_id=ev["event_id"],
            )

    qual = pipeline.evaluate_continuous_qualification(
        plot_id="p_p101",
        tenant_id="t_p101",
        farm_id="f_p101",
        geometry_hash="g_p101",
        crop_identity_verified=True,
    )
    assert qual["qualification_passed"] is False
    assert qual["live_prospective_score_count"] == 0
    assert qual["excluded_historical_simulation_count"] == 24
    assert any("historical_simulation_issuances_excluded" in r for r in qual["block_reasons"])

    # 3. Live server-clock issuance passes & stamps LIVE_PROSPECTIVE_SERVER_CLOCK
    now_utc = datetime.now(timezone.utc)
    live_kw = _make_base_issuance_kwargs(
        forecast_id="fc_live_clock_ok",
        plot_id="p_p101",
        tenant_id="t_p101",
        geometry_hash="g_p101",
        issued_at=now_utc.isoformat(),
        target_valid_time=(now_utc + timedelta(days=7)).isoformat(),
        horizon_days=7,
    )
    live_kw["farm_id"] = "f_p101"
    live_rec = strict_ledger.record_forecast_issuance(**live_kw)
    assert live_rec.issuance_authority_mode == "LIVE_PROSPECTIVE_SERVER_CLOCK"
    assert live_rec.prospective_qualification_eligible is True


def test_v4_p1_02_on_disk_raster_mutation_after_commit_rejected_before_scoring(tmp_path: Path):
    """P1-02: Mutating or deleting on-disk .npz rasters after worldline commit fails closed during scoring."""
    import numpy as np

    from services.agribrain.geometry_contract import compute_geometry_hash
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer05_asmae.history.prospective_forecast_ledger import (
        compute_scene_raster_content_hash,
    )

    poly = {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[2.655, 36.507], [2.660, 36.507], [2.660, 36.512], [2.655, 36.512], [2.655, 36.507]]],
        },
    }
    gh = compute_geometry_hash(poly)
    plot_id = "p_p102"
    tenant_id = "t_p102"
    farm_id = "f_p102"

    class _LocalStore:
        def __init__(self, base: Path) -> None:
            self.base_dir = str(base)
            base.mkdir(parents=True, exist_ok=True)
            self.raster_store = RasterStore()

    store = _LocalStore(tmp_path / "scenes" / plot_id)
    sdir = Path(store.base_dir) / "S2_MUTATE_01"
    sdir.mkdir(parents=True, exist_ok=True)
    h, w = 16, 16
    dx = (2.660 - 2.655) / w
    dy = (36.512 - 36.507) / h
    b04 = np.full((h, w), 0.08, dtype=np.float32)
    b08_orig = np.full((h, w), 0.34, dtype=np.float32)
    scl = np.full((h, w), 4, dtype=np.int16)
    store.raster_store.save_band(str(sdir / "B04.npz"), b04)
    store.raster_store.save_band(str(sdir / "B08.npz"), b08_orig)
    store.raster_store.save_band(str(sdir / "SCL.npz"), scl)
    (sdir / "metadata.json").write_text(
        json.dumps({
            "scene_id": "S2_MUTATE_01",
            "sensor": "sentinel2",
            "acquisition_datetime": "2026-11-08T10:30:00+00:00",
            "crs": "EPSG:4326",
            "transform": [2.655, dx, 0.0, 36.512, 0.0, -dy],
            "width": w,
            "height": h,
        }),
        encoding="utf-8",
    )

    orig_hash, _ = compute_scene_raster_content_hash(store, plot_id, {"scene_id": "S2_MUTATE_01"}, "sentinel2")
    wl = CanonicalWorldlineService(root=tmp_path / "wl_p102", require_durable_anchor=False)
    _commit_obs_event(
        wl,
        plot_id=plot_id,
        tenant_id=tenant_id,
        geometry_hash=gh,
        scene_id="S2_MUTATE_01",
        source="sentinel2",
        acquired_at="2026-11-08T10:30:00+00:00",
        committed_at="2026-11-08T14:00:00+00:00",
        metrics={"ndvi_mean": 0.62},
        source_content_hash=orig_hash,
    )

    ledger = ProspectiveForecastLedger(tmp_path / "ledger_p102", require_worldline_proof=True)
    kw = _make_base_issuance_kwargs(
        forecast_id="fc_p102_h7",
        plot_id=plot_id,
        tenant_id=tenant_id,
        geometry_hash=gh,
        issued_at="2026-11-01T12:00:00+00:00",
        target_valid_time="2026-11-08T12:00:00+00:00",
        horizon_days=7,
    )
    kw["farm_id"] = farm_id
    ledger.record_forecast_issuance(**kw, server_now_override=datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc))

    # Tamper with on-disk B08.npz AFTER worldline commit
    store.raster_store.save_band(str(sdir / "B08.npz"), np.full((h, w), 0.72, dtype=np.float32))
    rec_tampered = ledger.reconcile_with_worldline(
        plot_id=plot_id,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=gh,
        worldline=wl,
        scene_store=store,
        polygon_geojson=poly,
        as_of_time="2026-11-09T00:00:00+00:00",
    )
    assert rec_tampered["scored_now_count"] == 0
    assert any("raster_content_hash_mismatch_after_commit" in str(r.get("reason")) for r in rec_tampered["rejection_samples"])

    # Delete .npz files on disk -> fails closed with missing_on_disk_raster_for_hash_reverification
    for f_npz in sdir.glob("*.npz"):
        f_npz.unlink()
    rec_deleted = ledger.reconcile_with_worldline(
        plot_id=plot_id,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=gh,
        worldline=wl,
        scene_store=store,
        polygon_geojson=poly,
        as_of_time="2026-11-09T00:00:00+00:00",
    )
    assert rec_deleted["scored_now_count"] == 0
    assert any("missing_on_disk_raster_for_hash_reverification" in str(r.get("reason")) for r in rec_deleted["rejection_samples"])

    # Restore exact committed rasters -> scores cleanly with raster_content_hash_reverified=True
    store.raster_store.save_band(str(sdir / "B04.npz"), b04)
    store.raster_store.save_band(str(sdir / "B08.npz"), b08_orig)
    store.raster_store.save_band(str(sdir / "SCL.npz"), scl)
    rec_ok = ledger.reconcile_with_worldline(
        plot_id=plot_id,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=gh,
        worldline=wl,
        scene_store=store,
        polygon_geojson=poly,
        as_of_time="2026-11-09T00:00:00+00:00",
    )
    assert rec_ok["scored_now_count"] == 1
    assert rec_ok["scored_receipts"][0]["raster_content_hash_reverified"] is True


def test_v4_p1_03_authoritative_metadata_rejects_missing_masks_and_caller_contradictions(tmp_path: Path):
    """P1-03: Never default missing cloud/quality/valid_frac; reject missing optical masks, cloudy SCL, & caller lies."""
    import numpy as np

    from services.agribrain.geometry_contract import compute_geometry_hash
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    poly = {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[2.655, 36.507], [2.660, 36.507], [2.660, 36.512], [2.655, 36.512], [2.655, 36.507]]],
        },
    }
    gh = compute_geometry_hash(poly)
    plot_id, tenant_id, farm_id = "p_p103", "t_p103", "f_p103"

    class _LocalStore:
        def __init__(self, base: Path) -> None:
            self.base_dir = str(base)
            base.mkdir(parents=True, exist_ok=True)
            self.raster_store = RasterStore()

    store = _LocalStore(tmp_path / "scenes" / plot_id)
    wl = CanonicalWorldlineService(root=tmp_path / "wl_p103", require_durable_anchor=False)
    pipeline = ProspectiveObservationScoringPipeline(worldline=wl, scene_store=store)

    h, w = 12, 12
    dx = (2.660 - 2.655) / w
    dy = (36.512 - 36.507) / h

    # 1. Optical S2 scene WITHOUT SCL.npz, CLM.npz, or metadata cloud_score -> MUST NOT default to 0.0!
    sdir_nomask = Path(store.base_dir) / "S2_NO_MASK"
    sdir_nomask.mkdir(parents=True)
    store.raster_store.save_band(str(sdir_nomask / "B04.npz"), np.full((h, w), 0.08, dtype=np.float32))
    store.raster_store.save_band(str(sdir_nomask / "B08.npz"), np.full((h, w), 0.34, dtype=np.float32))
    (sdir_nomask / "metadata.json").write_text(
        json.dumps({
            "scene_id": "S2_NO_MASK",
            "sensor": "sentinel2",
            "acquisition_datetime": "2026-11-08T10:30:00+00:00",
            "crs": "EPSG:4326",
            "transform": [2.655, dx, 0.0, 36.512, 0.0, -dy],
            "width": w,
            "height": h,
        }),
        encoding="utf-8",
    )
    with pytest.raises(ObservationQualificationError, match="missing_mandatory_authoritative_qualification_metadata"):
        pipeline.ingest_and_score_observation(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=gh,
            polygon_geojson=poly,
            qualified_scene={
                "scene_id": "S2_NO_MASK",
                "source": "sentinel2",
                "acquisition_time": "2026-11-08T10:30:00+00:00",
                # Even if caller claims cloud_score=0.0, disk lacks SCL/CLM/metadata cloud_score -> MUST reject!
                "cloud_score": 0.0,
                "quality_score": 1.0,
                "valid_pixel_fraction": 1.0,
            },
        )

    # 2. Cloudy SCL.npz on disk (80% class 9 cloud) while caller claims cloud_score=0.01 -> rejected by disk mask!
    sdir_cloudy = Path(store.base_dir) / "S2_CLOUDY_DISK"
    sdir_cloudy.mkdir(parents=True)
    store.raster_store.save_band(str(sdir_cloudy / "B04.npz"), np.full((h, w), 0.08, dtype=np.float32))
    store.raster_store.save_band(str(sdir_cloudy / "B08.npz"), np.full((h, w), 0.34, dtype=np.float32))
    scl_cloud = np.full((h, w), 9, dtype=np.int16)
    scl_cloud[:2, :] = 4  # only 16.7% clear, 83.3% cloud
    store.raster_store.save_band(str(sdir_cloudy / "SCL.npz"), scl_cloud)
    (sdir_cloudy / "metadata.json").write_text(
        json.dumps({
            "scene_id": "S2_CLOUDY_DISK",
            "sensor": "sentinel2",
            "acquisition_datetime": "2026-11-08T10:30:00+00:00",
            "crs": "EPSG:4326",
            "transform": [2.655, dx, 0.0, 36.512, 0.0, -dy],
            "width": w,
            "height": h,
        }),
        encoding="utf-8",
    )
    with pytest.raises(ObservationQualificationError, match="cloud_score_exceeded"):
        pipeline.ingest_and_score_observation(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=gh,
            polygon_geojson=poly,
            qualified_scene={
                "scene_id": "S2_CLOUDY_DISK",
                "source": "sentinel2",
                "acquisition_time": "2026-11-08T10:30:00+00:00",
                "cloud_score": 0.01,
                "quality_score": 0.99,
                "valid_pixel_fraction": 1.0,
            },
        )

    # 3. Caller contradicts authoritative metadata.json sensor or acquisition_datetime -> rejected!
    sdir_clean = Path(store.base_dir) / "S2_CLEAN_AUTH"
    sdir_clean.mkdir(parents=True)
    store.raster_store.save_band(str(sdir_clean / "B04.npz"), np.full((h, w), 0.08, dtype=np.float32))
    store.raster_store.save_band(str(sdir_clean / "B08.npz"), np.full((h, w), 0.34, dtype=np.float32))
    store.raster_store.save_band(str(sdir_clean / "SCL.npz"), np.full((h, w), 4, dtype=np.int16))
    (sdir_clean / "metadata.json").write_text(
        json.dumps({
            "scene_id": "S2_CLEAN_AUTH",
            "sensor": "sentinel2",
            "acquisition_datetime": "2026-11-08T10:30:00+00:00",
            "crs": "EPSG:4326",
            "transform": [2.655, dx, 0.0, 36.512, 0.0, -dy],
            "width": w,
            "height": h,
        }),
        encoding="utf-8",
    )
    with pytest.raises(ObservationQualificationError, match="caller_metadata_contradicts_authoritative_product_metadata:source"):
        pipeline.ingest_and_score_observation(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=gh,
            polygon_geojson=poly,
            qualified_scene={
                "scene_id": "S2_CLEAN_AUTH",
                "source": "sentinel1",
                "acquisition_time": "2026-11-08T10:30:00+00:00",
            },
        )
    with pytest.raises(ObservationQualificationError, match="caller_metadata_contradicts_authoritative_product_metadata:acquisition_time"):
        pipeline.ingest_and_score_observation(
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=gh,
            polygon_geojson=poly,
            qualified_scene={
                "scene_id": "S2_CLEAN_AUTH",
                "source": "sentinel2",
                "acquisition_time": "2026-11-10T10:30:00+00:00",
            },
        )


def test_v4_p1_04_strict_causal_weather_excludes_missing_available_at():
    """P1-04: Strict causal mode excludes weather records missing available_at and reports provenance accurately."""
    from services.agribrain.layer05_asmae.history.historical_state_reconstructor import (
        build_prospective_weather_series,
        filter_causal_daily_weather_at_cutoff,
        summarize_weather_provenance,
    )

    k_dt = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    wx = {
        "2026-11-15": {"temp_max": 22.0, "temp_min": 11.0, "precipitation": 0.0, "et0": 2.5, "available_at": "2026-11-16T00:00:00+00:00"},
        "2026-11-16": {"temp_max": 23.0, "temp_min": 12.0, "precipitation": 10.0, "et0": 2.6},  # missing available_at!
        "2026-11-17": {"temp_max": 24.0, "temp_min": 13.0, "precipitation": 0.0, "et0": 2.8, "available_at": "2026-11-22T00:00:00+00:00"},
    }

    # Strict default (enforce_publication_lag=True and knowledge_cutoff_dt is not None) excludes missing available_at!
    stats_strict: dict = {}
    out_strict = filter_causal_daily_weather_at_cutoff(
        wx, k_dt, knowledge_cutoff_dt=k_dt, enforce_publication_lag=True, stats_out=stats_strict,
    )
    assert "2026-11-15" in out_strict
    assert "2026-11-16" not in out_strict
    assert "2026-11-17" not in out_strict
    assert stats_strict["excluded_missing_availability_days"] == 1
    assert stats_strict["weather_availability_mode"] == "strict_causal_availability_verified"

    # Explicit degraded retrospective mode keeps missing available_at but marks mode degraded
    stats_deg: dict = {}
    out_deg = filter_causal_daily_weather_at_cutoff(
        wx, k_dt, knowledge_cutoff_dt=k_dt, enforce_publication_lag=True, strict_causal_availability=False, stats_out=stats_deg,
    )
    assert "2026-11-16" in out_deg
    assert stats_deg["missing_availability_days"] == 1
    assert stats_deg["excluded_missing_availability_days"] == 0
    assert stats_deg["weather_availability_mode"] == "degraded_retrospective_missing_availability"

    prov_deg = summarize_weather_provenance(out_deg, knowledge_cutoff_dt=k_dt)
    assert prov_deg["missing_availability_days"] == 1
    assert prov_deg["weather_availability_mode"] == "degraded_retrospective_missing_availability"

    prov_strict = summarize_weather_provenance(
        out_strict, knowledge_cutoff_dt=k_dt, excluded_missing_availability_days=1, strict_causal_availability=True,
    )
    assert prov_strict["missing_availability_days"] == 0
    assert prov_strict["excluded_missing_availability_days"] == 1
    assert prov_strict["weather_availability_mode"] == "strict_causal_availability_verified"

    # build_prospective_weather_series in strict mode also excludes missing available_at from realized series!
    prosp_stats: dict = {}
    prosp_strict = build_prospective_weather_series(
        wx,
        datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc),
        knowledge_cutoff_dt=k_dt,
        enforce_publication_lag=True,
        strict_causal_availability=True,
        stats_out=prosp_stats,
    )
    assert "2026-11-15" in prosp_strict
    assert "2026-11-16" not in prosp_strict
    assert prosp_stats["excluded_missing_availability_days"] == 1


def test_v4_p1_05_bitemporal_qualification_cutoff_excludes_future_scores_and_crop_confirmations(tmp_path: Path):
    """P1-05: Historical as_of_time excludes future scores, future issuances, and post-cutoff crop confirmations."""
    from unittest.mock import patch

    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    wl = CanonicalWorldlineService(root=tmp_path / "wl_p105", require_durable_anchor=False)
    ledger = ProspectiveForecastLedger(tmp_path / "ledger_p105", require_worldline_proof=True)
    pipeline = ProspectiveObservationScoringPipeline(worldline=wl, ledger=ledger)

    pid, tid, fid, geom = "p_p105", "t_p105", "f_p105", "g_p105"
    base_dt = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)
    crop_conf_iso = "2025-08-15T00:00:00+00:00"

    for cyc in range(12):
        iss_dt = base_dt + timedelta(days=cyc * 15)
        for h_days in (7, 14):
            target_dt = iss_dt + timedelta(days=h_days)
            kw = _make_base_issuance_kwargs(
                forecast_id=f"fc_bi_{cyc}_h{h_days}",
                plot_id=pid,
                tenant_id=tid,
                geometry_hash=geom,
                issued_at=iss_dt.isoformat(),
                target_valid_time=target_dt.isoformat(),
                horizon_days=h_days,
            )
            kw["farm_id"] = fid
            kw["issuance_cycle_id"] = f"bi_cyc_{cyc:02d}"
            kw["crop_posterior"] = {
                "crop": "citrus",
                "crop_identity_verified": True,
                "crop_confirmed_at": iss_dt.isoformat(),
                "crop_season_id": "citrus_cycle_2025" if cyc < 6 else "citrus_cycle_2026",
            }
            kw["predicted_channels"]["ndvi"] = {
                "mean": 0.61 if cyc < 10 else 0.68,
                "raw_mean": 0.60,
                "bma_mean": 0.61,
                "sigma": 0.05,
                "raw_sigma": 0.06,
                "bma_sigma": 0.05,
                "y_pers": 0.50,
                "y_pers_observed_at": (iss_dt - timedelta(days=2)).isoformat(),
                "y_clim": 0.54,
            }
            ledger.record_forecast_issuance(**kw, server_now_override=iss_dt)

            ev = _commit_obs_event(
                wl,
                plot_id=pid,
                tenant_id=tid,
                geometry_hash=geom,
                scene_id=f"S2_BI_{cyc}_{h_days}",
                source="sentinel2",
                acquired_at=target_dt.isoformat(),
                committed_at=(target_dt + timedelta(hours=4)).isoformat(),
                metrics={"ndvi_mean": 0.62},
            )
            with patch(
                "services.agribrain.layer05_asmae.history.prospective_scoring_pipeline.datetime"
            ) as mock_dt:
                mock_dt.now.return_value = target_dt + timedelta(hours=5)
                mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
                pipeline.ingest_and_score_observation(
                    plot_id=pid,
                    tenant_id=tid,
                    farm_id=fid,
                    geometry_hash=geom,
                    observation_event_id=ev["event_id"],
                    as_of_time=(target_dt + timedelta(hours=5)).isoformat(),
                )

    # 1. Early cutoff (before any observations arrived) -> 0 visible verified scores!
    q_early = pipeline.evaluate_continuous_qualification(
        plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom,
        as_of_time="2025-01-05T00:00:00+00:00",
        crop_identity_verified=True,
        crop_confirmed_at=crop_conf_iso,
    )
    assert q_early["qualification_scope"] == "historical_as_of_cutoff"
    assert q_early["verified_score_count"] == 0
    assert q_early["live_prospective_score_count"] == 0
    assert q_early["excluded_future_as_of_count"] == 24
    assert q_early["qualification_passed"] is False

    # 2. Cutoff AFTER all 24 scores (last target ~2025-07-01) but BEFORE crop_confirmed_at (2025-08-15)
    q_pre_crop = pipeline.evaluate_continuous_qualification(
        plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom,
        as_of_time="2025-07-15T00:00:00+00:00",
        crop_identity_verified=True,
        crop_confirmed_at=crop_conf_iso,
    )
    assert q_pre_crop["live_prospective_score_count"] == 24
    assert q_pre_crop["crop_identity_verified_as_of"] is False
    assert q_pre_crop["crop_confirmed_after_as_of_cutoff"] is True
    assert q_pre_crop["qualification_passed"] is False
    assert "crop_confirmed_after_as_of_cutoff" in q_pre_crop["block_reasons"]

    # 3. Cutoff AFTER crop_confirmed_at -> all gates pass!
    q_post_crop = pipeline.evaluate_continuous_qualification(
        plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom,
        as_of_time="2025-09-01T00:00:00+00:00",
        crop_identity_verified=True,
        crop_confirmed_at=crop_conf_iso,
    )
    assert q_post_crop["qualification_passed"] is True
    assert q_post_crop["crop_identity_verified_as_of"] is True
    assert q_post_crop["crop_confirmed_after_as_of_cutoff"] is False


def test_v4_p1_06_independent_observations_unpooled_channels_and_multi_season_gate(tmp_path: Path):
    """P1-06: Reject overlapping forecasts on 1 pass, failing secondary channel, and single-season cohorts."""
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    # Case A: 12 overlapping forecasts (12 different cycles!) scored against 1 single satellite observation event
    wl_a = CanonicalWorldlineService(root=tmp_path / "wl_a", require_durable_anchor=False)
    ledger_a = ProspectiveForecastLedger(tmp_path / "ledger_a", require_worldline_proof=True)
    pipe_a = ProspectiveObservationScoringPipeline(worldline=wl_a, ledger=ledger_a)
    obs_dt = datetime(2025, 5, 20, 10, 30, tzinfo=timezone.utc)
    ev_single = _commit_obs_event(
        wl_a, plot_id="p_overlap", tenant_id="t_o", geometry_hash="g_o",
        scene_id="S2_SINGLE_PASS", source="sentinel2",
        acquired_at=obs_dt.isoformat(), committed_at=(obs_dt + timedelta(hours=3)).isoformat(),
        metrics={"ndvi_mean": 0.65},
    )
    for idx in range(12):
        h_d = 7 if idx < 6 else 14
        iss_dt = obs_dt - timedelta(days=h_d) + timedelta(hours=idx - 6)
        target_dt = iss_dt + timedelta(days=h_d)
        kw = _make_base_issuance_kwargs(
            forecast_id=f"fc_overlap_{idx}",
            plot_id="p_overlap", tenant_id="t_o", geometry_hash="g_o",
            issued_at=iss_dt.isoformat(), target_valid_time=target_dt.isoformat(), horizon_days=h_d,
        )
        kw["farm_id"] = "f_o"
        kw["issuance_cycle_id"] = f"overlap_cyc_{idx:02d}"
        kw["crop_posterior"] = {"crop": "citrus", "crop_identity_verified": True}
        kw["predicted_channels"]["ndvi"] = {
            "mean": 0.64, "raw_mean": 0.64, "bma_mean": 0.64,
            "sigma": 0.05, "raw_sigma": 0.05, "bma_sigma": 0.05,
            "y_pers": 0.50, "y_pers_observed_at": (iss_dt - timedelta(days=1)).isoformat(),
        }
        ledger_a.record_forecast_issuance(**kw, server_now_override=iss_dt)

    pipe_a.ingest_and_score_observation(
        plot_id="p_overlap", tenant_id="t_o", farm_id="f_o", geometry_hash="g_o",
        observation_event_id=ev_single["event_id"],
    )
    q_overlap = pipe_a.evaluate_continuous_qualification(
        plot_id="p_overlap", tenant_id="t_o", farm_id="f_o", geometry_hash="g_o",
        crop_identity_verified=True,
    )
    assert q_overlap["effective_independent_cycle_count"] == 12
    assert q_overlap["unique_observation_event_count"] == 1
    assert q_overlap["effective_independent_observation_count"] == 1
    assert q_overlap["qualification_passed"] is False
    assert any("insufficient_independent_observations:1<12" in r for r in q_overlap["block_reasons"])

    # Case B: Per-channel unpooled skill -> NDVI beats persistence (+), SAR VV loses to persistence (-) -> MUST fail!
    wl_b = CanonicalWorldlineService(root=tmp_path / "wl_b", require_durable_anchor=False)
    ledger_b = ProspectiveForecastLedger(tmp_path / "ledger_b", require_worldline_proof=True)
    pipe_b = ProspectiveObservationScoringPipeline(worldline=wl_b, ledger=ledger_b)
    base_b = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)
    for cyc in range(12):
        iss_dt = base_b + timedelta(days=cyc * 15)
        for h_d in (7, 14):
            t_dt = iss_dt + timedelta(days=h_d)
            kw = _make_base_issuance_kwargs(
                forecast_id=f"fc_ch_{cyc}_h{h_d}",
                plot_id="p_ch", tenant_id="t_ch", geometry_hash="g_ch",
                issued_at=iss_dt.isoformat(), target_valid_time=t_dt.isoformat(), horizon_days=h_d,
            )
            kw["farm_id"] = "f_ch"
            kw["issuance_cycle_id"] = f"ch_cyc_{cyc:02d}"
            kw["crop_posterior"] = {"crop": "citrus", "crop_identity_verified": True}
            kw["predicted_channels"] = {
                "ndvi": {
                    "mean": 0.61 if cyc < 9 else 0.67, "raw_mean": 0.61, "bma_mean": 0.61,
                    "sigma": 0.05, "raw_sigma": 0.05, "bma_sigma": 0.05,
                    "y_pers": 0.40, "y_pers_observed_at": (iss_dt - timedelta(days=1)).isoformat(),
                },
                "sar_vv": {
                    # Deliberately worse than frozen persistence y_pers=0.50 when y_obs~0.50!
                    "mean": 0.72, "raw_mean": 0.72, "bma_mean": 0.72,
                    "sigma": 0.25, "raw_sigma": 0.25, "bma_sigma": 0.25,
                    "y_pers": 0.50, "y_pers_observed_at": (iss_dt - timedelta(days=1)).isoformat(),
                },
            }
            ledger_b.record_forecast_issuance(**kw, server_now_override=iss_dt)
            ev_s2 = _commit_obs_event(
                wl_b, plot_id="p_ch", tenant_id="t_ch", geometry_hash="g_ch",
                scene_id=f"S2_CH_{cyc}_{h_d}", source="sentinel2",
                acquired_at=t_dt.isoformat(), committed_at=(t_dt + timedelta(hours=3)).isoformat(),
                metrics={"ndvi_mean": 0.62},
            )
            ev_s1 = _commit_obs_event(
                wl_b, plot_id="p_ch", tenant_id="t_ch", geometry_hash="g_ch",
                scene_id=f"S1_CH_{cyc}_{h_d}", source="sentinel1",
                acquired_at=(t_dt + timedelta(hours=2)).isoformat(), committed_at=(t_dt + timedelta(hours=5)).isoformat(),
                metrics={"vv_mean_db": -12.0},
            )
            pipe_b.ingest_and_score_observation(
                plot_id="p_ch", tenant_id="t_ch", farm_id="f_ch", geometry_hash="g_ch",
                observation_event_id=ev_s2["event_id"],
            )
            pipe_b.ingest_and_score_observation(
                plot_id="p_ch", tenant_id="t_ch", farm_id="f_ch", geometry_hash="g_ch",
                observation_event_id=ev_s1["event_id"],
            )

    q_ch = pipe_b.evaluate_continuous_qualification(
        plot_id="p_ch", tenant_id="t_ch", farm_id="f_ch", geometry_hash="g_ch",
        crop_identity_verified=True,
    )
    assert q_ch["by_channel"]["ndvi"]["mse_skill_vs_frozen_persistence"] > 0.5
    assert q_ch["by_channel"]["sar_vv"]["mse_skill_vs_frozen_persistence"] < 0.0
    assert q_ch["qualification_passed"] is False
    assert any("per_channel_skill_below_frozen_persistence" in r for r in q_ch["block_reasons"])

    # Case C: 12 temporally separated observations all inside a SINGLE season (2025-Q1) -> fails seasonal diversity gate!
    wl_c = CanonicalWorldlineService(root=tmp_path / "wl_c", require_durable_anchor=False)
    ledger_c = ProspectiveForecastLedger(tmp_path / "ledger_c", require_worldline_proof=True)
    pipe_c = ProspectiveObservationScoringPipeline(worldline=wl_c, ledger=ledger_c)
    # 12 observations spaced 6 days apart inside Q1: Jan 15 .. Mar 22 (66 days total, all in 2025-Q1!)
    for idx in range(12):
        t_dt = datetime(2025, 1, 15, 10, 0, tzinfo=timezone.utc) + timedelta(days=idx * 6)
        h_d = 7 if idx % 2 == 0 else 14
        iss_dt = t_dt - timedelta(days=h_d)
        kw = _make_base_issuance_kwargs(
            forecast_id=f"fc_q1_{idx}",
            plot_id="p_q1", tenant_id="t_q1", geometry_hash="g_q1",
            issued_at=iss_dt.isoformat(), target_valid_time=t_dt.isoformat(), horizon_days=h_d,
        )
        kw["farm_id"] = "f_q1"
        kw["issuance_cycle_id"] = f"q1_cyc_{idx:02d}"
        kw["crop_posterior"] = {
            "crop": "citrus",
            "crop_identity_verified": True,
            "crop_confirmed_at": iss_dt.isoformat(),
            "crop_season_id": "citrus_cycle_2025",
        }
        kw["predicted_channels"]["ndvi"] = {
            "mean": 0.61 if idx < 10 else 0.68, "raw_mean": 0.61, "bma_mean": 0.61,
            "sigma": 0.05, "raw_sigma": 0.05, "bma_sigma": 0.05,
            "y_pers": 0.50, "y_pers_observed_at": (iss_dt - timedelta(days=1)).isoformat(),
        }
        ledger_c.record_forecast_issuance(**kw, server_now_override=iss_dt)
        ev_q1 = _commit_obs_event(
            wl_c, plot_id="p_q1", tenant_id="t_q1", geometry_hash="g_q1",
            scene_id=f"S2_Q1_{idx}", source="sentinel2",
            acquired_at=t_dt.isoformat(), committed_at=(t_dt + timedelta(hours=3)).isoformat(),
            metrics={"ndvi_mean": 0.62},
        )
        pipe_c.ingest_and_score_observation(
            plot_id="p_q1", tenant_id="t_q1", farm_id="f_q1", geometry_hash="g_q1",
            observation_event_id=ev_q1["event_id"],
        )

    q_season = pipe_c.evaluate_continuous_qualification(
        plot_id="p_q1", tenant_id="t_q1", farm_id="f_q1", geometry_hash="g_q1",
        crop_identity_verified=True,
    )
    assert q_season["effective_independent_observation_count"] == 12
    assert q_season["distinct_seasons_evaluated"] == 1
    assert q_season["distinct_verified_crop_seasons_evaluated"] == 1
    assert q_season["seasonal_qualification_basis"] == "verified_crop_cycles_only"
    assert q_season["qualification_passed"] is False
    assert q_season["qualification_status"] == "HOLD_INSUFFICIENT_SEASONAL_DIVERSITY"
    assert any("insufficient_verified_crop_seasons:1<2_verified_crop_cycles" in r for r in q_season["block_reasons"])


def test_v4_p2_01_geographical_grid_identity_withholds_crs_transform_extent_and_geom_mismatches():
    """P2-01 / V4-D: Spatial verification withholds CRS, affine transform, extent, and geometry mismatches despite identical shape."""
    from services.agribrain.layer05_asmae.history.world_model_contracts import (
        build_geographical_grid_identity,
        verify_geographical_grid_alignment,
    )

    tf_base = [2.655, 0.0002, 0.0, 36.512, 0.0, -0.0002]
    pred_id = build_geographical_grid_identity(
        crs="EPSG:4326",
        transform=tf_base,
        width=2,
        height=2,
        resolution_m=10.0,
        geometry_hash="sha256:" + "a" * 64,
        valid_mask=[[True, True], [True, False]],
    )
    assert len(pred_id["grid_identity_hash"]) == 64
    assert len(pred_id["valid_mask_sha256"]) == 64
    assert pred_id["cell_footprint_area_m2"] == pytest.approx(100.0)

    iss = {
        "predicted_channels": {
            "ndvi": {
                "effective_resolution_m": 10.0,
                "spatial_grid": [[0.50, 0.60], [0.70, float("nan")]],
                "grid_identity": pred_id,
            }
        }
    }
    obs_arr = [[0.51, 0.59], [0.69, 0.45]]

    # 1. CRS mismatch (identical 2x2 array shape!) -> withheld_crs_mismatch
    obs_crs_bad = build_geographical_grid_identity(
        crs="EPSG:32631", transform=tf_base, width=2, height=2, resolution_m=10.0, geometry_hash="sha256:" + "a" * 64,
    )
    r_crs = ProspectiveForecastLedger._compute_aligned_spatial_verification(
        iss, {"observation_resolution_m": 10.0, "obs_grid": obs_arr, "grid_identity": obs_crs_bad}, "ndvi",
    )
    assert r_crs["evaluated"] is False
    assert r_crs["status"] == "withheld_crs_mismatch"

    # 2. Shifted affine transform (identical 2x2 shape & CRS!) -> withheld_affine_transform_mismatch
    obs_tf_bad = build_geographical_grid_identity(
        crs="EPSG:4326",
        transform=[2.656, 0.0002, 0.0, 36.512, 0.0, -0.0002],
        width=2, height=2, resolution_m=10.0, geometry_hash="sha256:" + "a" * 64,
    )
    r_tf = ProspectiveForecastLedger._compute_aligned_spatial_verification(
        iss, {"observation_resolution_m": 10.0, "obs_grid": obs_arr, "grid_identity": obs_tf_bad}, "ndvi",
    )
    assert r_tf["evaluated"] is False
    assert r_tf["status"] == "withheld_affine_transform_mismatch"

    # 3. Geometry hash mismatch -> withheld_geometry_hash_mismatch
    obs_geom_bad = build_geographical_grid_identity(
        crs="EPSG:4326", transform=tf_base, width=2, height=2, resolution_m=10.0, geometry_hash="sha256:" + "b" * 64,
    )
    r_geom = ProspectiveForecastLedger._compute_aligned_spatial_verification(
        iss, {"observation_resolution_m": 10.0, "obs_grid": obs_arr, "grid_identity": obs_geom_bad}, "ndvi",
    )
    assert r_geom["evaluated"] is False
    assert r_geom["status"] == "withheld_geometry_hash_mismatch"

    # 4. Extent mismatch -> withheld_extent_mismatch
    obs_ext_bad = dict(pred_id)
    obs_ext_bad["extent"] = [2.655, 36.500, 2.656, 36.512]
    ok_ext, reason_ext = verify_geographical_grid_alignment(pred_id, obs_ext_bad)
    assert ok_ext is False and reason_ext == "withheld_extent_mismatch"

    # 5. Missing obs grid_identity when pred has grid_identity -> withheld_grid_identity_missing
    r_miss = ProspectiveForecastLedger._compute_aligned_spatial_verification(
        iss, {"observation_resolution_m": 10.0, "obs_grid": obs_arr}, "ndvi",
    )
    assert r_miss["evaluated"] is False
    assert r_miss["status"] == "withheld_grid_identity_missing"

    # 6. Exact aligned grid identity -> evaluated with grid_identity_verified=True & grid_identity_hash!
    r_ok = ProspectiveForecastLedger._compute_aligned_spatial_verification(
        iss, {"observation_resolution_m": 10.0, "obs_grid": obs_arr, "grid_identity": pred_id}, "ndvi",
    )
    assert r_ok["evaluated"] is True
    assert r_ok["grid_identity_verified"] is True
    assert r_ok["grid_identity_hash"] == pred_id["grid_identity_hash"]


def test_v4_p2_02_canonical_issuance_service_loads_scoped_context_and_issues_v4_forecasts(tmp_path: Path):
    """P2-02: Single CanonicalForecastIssuanceService loads scoped weather/domain/crop/soil/mgmt & issues V4 forecasts."""
    import numpy as np

    from services.agribrain.geometry_contract import compute_geometry_hash
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        CanonicalForecastIssuanceService,
        load_canonical_plot_domain_context,
    )
    from services.agribrain.layer05_asmae.history.world_model_contracts import canonical_domain_cache_path

    artifacts_dir = tmp_path / "artifacts_p202"
    tenant_id, farm_id, plot_id = "t_p202", "f_p202", "p_p202"
    poly = {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[2.655, 36.507], [2.660, 36.507], [2.660, 36.512], [2.655, 36.512], [2.655, 36.507]]],
        },
    }
    gh = compute_geometry_hash(poly)

    # Seed scoped report + weather cache (with available_at + one day missing available_at to verify P1-04 exclusion!)
    scoped_rpt_dir = artifacts_dir / "archive_pilot_reports" / tenant_id / farm_id / plot_id
    scoped_rpt_dir.mkdir(parents=True, exist_ok=True)
    (scoped_rpt_dir / "historical_state_intelligence_summary.json").write_text(
        json.dumps({
            "tenant_id": tenant_id,
            "farm_id": farm_id,
            "plot_id": plot_id,
            "geometry_hash": gh,
            "polygon_geojson": poly,
        }),
        encoding="utf-8",
    )
    now_dt = datetime.now(timezone.utc)
    wx_days = {}
    for off in range(-25, 0):
        d = (now_dt + timedelta(days=off)).date()
        wx_days[d.isoformat()] = {
            "temp_max": 23.0,
            "temp_min": 12.0,
            "precipitation": 1.0 if off % 5 == 0 else 0.0,
            "et0": 2.9,
            "available_at": (d + timedelta(days=1)).isoformat() + "T00:00:00+00:00",
        }
    # Inject 1 weather day WITHOUT available_at -> MUST be excluded under P1-04 strict mode!
    missing_avail_day = (now_dt - timedelta(days=26)).date().isoformat()
    wx_days[missing_avail_day] = {"temp_max": 45.0, "temp_min": 30.0, "precipitation": 99.0, "et0": 9.0}
    (scoped_rpt_dir / "historical_weather_cache.json").write_text(
        json.dumps({
            "tenant_id": tenant_id,
            "farm_id": farm_id,
            "plot_id": plot_id,
            "geometry_hash": gh,
            "daily_weather": wx_days,
        }),
        encoding="utf-8",
    )

    # Seed canonical 4-part scoped domain cache
    dom_path = canonical_domain_cache_path(
        artifacts_dir, tenant_id=tenant_id, farm_id=farm_id, plot_id=plot_id, geometry_hash=gh,
    )
    dom_path.parent.mkdir(parents=True, exist_ok=True)
    (dom_path).write_text(
        json.dumps({
            "scope_binding": {"tenant_id": tenant_id, "farm_id": farm_id, "plot_id": plot_id, "geometry_hash": gh},
            "plot_doc": {"_id": plot_id, "farmId": farm_id, "soilType": "LOAM", "geoJson": poly},
            "farm_doc": {"_id": farm_id, "userId": tenant_id},
            "soil_analyses": [
                {"_id": "sa_1", "texture": "CLAY_LOAM", "ph": 7.1, "date": "2026-01-10T00:00:00+00:00", "createdAt": "2026-01-11T00:00:00+00:00"}
            ],
            "confirmed_crop_labels": [
                {
                    "_id": "ccl_1",
                    "cropCode": "citrus",
                    "authority": "FARMER_CONFIRMED",
                    "plantingDate": "2025-01-01T00:00:00+00:00",
                    "confirmedAt": "2026-02-01T00:00:00+00:00",
                    "createdAt": "2026-02-01T00:00:00+00:00",
                    "synthetic": False,
                    "labelSource": "farmer_confirmed",
                }
            ],
            "crop_tasks": [
                {
                    "_id": "tk_1",
                    "type": "IRRIGATION",
                    "title": "Drip cycle",
                    "completed": True,
                    "completedAt": (now_dt - timedelta(days=10)).isoformat(),
                    "createdAt": (now_dt - timedelta(days=10)).isoformat(),
                }
            ],
            "crop_observations": [],
        }),
        encoding="utf-8",
    )

    ctx = load_canonical_plot_domain_context(
        artifacts_dir, tenant_id=tenant_id, farm_id=farm_id, plot_id=plot_id, geometry_hash=gh,
    )
    assert ctx["domain_cache_scope_verified"] is True
    assert ctx["crop_identity_verified"] is True
    assert ctx["crop_context"]["crop"] == "citrus"
    assert len(ctx["daily_weather"]) == len(wx_days)
    assert len(ctx["confirmed_management"]) == 1
    assert ctx["polygon_geojson"] is not None

    # Seed worldline + real scene raster so spatial grids + grid_identity are produced
    class _LocalStore:
        def __init__(self, base: Path) -> None:
            self.base_dir = str(base)
            base.mkdir(parents=True, exist_ok=True)
            self.raster_store = RasterStore()

    store = _LocalStore(artifacts_dir / "real_scenes" / plot_id)
    h, w = 16, 16
    dx = (2.660 - 2.655) / w
    dy = (36.512 - 36.507) / h
    wl = CanonicalWorldlineService(root=artifacts_dir / "historical_intelligence_worldlines", require_durable_anchor=False)
    for d_back, ndvi_v in [(12, 0.56), (4, 0.60)]:
        sid = f"S2_P202_{d_back}"
        acq = (now_dt - timedelta(days=d_back)).isoformat()
        sdir = Path(store.base_dir) / sid
        sdir.mkdir(parents=True, exist_ok=True)
        b04 = np.full((h, w), 0.08, dtype=np.float32)
        b08 = (b04 * (1.0 + ndvi_v) / (1.0 - ndvi_v)).astype(np.float32)
        store.raster_store.save_band(str(sdir / "B04.npz"), b04)
        store.raster_store.save_band(str(sdir / "B08.npz"), b08)
        store.raster_store.save_band(str(sdir / "SCL.npz"), np.full((h, w), 4, dtype=np.int16))
        (sdir / "metadata.json").write_text(
            json.dumps({
                "scene_id": sid,
                "sensor": "sentinel2",
                "acquisition_datetime": acq,
                "crs": "EPSG:4326",
                "transform": [2.655, dx, 0.0, 36.512, 0.0, -dy],
                "width": w,
                "height": h,
            }),
            encoding="utf-8",
        )
        _commit_obs_event(
            wl, plot_id=plot_id, tenant_id=tenant_id, geometry_hash=gh,
            scene_id=sid, source="sentinel2",
            acquired_at=acq, committed_at=(now_dt - timedelta(days=d_back) + timedelta(hours=2)).isoformat(),
            metrics={"ndvi_mean": ndvi_v},
        )

    svc = CanonicalForecastIssuanceService(
        artifacts_dir=artifacts_dir,
        worldline=wl,
        scene_store=store,
    )
    out = svc.issue_canonical_prospective_forecasts(
        tenant_id=tenant_id,
        farm_id=farm_id,
        plot_id=plot_id,
        geometry_hash=gh,
        forecast_horizons_days=(7, 14, 30),
    )
    assert len(out["issued_forecast_ids"]) == 3
    assert out["weather_provenance_summary"]["excluded_missing_availability_days"] >= 1
    assert out["weather_provenance_summary"]["weather_availability_mode"] == "strict_causal_availability_verified"
    assert out["domain_context_summary"]["crop_identity_verified"] is True

    # Verify stored V4 issuance carries server clock authority, grid_identity, spatial surfaces, and frozen y_pers
    scope = svc.ledger._resolve_scope(plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=gh)
    chain = svc.ledger._verify_chain_unlocked(scope)
    assert chain["chain_valid"] is True
    assert chain["issuance_count"] == 3
    first_iss = chain["issuances"][0]
    assert first_iss["ledger_schema_version"] == "asmae_prospective_issuance_v4"
    assert first_iss["issuance_authority_mode"] == "LIVE_PROSPECTIVE_SERVER_CLOCK"
    assert first_iss["prospective_qualification_eligible"] is True
    assert first_iss["predicted_channels"]["ndvi"]["y_pers"] is not None
    assert first_iss["predicted_channels"]["ndvi"]["y_pers_observed_at"] is not None
    assert first_iss["predicted_channels"]["ndvi"]["grid_identity"]["geometry_hash"] == gh
    assert len(first_iss["complete_model_state"]["spatial_forecast_surfaces"]) >= 1
    assert first_iss["complete_model_state"]["spatial_forecast_surfaces"][0]["grid_identity"]["geometry_hash"] == gh


def test_v41_atomic_raster_content_binding_eliminates_toctou_and_rejects_conflicts(tmp_path: Path):
    """V4.1 Lane A: Atomic single-read load+hash+extract prevents TOCTOU, rejects Inf/conflict/missing-mask."""
    import numpy as np

    from services.agribrain.geometry_contract import compute_geometry_hash
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer05_asmae.history.autonomous_lifecycle import (
        AutonomousWorldModelLifecycle,
    )
    from services.agribrain.layer05_asmae.history.prospective_forecast_ledger import (
        load_and_hash_scene_rasters_atomic,
    )
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    poly = {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[2.655, 36.507], [2.660, 36.507], [2.660, 36.512], [2.655, 36.512], [2.655, 36.507]]],
        },
    }
    gh = compute_geometry_hash(poly)
    plot_id, tenant_id, farm_id = "p_v41_toctou", "t_v41", "f_v41"

    class _CountingToctouRasterStore(RasterStore):
        def __init__(self, mutate_after_first_b08: bool = False) -> None:
            super().__init__()
            self.load_counts: dict[str, int] = {}
            self.mutate_after_first_b08 = mutate_after_first_b08

        def load_band(self, path_str: str):
            name = Path(path_str).name
            self.load_counts[name] = self.load_counts.get(name, 0) + 1
            arr = super().load_band(path_str)
            # Simulate hostile concurrent disk tampering immediately after first read of B08.npz!
            if self.mutate_after_first_b08 and name == "B08.npz" and self.load_counts[name] == 1:
                super().save_band(path_str, np.full_like(arr, 0.99))
            return arr

    class _LocalStore:
        def __init__(self, base: Path, mutate_after_first_b08: bool = False) -> None:
            self.base_dir = str(base)
            base.mkdir(parents=True, exist_ok=True)
            self.raster_store = _CountingToctouRasterStore(mutate_after_first_b08=mutate_after_first_b08)

    h, w = 16, 16
    dx = (2.660 - 2.655) / w
    dy = (36.512 - 36.507) / h

    def _seed_scene(store: _LocalStore, sid: str, b08_val: float, *, include_scl: bool = True, inject_inf: bool = False) -> Path:
        sdir = Path(store.base_dir) / sid
        sdir.mkdir(parents=True, exist_ok=True)
        b04 = np.full((h, w), 0.10, dtype=np.float32)
        b08 = np.full((h, w), b08_val, dtype=np.float32)
        if inject_inf:
            b08[0, 0] = np.inf
        RasterStore().save_band(str(sdir / "B04.npz"), b04)
        RasterStore().save_band(str(sdir / "B08.npz"), b08)
        if include_scl:
            RasterStore().save_band(str(sdir / "SCL.npz"), np.full((h, w), 4, dtype=np.int16))
        (sdir / "metadata.json").write_text(
            json.dumps({
                "scene_id": sid,
                "sensor": "sentinel2",
                "acquisition_datetime": "2026-11-08T10:30:00+00:00",
                "crs": "EPSG:4326",
                "transform": [2.655, dx, 0.0, 36.512, 0.0, -dy],
                "width": w,
                "height": h,
            }),
            encoding="utf-8",
        )
        return sdir

    # 1. TOCTOU test: mutate B08.npz on disk right after first read; admission must read ONCE & extract ORIGINAL NDVI!
    store = _LocalStore(tmp_path / "scenes" / plot_id, mutate_after_first_b08=True)
    # b04=0.10, b08=0.30 -> NDVI = (0.30 - 0.10) / (0.30 + 0.10) = 0.50 (tampered 0.99 would give 0.816!)
    _seed_scene(store, "S2_TOCTOU_01", 0.30)
    wl = CanonicalWorldlineService(root=tmp_path / "wl_toctou", require_durable_anchor=False)
    ledger = ProspectiveForecastLedger(tmp_path / "ledger_toctou", require_worldline_proof=True)
    pipeline = ProspectiveObservationScoringPipeline(worldline=wl, ledger=ledger, scene_store=store)

    admitted = pipeline.admit_verified_scene_to_worldline(
        plot_id=plot_id,
        tenant_id=tenant_id,
        geometry_hash=gh,
        qualified_scene={"scene_id": "S2_TOCTOU_01", "source": "sentinel2"},
        polygon_geojson=poly,
    )
    assert admitted["already_committed"] is False
    assert admitted["extracted_channels"]["ndvi"] == pytest.approx(0.50, abs=1e-3)
    # Every .npz file in safe_dir was read from disk EXACTLY ONCE across hash + mask + extraction!
    assert store.raster_store.load_counts == {"B04.npz": 1, "B08.npz": 1, "SCL.npz": 1}

    # 2. Re-admitting the SAME (scene_id, geometry_hash) now that disk B08.npz was tampered -> MUST raise conflict!
    store.raster_store.mutate_after_first_b08 = False
    with pytest.raises(ObservationQualificationError, match="conflicting_source_content_hash_for_committed_scene"):
        pipeline.admit_verified_scene_to_worldline(
            plot_id=plot_id,
            tenant_id=tenant_id,
            geometry_hash=gh,
            qualified_scene={"scene_id": "S2_TOCTOU_01", "source": "sentinel2"},
            polygon_geojson=poly,
        )

    # 3. Inf values in .npz band rejected by load_and_hash_scene_rasters_atomic
    _seed_scene(store, "S2_INF_01", 0.30, inject_inf=True)
    with pytest.raises(ObservationQualificationError, match="infinite_values_in_npz_band"):
        load_and_hash_scene_rasters_atomic(store, plot_id, {"scene_id": "S2_INF_01"})

    # 4. AutonomousWorldModelLifecycle.admit_discovered_scenes delegates to canonical admission (NO favorable defaults!)
    sdir_nomask = _seed_scene(store, "S2_NO_MASK_AUTO", 0.30, include_scl=False)
    recon = HistoricalStateReconstructor(worldline=wl, checkpoint_root=tmp_path / "cp_toctou", scene_store=store, n_ensemble=6)
    lifecycle = AutonomousWorldModelLifecycle(
        worldline=wl, reconstructor=recon, ledger=ledger, scoring_pipeline=pipeline, scene_store=store,
    )
    admit_out = lifecycle.admit_discovered_scenes(
        plot_id=plot_id,
        tenant_id=tenant_id,
        geometry_hash=gh,
        discovered_scenes=[{"scene_id": "S2_NO_MASK_AUTO", "scene_dir": str(sdir_nomask), "source": "sentinel2"}],
        polygon_geojson=poly,
    )
    assert admit_out["admitted_count"] == 0
    assert admit_out["rejected_count"] == 1
    assert "missing_mandatory_authoritative_qualification_metadata" in admit_out["rejected_scenes"][0]["reason"]


def test_v41_bitemporal_qualification_and_ledger_summarize_separates_T_and_K(tmp_path: Path):
    """V4.1 Lane A: Explicit (valid_time_T=2026-09-01, knowledge_cutoff_K=2026-08-15) separates physical T and knowledge K."""
    from unittest.mock import patch

    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    wl = CanonicalWorldlineService(root=tmp_path / "wl_bi41", require_durable_anchor=False)
    ledger = ProspectiveForecastLedger(tmp_path / "ledger_bi41", require_worldline_proof=True)
    pipeline = ProspectiveObservationScoringPipeline(worldline=wl, ledger=ledger)

    pid, tid, fid, geom = "p_bi41", "t_bi41", "f_bi41", "g_bi41"
    crop_conf_iso = "2026-08-22T00:00:00+00:00"  # Strictly between K=Aug 15 and T=Sep 1!

    # Seed 12 early independent cycles (Jan..Jul 2026) visible as of K=2026-08-15
    base_dt = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)
    for cyc in range(12):
        iss_dt = base_dt + timedelta(days=cyc * 14)
        for h_days in (7, 14):
            target_dt = iss_dt + timedelta(days=h_days)
            kw = _make_base_issuance_kwargs(
                forecast_id=f"fc_early_{cyc}_h{h_days}",
                plot_id=pid, tenant_id=tid, geometry_hash=geom,
                issued_at=iss_dt.isoformat(), target_valid_time=target_dt.isoformat(), horizon_days=h_days,
            )
            kw["farm_id"] = fid
            kw["issuance_cycle_id"] = f"early_cyc_{cyc:02d}"
            kw["crop_posterior"] = {
                "crop": "citrus",
                "crop_identity_verified": True,
                "crop_confirmed_at": iss_dt.isoformat(),
                "crop_season_id": "citrus_cycle_2025" if cyc < 6 else "citrus_cycle_2026",
            }
            kw["predicted_channels"]["ndvi"] = {
                "mean": 0.61 if cyc < 10 else 0.68, "raw_mean": 0.60, "bma_mean": 0.61,
                "sigma": 0.05, "raw_sigma": 0.06, "bma_sigma": 0.05,
                "y_pers": 0.50, "y_pers_observed_at": (iss_dt - timedelta(days=2)).isoformat(),
            }
            ledger.record_forecast_issuance(**kw, server_now_override=iss_dt)
            ev = _commit_obs_event(
                wl, plot_id=pid, tenant_id=tid, geometry_hash=geom,
                scene_id=f"S2_EARLY_{cyc}_{h_days}", source="sentinel2",
                acquired_at=target_dt.isoformat(), committed_at=(target_dt + timedelta(hours=3)).isoformat(),
                metrics={"ndvi_mean": 0.62},
            )
            with patch("services.agribrain.layer05_asmae.history.prospective_scoring_pipeline.datetime") as mdt:
                mdt.now.return_value = target_dt + timedelta(hours=4)
                mdt.side_effect = lambda *a, **k: datetime(*a, **k)
                pipeline.ingest_and_score_observation(
                    plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom,
                    observation_event_id=ev["event_id"], as_of_time=(target_dt + timedelta(hours=4)).isoformat(),
                )

    # Seed 1 LATE-COMMITTED observation: observed 2026-08-12 (<= Aug 15) BUT committed & scored on 2026-08-20 (> K=Aug 15)!
    late_iss_dt = datetime(2026, 8, 5, 12, 0, tzinfo=timezone.utc)
    late_tgt_dt = datetime(2026, 8, 12, 12, 0, tzinfo=timezone.utc)
    kw_late = _make_base_issuance_kwargs(
        forecast_id="fc_late_commit_h7",
        plot_id=pid, tenant_id=tid, geometry_hash=geom,
        issued_at=late_iss_dt.isoformat(), target_valid_time=late_tgt_dt.isoformat(), horizon_days=7,
    )
    kw_late["farm_id"] = fid
    kw_late["issuance_cycle_id"] = "late_commit_cyc"
    kw_late["crop_posterior"] = {
        "crop": "citrus",
        "crop_identity_verified": True,
        "crop_confirmed_at": late_iss_dt.isoformat(),
        "crop_season_id": "citrus_cycle_2026",
    }
    kw_late["predicted_channels"]["ndvi"] = {
        "mean": 0.61, "raw_mean": 0.60, "bma_mean": 0.61,
        "sigma": 0.05, "raw_sigma": 0.06, "bma_sigma": 0.05,
        "y_pers": 0.50, "y_pers_observed_at": (late_iss_dt - timedelta(days=2)).isoformat(),
    }
    ledger.record_forecast_issuance(**kw_late, server_now_override=late_iss_dt)
    ev_late = _commit_obs_event(
        wl, plot_id=pid, tenant_id=tid, geometry_hash=geom,
        scene_id="S2_LATE_COMMIT_AUG20", source="sentinel2",
        acquired_at=late_tgt_dt.isoformat(),
        committed_at="2026-08-20T12:00:00+00:00",  # Committed AFTER K=Aug 15!
        metrics={"ndvi_mean": 0.62},
    )
    with patch("services.agribrain.layer05_asmae.history.prospective_scoring_pipeline.datetime") as mdt:
        mdt.now.return_value = datetime(2026, 8, 20, 14, 0, tzinfo=timezone.utc)
        mdt.side_effect = lambda *a, **k: datetime(*a, **k)
        pipeline.ingest_and_score_observation(
            plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom,
            observation_event_id=ev_late["event_id"], as_of_time="2026-08-20T14:00:00+00:00",
        )

    # Seed 1 POST-K issuance & observation on 2026-08-25 (both valid and knowledge > Aug 15, <= Sep 1)
    post_iss_dt = datetime(2026, 8, 18, 12, 0, tzinfo=timezone.utc)
    post_tgt_dt = datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc)
    kw_post = _make_base_issuance_kwargs(
        forecast_id="fc_post_k_h7",
        plot_id=pid, tenant_id=tid, geometry_hash=geom,
        issued_at=post_iss_dt.isoformat(), target_valid_time=post_tgt_dt.isoformat(), horizon_days=7,
    )
    kw_post["farm_id"] = fid
    kw_post["issuance_cycle_id"] = "post_k_cyc"
    kw_post["crop_posterior"] = {
        "crop": "citrus",
        "crop_identity_verified": True,
        "crop_confirmed_at": post_iss_dt.isoformat(),
        "crop_season_id": "citrus_cycle_2026",
    }
    kw_post["predicted_channels"]["ndvi"] = {
        "mean": 0.61, "raw_mean": 0.60, "bma_mean": 0.61,
        "sigma": 0.05, "raw_sigma": 0.06, "bma_sigma": 0.05,
        "y_pers": 0.50, "y_pers_observed_at": (post_iss_dt - timedelta(days=2)).isoformat(),
    }
    ledger.record_forecast_issuance(**kw_post, server_now_override=post_iss_dt)
    ev_post = _commit_obs_event(
        wl, plot_id=pid, tenant_id=tid, geometry_hash=geom,
        scene_id="S2_POST_K_AUG25", source="sentinel2",
        acquired_at=post_tgt_dt.isoformat(),
        committed_at="2026-08-25T16:00:00+00:00",
        metrics={"ndvi_mean": 0.62},
    )
    with patch("services.agribrain.layer05_asmae.history.prospective_scoring_pipeline.datetime") as mdt:
        mdt.now.return_value = datetime(2026, 8, 25, 18, 0, tzinfo=timezone.utc)
        mdt.side_effect = lambda *a, **k: datetime(*a, **k)
        pipeline.ingest_and_score_observation(
            plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom,
            observation_event_id=ev_post["event_id"], as_of_time="2026-08-25T18:00:00+00:00",
        )

    # 1. Bitemporal query (T=2026-09-01, K=2026-08-15):
    #    - Must see ONLY the 24 early scores (excluding BOTH the Aug 20 late-committed score AND the Aug 25 score!)
    #    - Must treat crop_confirmed_at=2026-08-22 as NOT verified as of K=Aug 15!
    q_tk = pipeline.evaluate_continuous_qualification(
        plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom,
        valid_time_T="2026-09-01T00:00:00+00:00",
        knowledge_cutoff_K="2026-08-15T00:00:00+00:00",
        crop_identity_verified=True,
        crop_confirmed_at=crop_conf_iso,
    )
    assert q_tk["valid_time_T"] == "2026-09-01T00:00:00+00:00"
    assert q_tk["knowledge_cutoff_K"] == "2026-08-15T00:00:00+00:00"
    assert q_tk["effective_cutoff"]["valid_cutoff"] == "2026-08-15T00:00:00+00:00"
    assert q_tk["effective_cutoff"]["knowledge_cutoff"] == "2026-08-15T00:00:00+00:00"
    assert q_tk["crop_confirmed_at"] == crop_conf_iso
    assert q_tk["live_prospective_score_count"] == 24
    assert q_tk["excluded_future_as_of_count"] == 2
    assert q_tk["crop_identity_verified_as_of"] is False
    assert q_tk["qualification_passed"] is False
    assert "crop_confirmation_after_knowledge_cutoff" in q_tk["block_reasons"]

    # 2. Ledger summarize() with (T=2026-09-01, K=2026-08-15) excludes post-K issuance & both post-K scores!
    sm_tk = ledger.summarize(
        plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom,
        valid_time_T="2026-09-01T00:00:00+00:00",
        knowledge_cutoff_K="2026-08-15T00:00:00+00:00",
    )
    assert sm_tk["issuance_count"] == 25  # 24 early + fc_late_commit_h7 (issued Aug 5 <= K), excludes fc_post_k_h7 (Aug 18)
    assert sm_tk["worldline_verified_score_count"] == 24  # excludes both Aug 20 and Aug 25 scores!
    assert sm_tk["valid_time_T"] == "2026-09-01T00:00:00+00:00"
    assert sm_tk["knowledge_cutoff_K"] == "2026-08-15T00:00:00+00:00"

    # 3. Full visibility at (T=2026-09-01, K=2026-09-01): all 26 scores visible & crop verified -> PASSES!
    q_full = pipeline.evaluate_continuous_qualification(
        plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=geom,
        valid_time_T="2026-09-01T00:00:00+00:00",
        knowledge_cutoff_K="2026-09-01T00:00:00+00:00",
        crop_identity_verified=True,
        crop_confirmed_at=crop_conf_iso,
    )
    assert q_full["live_prospective_score_count"] == 26
    assert q_full["excluded_future_as_of_count"] == 0
    assert q_full["crop_identity_verified_as_of"] is True
    assert q_full["qualification_passed"] is True


def test_v41_canonical_issuance_strict_weather_and_lifecycle_delegation_controls(tmp_path: Path):
    """V4.1 Lane A: CanonicalForecastIssuanceService enforces strict_weather_availability & lifecycle delegates Stage 5 cleanly."""
    import numpy as np

    from services.agribrain.geometry_contract import compute_geometry_hash
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer05_asmae.history.autonomous_lifecycle import (
        AutonomousWorldModelLifecycle,
        LocalSceneStoreDiscoveryAdapter,
    )
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        CanonicalForecastIssuanceService,
        ProspectiveObservationScoringPipeline,
    )

    poly = {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[2.655, 36.507], [2.660, 36.507], [2.660, 36.512], [2.655, 36.512], [2.655, 36.507]]],
        },
    }
    gh = compute_geometry_hash(poly)
    tenant_id, farm_id, plot_id = "t_v41_wx", "f_v41_wx", "p_v41_wx"
    artifacts_dir = tmp_path / "artifacts_v41_wx"

    class _LocalStore:
        def __init__(self, base: Path) -> None:
            self.base_dir = str(base)
            base.mkdir(parents=True, exist_ok=True)
            self.raster_store = RasterStore()

    store = _LocalStore(artifacts_dir / "scenes" / plot_id)
    wl = CanonicalWorldlineService(root=artifacts_dir / "wl", require_durable_anchor=False)
    ledger = ProspectiveForecastLedger(
        artifacts_dir / "prospective_forecast_ledger",
        require_worldline_proof=True,
        enforce_server_issuance_clock=True,
    )

    now_dt = datetime.now(timezone.utc)
    # Build weather with 2 days missing available_at!
    wx = {}
    for off in range(-20, 0):
        d = (now_dt + timedelta(days=off)).date()
        row = {"temp_max": 24.0, "temp_min": 12.0, "precipitation": 0.0, "et0": 3.0}
        if off not in (-18, -17):
            row["available_at"] = (d + timedelta(days=1)).isoformat() + "T00:00:00+00:00"
        wx[d.isoformat()] = row

    # Seed 1 committed scene + 1 uncommitted scene on disk
    h, w = 12, 12
    dx = (2.660 - 2.655) / w
    dy = (36.512 - 36.507) / h
    for sid, d_back, commit_it in [("S2_COMMITTED", 6, True), ("S2_UNCOMMITTED", 2, False)]:
        sdir = Path(store.base_dir) / sid
        sdir.mkdir(parents=True, exist_ok=True)
        acq = (now_dt - timedelta(days=d_back)).isoformat()
        store.raster_store.save_band(str(sdir / "B04.npz"), np.full((h, w), 0.08, dtype=np.float32))
        store.raster_store.save_band(str(sdir / "B08.npz"), np.full((h, w), 0.34, dtype=np.float32))
        store.raster_store.save_band(str(sdir / "SCL.npz"), np.full((h, w), 4, dtype=np.int16))
        (sdir / "metadata.json").write_text(
            json.dumps({
                "scene_id": sid, "sensor": "sentinel2", "acquisition_datetime": acq,
                "crs": "EPSG:4326", "transform": [2.655, dx, 0.0, 36.512, 0.0, -dy], "width": w, "height": h,
            }),
            encoding="utf-8",
        )
        if commit_it:
            _commit_obs_event(
                wl, plot_id=plot_id, tenant_id=tenant_id, geometry_hash=gh,
                scene_id=sid, source="sentinel2", acquired_at=acq,
                committed_at=(now_dt - timedelta(days=d_back) + timedelta(hours=2)).isoformat(),
                metrics={"ndvi_mean": 0.62},
            )

    recon = HistoricalStateReconstructor(worldline=wl, checkpoint_root=artifacts_dir / "cp", scene_store=store, n_ensemble=6)
    svc = CanonicalForecastIssuanceService(artifacts_dir=artifacts_dir, worldline=wl, ledger=ledger, reconstructor=recon, scene_store=store)
    iss_out = svc.issue_canonical_prospective_forecasts(
        tenant_id=tenant_id, farm_id=farm_id, plot_id=plot_id, geometry_hash=gh,
        polygon_geojson=poly, daily_weather=wx, forecast_horizons_days=(7,),
        strict_weather_availability=True, forecast_id_prefix="canon",
    )
    assert len(iss_out["issued_forecast_ids"]) == 1
    assert iss_out["issued_forecast_ids"][0].startswith("canon_")
    assert iss_out["weather_provenance_summary"]["excluded_missing_availability_days"] >= 2
    assert iss_out["weather_provenance_summary"]["weather_availability_mode"] == "strict_causal_availability_verified"

    # AutonomousWorldModelLifecycle with discover_from_scene_store=False skips S2_UNCOMMITTED & delegates Stage 5 cleanly!
    pipeline = ProspectiveObservationScoringPipeline(worldline=wl, ledger=ledger, scene_store=store, reconstructor=recon, artifacts_dir=artifacts_dir)
    lifecycle = AutonomousWorldModelLifecycle(
        worldline=wl, reconstructor=recon, ledger=ledger, pipeline=pipeline, scene_store=store,
        acquisition_adapter=LocalSceneStoreDiscoveryAdapter(),
    )
    cyc = lifecycle.run_cycle(
        tenant_id=tenant_id, farm_id=farm_id, plot_id=plot_id, geometry_hash=gh,
        polygon_geojson=poly, daily_weather=wx,
        discover_from_scene_store=False,
        strict_weather_availability=True,
        issue_next_forecasts=True,
        forecast_horizons_days=(14,),
    )
    assert cyc["discovered_scene_count"] == 0
    assert cyc["admitted_scene_count"] == 0
    assert cyc["stages"]["discover"]["discovery_skipped_reason"] == "discover_from_scene_store_disabled"
    assert cyc["stages"]["discover"]["acquisition_mode"] == "local_scene_store_scan"
    assert cyc["stages"]["discover"]["external_satellite_download_performed"] is False
    assert cyc["stages"]["assimilation"]["strict_weather_availability"] is True
    assert cyc["stages"]["next_cycle_issuance"]["strict_weather_availability"] is True
    assert cyc["stages"]["next_cycle_issuance"]["weather_provenance_summary"]["excluded_missing_availability_days"] >= 2
    assert len(cyc["next_cycle_issuances"]) == 1


def test_v41_durable_autonomous_scheduler_locks_recovery_backoff_and_unattended_run(tmp_path: Path):
    """V4.1-C: AutonomousLifecycleScheduler SQLite WAL, atomic lockfiles, stale TTL, crash recovery & backoff."""
    import sqlite3

    from services.agribrain.layer05_asmae.history.autonomous_scheduler import (
        AutonomousLifecycleScheduler,
        PlotCycleLockedError,
        compute_plot_scope_hash,
    )

    sched = AutonomousLifecycleScheduler(
        tmp_path / "sched_state",
        lock_ttl_seconds=60.0,
        base_backoff_seconds=120.0,
        max_backoff_seconds=3600.0,
    )
    t0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

    # 1. Register two plots in SQLite WAL store
    p1 = sched.register_plot("t1", "f1", "plot_a", "sha256:" + "a" * 64, cadence_seconds=3600, now_utc=t0)
    p2 = sched.register_plot("t1", "f1", "plot_b", "sha256:" + "b" * 64, cadence_seconds=3600, now_utc=t0)
    assert p1["enabled"] is True and p2["enabled"] is True
    st0 = sched.get_status()
    assert st0["sqlite_wal_mode"] is True
    assert st0["registered_plot_count"] == 2

    # 2. Atomic per-plot lock prevents concurrent execution & recovers stale lock beyond TTL
    with sched.acquire_plot_lock("t1", "f1", "plot_a", "sha256:" + "a" * 64, now_utc=t0) as lk:
        assert Path(lk["lock_path"]).is_file()
        assert sched.get_status(plot_id="plot_a", now_utc=t0)["active_lock_count"] == 1
        with pytest.raises(PlotCycleLockedError):
            with sched.acquire_plot_lock("t1", "f1", "plot_a", "sha256:" + "a" * 64, now_utc=t0 + timedelta(seconds=10)):
                pass

    # Simulate stale crashed lockfile older than TTL -> recovered cleanly!
    scope_a = compute_plot_scope_hash("t1", "f1", "plot_a", "sha256:" + "a" * 64)
    stale_lock_path = sched._lock_file_path(scope_a)
    stale_lock_path.write_text(
        json.dumps({"pid": 999999, "acquired_at": (t0 - timedelta(seconds=180)).isoformat(), "owner_token": "dead"}),
        encoding="utf-8",
    )
    with sched.acquire_plot_lock("t1", "f1", "plot_a", "sha256:" + "a" * 64, now_utc=t0) as lk_rec:
        assert lk_rec["stale_recovered"] is True

    # 3. Simulated crashed RUNNING row in cycle_runs -> recover_interrupted_cycles marks INTERRUPTED & schedules immediate resume
    with sqlite3.connect(str(sched.db_path)) as conn:
        conn.execute(
            """
            INSERT INTO cycle_runs (
                cycle_id, scope_hash, tenant_id, farm_id, plot_id, geometry_hash, namespace,
                status, last_completed_stage, started_at, updated_at, consecutive_failures, worker_pid
            ) VALUES (?, ?, 't1', 'f1', 'plot_a', ?, 'default', 'RUNNING', 'pre_assimilation_scoring', ?, ?, 0, 999999)
            """,
            ("sched_crashed_01", scope_a, "sha256:" + "a" * 64, (t0 - timedelta(minutes=5)).isoformat(), (t0 - timedelta(minutes=5)).isoformat()),
        )
        conn.commit()
    rec_out = sched.recover_interrupted_cycles(now_utc=t0)
    assert rec_out["recovered_count"] == 1
    assert rec_out["recovered_cycles"][0]["cycle_id"] == "sched_crashed_01"
    assert sched.get_status(plot_id="plot_a")["interrupted_count"] == 1

    # 4. Managed cycle failure persists FAILED status + exponential backoff (120s -> 240s)
    class _StubLifecycle:
        def __init__(self, fail_plots: set[str]) -> None:
            self.fail_plots = fail_plots
            self.calls: list[str] = []

        def run_cycle(self, *, plot_id: str, **kwargs):
            self.calls.append(plot_id)
            if plot_id in self.fail_plots:
                raise RuntimeError(f"simulated_failure:{plot_id}")
            return {"cycle_id": f"rc_{plot_id}", "plot_id": plot_id, "stages": {"discover": {}, "intelligence_and_learning": {}}}

    failing_lc = _StubLifecycle(fail_plots={"plot_b"})
    f1_res = sched.run_plot_cycle_managed(
        failing_lc, tenant_id="t1", farm_id="f1", plot_id="plot_b", geometry_hash="sha256:" + "b" * 64, force=True, now_utc=t0,
    )
    assert f1_res["status"] == "FAILED"
    assert f1_res["consecutive_failures"] == 1
    assert f1_res["backoff_seconds"] == pytest.approx(120.0)
    f2_res = sched.run_plot_cycle_managed(
        failing_lc, tenant_id="t1", farm_id="f1", plot_id="plot_b", geometry_hash="sha256:" + "b" * 64, force=True, now_utc=t0 + timedelta(seconds=130),
    )
    assert f2_res["status"] == "FAILED"
    assert f2_res["consecutive_failures"] == 2
    assert f2_res["backoff_seconds"] == pytest.approx(240.0)

    # Not due yet at t0 + 200s (backoff expires at t0 + 130 + 240 = t0 + 370s)
    skip_res = sched.run_plot_cycle_managed(
        failing_lc, tenant_id="t1", farm_id="f1", plot_id="plot_b", geometry_hash="sha256:" + "b" * 64, force=False, now_utc=t0 + timedelta(seconds=200),
    )
    assert skip_res["status"] == "SKIPPED_NOT_DUE"

    # 5. Unattended run_due_plots executes both plots once due (resets consecutive_failures on success!)
    healthy_lc = _StubLifecycle(fail_plots=set())
    batch = sched.run_due_plots(lambda plot_rec: healthy_lc, now_utc=t0 + timedelta(seconds=400))
    assert batch["due_count"] == 2
    assert batch["completed_count"] == 2
    assert batch["failed_count"] == 0
    assert healthy_lc.calls == ["plot_a", "plot_b"]  # Recovered INTERRUPTED plot_a prioritized first!

    final_status = sched.get_status()
    assert final_status["completed_count"] == 2
    assert final_status["failed_count"] == 2
    assert final_status["interrupted_count"] == 1
    assert final_status["active_lock_count"] == 0
    assert all(p["consecutive_failures"] == 0 for p in final_status["registered_plots"])


def test_v42_p1_01_real_ledger_score_to_issuance_learning_projection_immutable(tmp_path: Path):
    """V4.2 P1-01: Verified score-to-issuance learning projections bind immutable issuance metadata without disk mutation."""
    import hashlib
    import numpy as np

    from services.agribrain.geometry_contract import compute_geometry_hash
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer05_asmae.history.controlled_learning import (
        LearningDatasetAdmissionContract,
    )
    from services.agribrain.layer05_asmae.history.prospective_forecast_ledger import (
        ProspectiveLedgerError,
        project_score_with_issuance,
    )
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    poly = {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[2.655, 36.507], [2.660, 36.507], [2.660, 36.512], [2.655, 36.512], [2.655, 36.507]]],
        },
    }
    gh = compute_geometry_hash(poly)
    tenant_id, farm_id, plot_id = "t_v42_proj", "f_v42_proj", "p_v42_proj"

    class _LocalStore:
        def __init__(self, base: Path) -> None:
            self.base_dir = str(base)
            base.mkdir(parents=True, exist_ok=True)
            self.raster_store = RasterStore()

    store = _LocalStore(tmp_path / "scenes" / plot_id)
    wl = CanonicalWorldlineService(root=tmp_path / "wl_v42", require_durable_anchor=False)
    ledger = ProspectiveForecastLedger(
        tmp_path / "ledger_v42",
        require_worldline_proof=True,
        enforce_server_issuance_clock=True,
    )
    pipeline = ProspectiveObservationScoringPipeline(worldline=wl, ledger=ledger, scene_store=store)

    iss_dt_1 = datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc)
    tgt_dt_1 = datetime(2026, 4, 8, 10, 0, tzinfo=timezone.utc)
    kw1 = _make_base_issuance_kwargs(
        forecast_id="fc_v42_verified_crop",
        plot_id=plot_id,
        tenant_id=tenant_id,
        geometry_hash=gh,
        issued_at=iss_dt_1.isoformat(),
        target_valid_time=tgt_dt_1.isoformat(),
        horizon_days=7,
    )
    kw1["farm_id"] = farm_id
    kw1["model_version"] = "asmae_v4_2_phys"
    kw1["calibration_version"] = "cal_v4_2_01"
    kw1["state_schema_version"] = "asmae_state_v1_13"
    kw1["crop_posterior"] = {
        "crop_code": "citrus",
        "crop_identity_verified": True,
        "crop_season_id": "citrus_2026_spring",
        "crop_confirmed_at": "2026-03-01T00:00:00+00:00",
    }
    kw1["bma_weights"] = {"asmae_causal_calibrated": 0.6, "water_balance": 0.25, "phenology_memory": 0.15}
    kw1["predicted_channels"]["ndvi"] = {
        "mean": 0.60,
        "raw_mean": 0.58,
        "raw_sigma": 0.06,
        "bma_mean": 0.60,
        "bma_sigma": 0.05,
        "sigma": 0.05,
        "y_pers": 0.50,
        "y_pers_observed_at": (iss_dt_1 - timedelta(days=2)).isoformat(),
        "y_clim": 0.52,
        "expert_preds": {
            "asmae_causal_calibrated": 0.61,
            "water_balance": 0.59,
            "phenology_memory": 0.57,
        },
    }
    iss1 = ledger.record_forecast_issuance(**kw1, server_now_override=iss_dt_1)

    # Second issuance with unverified crop (must transparently label unverified_crop_<year>_Q<q>)
    iss_dt_2 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    tgt_dt_2 = datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc)
    kw2 = _make_base_issuance_kwargs(
        forecast_id="fc_v42_unverified_crop",
        plot_id=plot_id,
        tenant_id=tenant_id,
        geometry_hash=gh,
        issued_at=iss_dt_2.isoformat(),
        target_valid_time=tgt_dt_2.isoformat(),
        horizon_days=14,
    )
    kw2["farm_id"] = farm_id
    kw2["model_version"] = "asmae_v4_2_phys"
    kw2["calibration_version"] = "cal_v4_2_02"
    kw2["crop_posterior"] = {"crop": "unknown", "crop_identity_verified": False}
    kw2["bma_weights"] = {"asmae_causal_calibrated": 1.0}
    kw2["predicted_channels"]["ndvi"] = {
        "mean": 0.55,
        "raw_mean": 0.54,
        "raw_sigma": 0.07,
        "bma_mean": 0.55,
        "bma_sigma": 0.05,
        "sigma": 0.05,
        "y_pers": 0.48,
        "y_pers_observed_at": (iss_dt_2 - timedelta(days=2)).isoformat(),
        "y_clim": 0.50,
    }
    ledger.record_forecast_issuance(**kw2, server_now_override=iss_dt_2)

    # Seed two real physical S2 scenes and admit them to CanonicalWorldlineService
    h, w = 10, 10
    dx = (2.660 - 2.655) / w
    dy = (36.512 - 36.507) / h
    for sid, acq_dt, b04_v, b08_v in [
        ("S2_V42_OBS_1", tgt_dt_1, 0.10, 0.42),  # NDVI = (0.42 - 0.10) / 0.52 = 0.615385
        ("S2_V42_OBS_2", tgt_dt_2, 0.12, 0.42),  # NDVI = (0.42 - 0.12) / 0.54 = 0.555556
    ]:
        sdir = Path(store.base_dir) / sid
        sdir.mkdir(parents=True, exist_ok=True)
        store.raster_store.save_band(str(sdir / "B04.npz"), np.full((h, w), b04_v, dtype=np.float32))
        store.raster_store.save_band(str(sdir / "B08.npz"), np.full((h, w), b08_v, dtype=np.float32))
        store.raster_store.save_band(str(sdir / "SCL.npz"), np.full((h, w), 4, dtype=np.int16))
        (sdir / "metadata.json").write_text(
            json.dumps({
                "scene_id": sid,
                "sensor": "sentinel2",
                "acquisition_datetime": acq_dt.isoformat(),
                "crs": "EPSG:4326",
                "transform": [2.655, dx, 0.0, 36.512, 0.0, -dy],
                "width": w,
                "height": h,
            }),
            encoding="utf-8",
        )
        admitted = pipeline.admit_verified_scene_to_worldline(
            plot_id=plot_id,
            tenant_id=tenant_id,
            geometry_hash=gh,
            qualified_scene={"scene_id": sid, "source": "sentinel2"},
            polygon_geojson=poly,
        )
        assert admitted["already_committed"] is False

    # Reconcile with worldline so real immutable scores are written with raster_content_hash_reverified=True
    reconcile_cutoff = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    rec_out = ledger.reconcile_with_worldline(
        plot_id=plot_id,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=gh,
        worldline=wl,
        scene_store=store,
        polygon_geojson=poly,
        as_of_time=reconcile_cutoff,
    )
    assert rec_out["scored_now_count"] == 2

    # Hash immutable ledger files on disk BEFORE building projections
    scope = ledger._resolve_scope(plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=gh)
    tracked_files = [
        scope.scope_dir / "issuances.jsonl",
        scope.scope_dir / "scores.jsonl",
        scope.anchor_path,
    ]
    pre_digests = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked_files}

    # Project verified learning records via pipeline & ledger
    projections = pipeline.build_verified_learning_projections(
        plot_id=plot_id,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=gh,
    )
    assert len(projections) == 2

    p_ver = next(p for p in projections if p["forecast_id"] == "fc_v42_verified_crop")
    assert p_ver["model_version"] == "asmae_v4_2_phys"
    assert p_ver["calibration_version"] == "cal_v4_2_01"
    assert p_ver["state_schema_version"] == "asmae_state_v1_13"
    assert p_ver["tenant_id"] == tenant_id
    assert p_ver["farm_id"] == farm_id
    assert p_ver["plot_id"] == plot_id
    assert p_ver["geometry_hash"] == gh
    assert p_ver["issuance_authority_mode"] == "LIVE_PROSPECTIVE_SERVER_CLOCK"
    assert p_ver["prospective_qualification_eligible"] is True
    assert p_ver["crop_identity_verified"] is True
    assert p_ver["crop_code"] == "citrus"
    assert p_ver["crop_season_id"] == "citrus_2026_spring"
    assert p_ver["bma_weights"] == {"asmae_causal_calibrated": 0.6, "water_balance": 0.25, "phenology_memory": 0.15}
    assert p_ver["raw_mean"] == pytest.approx(0.58)
    assert p_ver["raw_sigma"] == pytest.approx(0.06)
    assert p_ver["bma_mean"] == pytest.approx(0.60)
    assert p_ver["bma_sigma"] == pytest.approx(0.05)
    assert p_ver["y_pers"] == pytest.approx(0.50)
    assert p_ver["y_clim"] == pytest.approx(0.52)
    assert p_ver["raster_content_hash_reverified"] is True
    assert p_ver["baseline_frozen_at_issuance"] is True
    assert p_ver["observation_event_id"] == p_ver["matched_observation_event_id"]
    assert p_ver["projection_source"] == "canonical_ledger_issuance_join_v4_2"
    assert set(p_ver["expert_errors"].keys()) == {"asmae_causal_calibrated", "water_balance", "phenology_memory"}
    assert p_ver["expert_errors"]["asmae_causal_calibrated"] == pytest.approx(0.61 - p_ver["y_obs"], abs=1e-6)

    p_unv = next(p for p in projections if p["forecast_id"] == "fc_v42_unverified_crop")
    assert p_unv["crop_identity_verified"] is False
    assert p_unv["crop_season_id"] == "unverified_crop_2026_Q3"

    # Projections pass LearningDatasetAdmissionContract with ZERO rejections!
    admitted_learning, audit = LearningDatasetAdmissionContract().admit_records(
        prospective_score_receipts=projections,
        historical_walkforward_residuals=[],
    )
    assert len(admitted_learning) == 2
    assert audit["rejected_count"] == 0

    # Bitemporal cutoff excludes July score when valid_time_T = 2026-05-01
    proj_early = pipeline.build_verified_learning_projections(
        plot_id=plot_id,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=gh,
        valid_time_T="2026-05-01T00:00:00+00:00",
        knowledge_cutoff_K=reconcile_cutoff,
    )
    assert [p["forecast_id"] for p in proj_early] == ["fc_v42_verified_crop"]

    # Mismatched forecast_id or issuance_record_sha256 MUST fail closed with ProspectiveLedgerError
    bad_score = dict(rec_out["scored_receipts"][0])
    bad_score["issuance_record_sha256"] = "f" * 64
    with pytest.raises(ProspectiveLedgerError, match="score_to_issuance_sha256_mismatch"):
        project_score_with_issuance(bad_score, iss1.to_dict())

    bad_fid = dict(rec_out["scored_receipts"][0])
    bad_fid["forecast_id"] = "wrong_forecast_id"
    with pytest.raises(ProspectiveLedgerError, match="score_to_issuance_forecast_id_mismatch"):
        project_score_with_issuance(bad_fid, iss1.to_dict())

    # Continuous qualification reports BOTH calendar quarters and verified crop seasons + nested breakdown
    qual = pipeline.evaluate_continuous_qualification(
        plot_id=plot_id,
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=gh,
    )
    assert qual["distinct_calendar_quarters_evaluated"] == 2
    assert qual["distinct_verified_crop_seasons_evaluated"] == 1
    assert qual["verified_crop_seasons_evaluated"] == ["citrus_2026_spring"]
    assert "citrus_2026_spring" in qual["by_crop_season_channel_horizon"]
    assert "ndvi" in qual["by_crop_season_channel_horizon"]["citrus_2026_spring"]
    assert "short_1_7d" in qual["by_crop_season_channel_horizon"]["citrus_2026_spring"]["ndvi"]
    assert "unverified_crop_2026_Q3" in qual["by_crop_season_channel_horizon"]

    # Immutable files on disk MUST remain 100% byte-identical after all projections & evaluations
    post_digests = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked_files}
    assert post_digests == pre_digests


def test_v42_p1_03_renewable_lease_heartbeat_fencing_generation_and_stage_checkpoints(tmp_path: Path):
    """V4.2 P1-03 / V4.2-F: Renewable leases, fencing_generation, per-stage checkpoints, validation history & daemon worker."""
    import sqlite3
    import time as _time

    from services.agribrain.layer05_asmae.history.autonomous_scheduler import (
        AutonomousLifecycleScheduler,
        AutonomousSchedulerWorker,
        LeaseLostError,
        PlotCycleLockedError,
        compute_plot_scope_hash,
    )

    state_dir = tmp_path / "sched_v42"
    sched = AutonomousLifecycleScheduler(
        state_dir,
        lock_ttl_seconds=0.35,
        base_backoff_seconds=60.0,
        max_backoff_seconds=600.0,
    )
    tenant_id, farm_id, plot_id = "t_v42", "f_v42", "plot_lease"
    geom_hash = "sha256:" + "c" * 64
    scope_hash = compute_plot_scope_hash(tenant_id, farm_id, plot_id, geom_hash)
    sched.register_plot(tenant_id, farm_id, plot_id, geom_hash, cadence_seconds=3600)

    # 1. Long-running worker renewing lease past initial TTL is NOT stale, blocks concurrent workers,
    #    checkpoints EVERY stage in SQLite, and persists validation consumption + candidate lineage!
    observed_db_stages: list[str] = []
    concurrent_blocked = False
    recovered_during_active = -1

    class _LongRunningLifecycle:
        def __init__(self) -> None:
            self.seen_prior_val_ids: list[list[str]] = []

        def run_cycle(
            self,
            *,
            tenant_id: str,
            farm_id: str,
            plot_id: str,
            geometry_hash: str,
            namespace: str = "default",
            stage_callback=None,
            previously_used_validation_obs_ids=(),
            **kwargs,
        ):
            nonlocal concurrent_blocked, recovered_during_active
            self.seen_prior_val_ids.append(list(previously_used_validation_obs_ids))
            stages = [
                "discover",
                "admit",
                "pre_assimilation_scoring",
                "assimilation",
                "next_cycle_issuance",
                "intelligence_and_learning",
            ]
            for idx, st in enumerate(stages):
                if idx == 2:
                    # Sleep PAST the initial 0.35s TTL so heartbeat renewal must keep the lease alive!
                    _time.sleep(0.55)
                    assert sched._is_lock_stale(
                        sched._lock_file_path(scope_hash),
                        now_dt=datetime.now(timezone.utc),
                        ttl_seconds=0.35,
                    ) is False
                    try:
                        with sched.acquire_plot_lock(tenant_id, farm_id, plot_id, geometry_hash, namespace, lock_ttl_seconds=0.35):
                            pass
                    except PlotCycleLockedError:
                        concurrent_blocked = True
                    recovered_during_active = sched.recover_interrupted_cycles()["recovered_count"]
                if callable(stage_callback):
                    stage_callback(st, {"ok": True})
                    with sqlite3.connect(str(sched.db_path)) as conn:
                        row = conn.execute(
                            "SELECT last_completed_stage FROM cycle_runs WHERE scope_hash = ? ORDER BY started_at DESC LIMIT 1",
                            (scope_hash,),
                        ).fetchone()
                        assert row is not None
                        observed_db_stages.append(str(row[0]))
            return {
                "cycle_id": "rc_v42_long",
                "plot_id": plot_id,
                "stages": {s: {"ok": True} for s in stages},
                "learning_proposal": {
                    "proposal_id": f"learn_v42_{len(self.seen_prior_val_ids)}",
                    "status": "CANDIDATE_SHADOW_ONLY",
                    "execution_mode": "REAL_SEQUENTIAL_ENKF_KNKF_BMA_REPLAY",
                    "dataset_manifest_hash": "d" * 64,
                    "previous_parameter_hash": "a" * 64,
                    "candidate_parameter_hash": "b" * 64,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "validation_observation_ids": ["obs_val_001::ndvi", "obs_val_002::ndvi"],
                },
            }

    lc = _LongRunningLifecycle()
    res1 = sched.run_plot_cycle_managed(
        lc,
        tenant_id=tenant_id,
        farm_id=farm_id,
        plot_id=plot_id,
        geometry_hash=geom_hash,
        force=True,
        lock_ttl_seconds=0.35,
    )
    assert res1["status"] == "COMPLETED"
    assert res1["fencing_generation"] == 1
    assert res1["lease_renewals"] >= 2
    assert concurrent_blocked is True
    assert recovered_during_active == 0
    assert observed_db_stages == [
        "discover",
        "admit",
        "pre_assimilation_scoring",
        "assimilation",
        "next_cycle_issuance",
        "intelligence_and_learning",
    ]
    assert lc.seen_prior_val_ids[0] == []

    # 2. Persistent validation consumption & learning lineage survive scheduler restart!
    sched_restarted = AutonomousLifecycleScheduler(state_dir, lock_ttl_seconds=30.0)
    consumed_after_restart = sched_restarted.get_consumed_validation_obs_ids(scope_hash)
    assert consumed_after_restart == ["obs_val_001::ndvi", "obs_val_002::ndvi"]
    lineage = sched_restarted.get_learning_lineage(scope_hash)
    assert len(lineage) == 1
    assert lineage[0]["proposal_id"] == "learn_v42_1"
    assert lineage[0]["status"] == "CANDIDATE_SHADOW_ONLY"

    # Next cycle automatically receives persisted validation IDs from SQLite WAL
    class _FastLifecycle:
        def __init__(self) -> None:
            self.received_val_ids: list[str] = []

        def run_cycle(self, *, previously_used_validation_obs_ids=(), stage_callback=None, **kwargs):
            self.received_val_ids = list(previously_used_validation_obs_ids)
            if callable(stage_callback):
                stage_callback("discover")
            return {"cycle_id": "rc_fast", "stages": {"discover": {}}}

    fast_lc = _FastLifecycle()
    res2 = sched_restarted.run_plot_cycle_managed(
        fast_lc,
        tenant_id=tenant_id,
        farm_id=farm_id,
        plot_id=plot_id,
        geometry_hash=geom_hash,
        force=True,
    )
    assert res2["status"] == "COMPLETED"
    assert res2["fencing_generation"] == 2
    assert fast_lc.received_val_ids == ["obs_val_001::ndvi", "obs_val_002::ndvi"]

    # 3. Stale worker with old fencing_generation raises LeaseLostError on renew/assert/stage commit
    t_base = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
    with sched_restarted.acquire_plot_lock(
        tenant_id, farm_id, plot_id, geom_hash, lock_ttl_seconds=30.0, now_utc=t_base,
    ) as lease_old:
        assert lease_old.fencing_generation == 3
        # Insert a RUNNING cycle owned by lease_old
        with sqlite3.connect(str(sched_restarted.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO cycle_runs (
                    cycle_id, scope_hash, tenant_id, farm_id, plot_id, geometry_hash, namespace,
                    status, last_completed_stage, started_at, updated_at, consecutive_failures,
                    worker_pid, fencing_generation
                ) VALUES ('cyc_stale_gen3', ?, ?, ?, ?, ?, 'default', 'RUNNING', 'discover', ?, ?, 0, 123, 3)
                """,
                (scope_hash, tenant_id, farm_id, plot_id, geom_hash, t_base.isoformat(), t_base.isoformat()),
            )
            conn.commit()

        # Worker B takes over after expiry (t_base + 60s) -> fencing_generation advances to 4!
        with sched_restarted.acquire_plot_lock(
            tenant_id, farm_id, plot_id, geom_hash, lock_ttl_seconds=30.0, now_utc=t_base + timedelta(seconds=60),
        ) as lease_new:
            assert lease_new.fencing_generation == 4
            assert lease_new["stale_recovered"] is True

            # Stale worker with old fencing_generation=3 MUST fail closed with LeaseLostError!
            with pytest.raises(LeaseLostError):
                lease_old.assert_lease_valid(now_utc=t_base + timedelta(seconds=61))
            with pytest.raises(LeaseLostError):
                lease_old.renew_lease(now_utc=t_base + timedelta(seconds=61))
            with pytest.raises(LeaseLostError):
                sched_restarted._update_cycle_stage(
                    "cyc_stale_gen3",
                    "assimilation",
                    lease=lease_old,
                    now_utc=t_base + timedelta(seconds=61),
                )
            # Confirm cycle_runs was NOT mutated by stale worker!
            with sqlite3.connect(str(sched_restarted.db_path)) as conn:
                st_val = conn.execute(
                    "SELECT last_completed_stage FROM cycle_runs WHERE cycle_id = 'cyc_stale_gen3'"
                ).fetchone()[0]
                assert st_val == "discover"

    # 4. AutonomousSchedulerWorker: run_once() + background start()/stop() executes unattended!
    worker_calls: list[str] = []

    class _WorkerLifecycle:
        def run_cycle(self, *, plot_id: str, stage_callback=None, **kwargs):
            worker_calls.append(plot_id)
            if callable(stage_callback):
                stage_callback("intelligence_and_learning")
            return {"cycle_id": f"worker_{len(worker_calls)}", "stages": {"intelligence_and_learning": {}}}

    # Register a due plot and run_once()
    t_worker = datetime.now(timezone.utc)
    sched_restarted.register_plot(
        tenant_id,
        farm_id,
        "plot_worker_due",
        "sha256:" + "e" * 64,
        cadence_seconds=60,
        next_due_at=(t_worker - timedelta(seconds=10)).isoformat(),
        now_utc=t_worker,
    )
    worker = AutonomousSchedulerWorker(
        sched_restarted,
        lambda plot_rec: _WorkerLifecycle(),
        poll_interval_seconds=0.1,
        max_plots_per_tick=5,
    )
    tick1 = worker.run_once(now_utc=t_worker)
    assert tick1["completed_count"] >= 1
    assert "plot_worker_due" in worker_calls
    st_w1 = worker.status()
    assert st_w1["ticks_executed"] == 1
    assert st_w1["last_error"] is None

    # Make plot due again and prove background daemon start()/stop() picks it up automatically!
    sched_restarted.register_plot(
        tenant_id,
        farm_id,
        "plot_worker_daemon",
        "sha256:" + "f" * 64,
        cadence_seconds=3600,
        next_due_at=(datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(),
    )
    worker.start()
    try:
        assert worker.is_running is True
        deadline = _time.monotonic() + 3.0
        while "plot_worker_daemon" not in worker_calls and _time.monotonic() < deadline:
            _time.sleep(0.05)
        assert "plot_worker_daemon" in worker_calls
    finally:
        worker.stop(timeout=3.0)
    assert worker.is_running is False
    assert worker.status()["ticks_executed"] >= 2

    # 5. Scheduler status exposes fencing generations, validation consumption & lineage counts
    status_full = sched_restarted.get_status()
    assert status_full["max_fencing_generation"] >= 4
    assert status_full["consumed_validation_observation_count"] == 2
    assert status_full["learning_lineage_count"] == 1
    assert status_full["active_lease_count"] == 0

    # 6. Pre-V4.2 DB migration (older cycle_runs table without fencing_generation) upgrades safely
    legacy_dir = tmp_path / "legacy_sched_db"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_db = legacy_dir / "autonomous_scheduler_state.sqlite3"
    with sqlite3.connect(str(legacy_db)) as conn:
        conn.execute(
            """
            CREATE TABLE cycle_runs (
                cycle_id TEXT PRIMARY KEY,
                scope_hash TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                farm_id TEXT NOT NULL,
                plot_id TEXT NOT NULL,
                geometry_hash TEXT NOT NULL,
                namespace TEXT NOT NULL DEFAULT 'default',
                status TEXT NOT NULL,
                last_completed_stage TEXT,
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT,
                next_due_at TEXT,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                error_message TEXT,
                receipt_json TEXT,
                worker_pid INTEGER
            )
            """
        )
        conn.commit()
    migrated_sched = AutonomousLifecycleScheduler(legacy_dir)
    with sqlite3.connect(str(migrated_sched.db_path)) as conn:
        col_names = {r[1] for r in conn.execute("PRAGMA table_info(cycle_runs)").fetchall()}
        assert "fencing_generation" in col_names


def test_v43_p1_06_verified_crop_cycles_govern_qualification_not_calendar_quarters(tmp_path: Path):
    """V42-P1-06: Verified crop cycles govern qualification; calendar quarters or missing crop_season_id MUST fail."""
    from unittest.mock import patch

    from services.agribrain.layer05_asmae.history.prospective_forecast_ledger import (
        project_score_with_issuance,
    )
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    def _run_cohort(sub_name: str, season_fn):
        wl = CanonicalWorldlineService(root=tmp_path / f"wl_{sub_name}", require_durable_anchor=False)
        ledger = ProspectiveForecastLedger(tmp_path / f"ledger_{sub_name}", require_worldline_proof=True)
        pipeline = ProspectiveObservationScoringPipeline(worldline=wl, ledger=ledger)
        pid, tid, fid, geom = f"p_{sub_name}", f"t_{sub_name}", f"f_{sub_name}", f"g_{sub_name}"
        base_dt = datetime(2025, 1, 15, 12, 0, tzinfo=timezone.utc)
        last_iss = None
        last_score = None
        # 12 cycles spaced 15 days apart across Q1 + Q2 + Q3 of 2025 (3 distinct calendar quarters!)
        for cyc in range(12):
            iss_dt = base_dt + timedelta(days=cyc * 15)
            for h_days in (7, 14):
                target_dt = iss_dt + timedelta(days=h_days)
                kw = _make_base_issuance_kwargs(
                    forecast_id=f"fc_{sub_name}_{cyc}_h{h_days}",
                    plot_id=pid,
                    tenant_id=tid,
                    geometry_hash=geom,
                    issued_at=iss_dt.isoformat(),
                    target_valid_time=target_dt.isoformat(),
                    horizon_days=h_days,
                )
                kw["farm_id"] = fid
                kw["issuance_cycle_id"] = f"{sub_name}_cyc_{cyc:02d}"
                crop_post = {
                    "crop": "citrus",
                    "crop_identity_verified": True,
                    "crop_confirmed_at": iss_dt.isoformat(),
                }
                cs_val = season_fn(cyc)
                if cs_val is not None:
                    crop_post["crop_season_id"] = cs_val
                kw["crop_posterior"] = crop_post
                kw["predicted_channels"]["ndvi"] = {
                    "mean": 0.61 if cyc < 10 else 0.68,
                    "raw_mean": 0.60,
                    "bma_mean": 0.61,
                    "sigma": 0.05,
                    "raw_sigma": 0.06,
                    "bma_sigma": 0.05,
                    "y_pers": 0.50,
                    "y_pers_observed_at": (iss_dt - timedelta(days=2)).isoformat(),
                    "y_clim": 0.53,
                }
                last_iss = ledger.record_forecast_issuance(**kw, server_now_override=iss_dt)
                ev = _commit_obs_event(
                    wl,
                    plot_id=pid,
                    tenant_id=tid,
                    geometry_hash=geom,
                    scene_id=f"S2_{sub_name}_{cyc}_{h_days}",
                    source="sentinel2",
                    acquired_at=target_dt.isoformat(),
                    committed_at=(target_dt + timedelta(hours=3)).isoformat(),
                    metrics={"ndvi_mean": 0.62},
                )
                with patch(
                    "services.agribrain.layer05_asmae.history.prospective_scoring_pipeline.datetime"
                ) as mock_dt:
                    mock_dt.now.return_value = target_dt + timedelta(hours=4)
                    mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
                    ing = pipeline.ingest_and_score_observation(
                        plot_id=pid,
                        tenant_id=tid,
                        farm_id=fid,
                        geometry_hash=geom,
                        observation_event_id=ev["event_id"],
                        as_of_time=(target_dt + timedelta(hours=4)).isoformat(),
                    )
                    if ing["scored_receipts"]:
                        last_score = ing["scored_receipts"][-1]
        qual = pipeline.evaluate_continuous_qualification(
            plot_id=pid,
            tenant_id=tid,
            farm_id=fid,
            geometry_hash=geom,
            crop_identity_verified=True,
        )
        return qual, last_score, last_iss

    # Case 1: 3 calendar quarters within 1 single verified crop cycle -> MUST FAIL!
    q_one_cycle, _, _ = _run_cohort("one_cycle", lambda _cyc: "citrus_cycle_2025")
    assert q_one_cycle["distinct_calendar_quarters_evaluated"] >= 2
    assert q_one_cycle["distinct_verified_crop_seasons_evaluated"] == 1
    assert q_one_cycle["distinct_seasons_evaluated"] == 1
    assert q_one_cycle["seasonal_qualification_basis"] == "verified_crop_cycles_only"
    assert q_one_cycle["qualification_passed"] is False
    assert q_one_cycle["qualification_status"] == "HOLD_INSUFFICIENT_SEASONAL_DIVERSITY"
    assert any(
        "insufficient_verified_crop_seasons:1<2_verified_crop_cycles" in r
        for r in q_one_cycle["block_reasons"]
    )

    # Case 2: Missing crop_season_id (even with crop_identity_verified=True across 3 calendar quarters) -> MUST FAIL & NEVER fabricate!
    q_missing_cs, score_missing, iss_missing = _run_cohort("missing_cs", lambda _cyc: None)
    assert q_missing_cs["distinct_calendar_quarters_evaluated"] >= 2
    assert q_missing_cs["distinct_verified_crop_seasons_evaluated"] == 0
    assert q_missing_cs["distinct_seasons_evaluated"] == 0
    assert q_missing_cs["verified_crop_seasons_evaluated"] == []
    assert q_missing_cs["qualification_passed"] is False
    assert any(
        "insufficient_verified_crop_seasons:0<2_verified_crop_cycles" in r
        for r in q_missing_cs["block_reasons"]
    )
    assert score_missing is not None and iss_missing is not None
    proj_missing = project_score_with_issuance(score_missing, iss_missing.to_dict())
    assert proj_missing["crop_season_id"].startswith("unverified_crop_")
    assert proj_missing["crop_season_authoritative"] is False

    # Case 3: 2 explicit authoritative verified crop cycles -> PASSES!
    q_two_cycles, score_ok, iss_ok = _run_cohort(
        "two_cycles",
        lambda cyc: "citrus_cycle_2025" if cyc < 6 else "citrus_cycle_2026",
    )
    assert q_two_cycles["distinct_verified_crop_seasons_evaluated"] == 2
    assert q_two_cycles["distinct_seasons_evaluated"] == 2
    assert q_two_cycles["verified_crop_seasons_evaluated"] == ["citrus_cycle_2025", "citrus_cycle_2026"]
    assert q_two_cycles["seasonal_qualification_basis"] == "verified_crop_cycles_only"
    assert q_two_cycles["qualification_passed"] is True
    assert q_two_cycles["qualification_status"] == "QUALIFIED_PROSPECTIVE_WORLD_MODEL"
    assert q_two_cycles["block_reasons"] == []
    assert score_ok is not None and iss_ok is not None
    proj_ok = project_score_with_issuance(score_ok, iss_ok.to_dict())
    assert proj_ok["crop_season_id"] == "citrus_cycle_2026"
    assert proj_ok["crop_season_authoritative"] is True


def test_v43_p1_03_commit_boundary_fencing_blocks_stale_worker_worldline_and_ledger_writes(tmp_path: Path):
    """V42-P1-03: Expired/superseded fencing_guard aborts worldline admission & ledger issuance with ZERO bytes written."""
    import sqlite3
    import numpy as np

    from services.agribrain.geometry_contract import compute_geometry_hash
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer05_asmae.history.autonomous_scheduler import (
        AutonomousLifecycleScheduler,
        LeaseLostError,
    )
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    poly = {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[2.655, 36.507], [2.660, 36.507], [2.660, 36.512], [2.655, 36.512], [2.655, 36.507]]],
        },
    }
    gh = compute_geometry_hash(poly)
    tenant_id, farm_id, plot_id = "t_fence", "f_fence", "p_fence"

    class _LocalStore:
        def __init__(self, base: Path) -> None:
            self.base_dir = str(base)
            base.mkdir(parents=True, exist_ok=True)
            self.raster_store = RasterStore()

    store = _LocalStore(tmp_path / "scenes" / plot_id)
    sdir = Path(store.base_dir) / "S2_FENCE_01"
    sdir.mkdir(parents=True, exist_ok=True)
    h, w = 8, 8
    dx = (2.660 - 2.655) / w
    dy = (36.512 - 36.507) / h
    store.raster_store.save_band(str(sdir / "B04.npz"), np.full((h, w), 0.10, dtype=np.float32))
    store.raster_store.save_band(str(sdir / "B08.npz"), np.full((h, w), 0.38, dtype=np.float32))
    store.raster_store.save_band(str(sdir / "SCL.npz"), np.full((h, w), 4, dtype=np.int16))
    (sdir / "metadata.json").write_text(
        json.dumps({
            "scene_id": "S2_FENCE_01",
            "sensor": "sentinel2",
            "acquisition_datetime": "2026-11-08T10:30:00+00:00",
            "crs": "EPSG:4326",
            "transform": [2.655, dx, 0.0, 36.512, 0.0, -dy],
            "width": w,
            "height": h,
        }),
        encoding="utf-8",
    )

    wl = CanonicalWorldlineService(root=tmp_path / "wl_fence", require_durable_anchor=False)
    ledger = ProspectiveForecastLedger(tmp_path / "ledger_fence", require_worldline_proof=True)
    pipeline = ProspectiveObservationScoringPipeline(worldline=wl, ledger=ledger, scene_store=store)
    sched = AutonomousLifecycleScheduler(tmp_path / "sched_fence", lock_ttl_seconds=10.0)

    t0 = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    with sched.acquire_plot_lock(tenant_id, farm_id, plot_id, gh, lock_ttl_seconds=10.0, now_utc=t0) as lease_old:
        assert lease_old.fencing_generation == 1
        # Worker B supersedes lease after expiry -> gen advances to 2
        with sched.acquire_plot_lock(
            tenant_id, farm_id, plot_id, gh, lock_ttl_seconds=30.0, now_utc=t0 + timedelta(seconds=20),
        ) as lease_new:
            assert lease_new.fencing_generation == 2

            stale_guard = lambda: lease_old.assert_lease_valid(now_utc=t0 + timedelta(seconds=21))
            active_guard = lambda: lease_new.assert_lease_valid(now_utc=t0 + timedelta(seconds=21))

            # 1. Stale worker blocked at worldline commit boundary -> ZERO events committed!
            with pytest.raises(LeaseLostError):
                pipeline.admit_verified_scene_to_worldline(
                    plot_id=plot_id,
                    tenant_id=tenant_id,
                    geometry_hash=gh,
                    qualified_scene={"scene_id": "S2_FENCE_01", "source": "sentinel2"},
                    polygon_geojson=poly,
                    fencing_guard=stale_guard,
                )
            assert wl.load_all_events(plot_id=plot_id, tenant_id=tenant_id) == []

            # 2. Stale worker blocked inside ledger BEGIN IMMEDIATE -> ZERO rows in SQLite & ZERO bytes in JSONL!
            iss_kw = _make_base_issuance_kwargs(
                forecast_id="fc_stale_blocked",
                plot_id=plot_id,
                tenant_id=tenant_id,
                geometry_hash=gh,
            )
            iss_kw["farm_id"] = farm_id
            with pytest.raises(LeaseLostError):
                ledger.record_forecast_issuance(**iss_kw, fencing_guard=stale_guard)

            scope = ledger._resolve_scope(plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=gh)
            iss_jsonl = ledger._issuance_path(scope)
            assert (not iss_jsonl.exists()) or iss_jsonl.stat().st_size == 0
            db_path = ledger._sqlite_path(scope)
            if db_path.is_file():
                with sqlite3.connect(str(db_path)) as conn:
                    assert conn.execute("SELECT COUNT(*) FROM issuances").fetchone()[0] == 0

            # 3. Active worker with valid fencing_guard commits both worldline & ledger cleanly!
            admitted = pipeline.admit_verified_scene_to_worldline(
                plot_id=plot_id,
                tenant_id=tenant_id,
                geometry_hash=gh,
                qualified_scene={"scene_id": "S2_FENCE_01", "source": "sentinel2"},
                polygon_geojson=poly,
                fencing_guard=active_guard,
            )
            assert admitted["already_committed"] is False
            assert len(wl.load_all_events(plot_id=plot_id, tenant_id=tenant_id)) == 1

            iss_ok = ledger.record_forecast_issuance(**iss_kw, fencing_guard=active_guard)
            assert iss_ok.forecast_id == "fc_stale_blocked"
            assert ledger.verify_chain_integrity(
                plot_id=plot_id, tenant_id=tenant_id, farm_id=farm_id, geometry_hash=gh
            )["issuance_count"] == 1


def test_v43_g_persistent_event_hypothesis_history_survives_scheduler_restart(tmp_path: Path):
    """V4.3-G: event_hypothesis_revisions persists across SQLite restart, injects prior_event_history, and enforces fencing."""
    from services.agribrain.layer05_asmae.history.autonomous_scheduler import (
        AutonomousLifecycleScheduler,
        LeaseLostError,
        compute_plot_scope_hash,
    )

    state_dir = tmp_path / "sched_event_store"
    tenant_id, farm_id, plot_id = "t_ev", "f_ev", "p_ev"
    gh = "sha256:" + "d" * 64
    scope_hash = compute_plot_scope_hash(tenant_id, farm_id, plot_id, gh)

    def _make_lifecycle_payload(as_of_iso: str, rev_top: str, rev_conf: float, rev_applied: bool) -> dict:
        return {
            "structured_event_lifecycles": [
                {
                    "event_id": "anom_cw_20260708",
                    "event_type": "canopy_water_surge",
                    "event_category": "unexplained_anomaly",
                    "stage_1_physical_change": {
                        "variable_or_channel": "canopy_water",
                        "delta": 0.09,
                        "timestamp": "2026-07-08T10:30:00+00:00",
                    },
                    "stage_2_competing_hypotheses": [
                        {"rank": 1, "hypothesis": "irrigation_event", "prior_plausibility": 0.42},
                        {"rank": 2, "hypothesis": "rainfall_pulse", "prior_plausibility": 0.25},
                    ],
                    "stage_5_hypothesis_revision": {
                        "as_of_cutoff": as_of_iso,
                        "revision_applied": rev_applied,
                        "rewrites_historical_knowledge": False,
                        "revised_hypotheses": [
                            {"rank": 1, "hypothesis": rev_top, "revised_plausibility": rev_conf},
                        ],
                    },
                    "stage_6_transferable_learning_signals": {
                        "event_id": "anom_cw_20260708",
                        "event_type": "canopy_water_surge",
                        "event_category": "unexplained_anomaly",
                        "as_of_cutoff": as_of_iso,
                        "top_hypothesis": rev_top,
                        "revised_confidence": rev_conf,
                        "causal_proof_claimed": False,
                    },
                }
            ]
        }

    seen_calls: list[dict] = []

    class _EventLifecycle:
        def __init__(self, as_of_iso: str, rev_conf: float, rev_applied: bool) -> None:
            self.as_of_iso = as_of_iso
            self.rev_conf = rev_conf
            self.rev_applied = rev_applied

        def run_cycle(
            self,
            *,
            tenant_id: str,
            farm_id: str,
            plot_id: str,
            geometry_hash: str,
            namespace: str = "default",
            fencing_guard=None,
            fencing_generation=None,
            prior_event_history=None,
            stage_callback=None,
            **kwargs,
        ):
            assert callable(fencing_guard)
            assert fencing_guard() == fencing_generation
            seen_calls.append({
                "fencing_generation": fencing_generation,
                "prior_event_history": list(prior_event_history or []),
            })
            if callable(stage_callback):
                stage_callback("intelligence_and_learning")
            return {
                "cycle_id": f"rc_{self.as_of_iso[:10]}",
                "stages": {"intelligence_and_learning": {"ok": True}},
                "intervention_intelligence": _make_lifecycle_payload(
                    self.as_of_iso, "irrigation_event", self.rev_conf, self.rev_applied
                ),
            }

    # Cycle 1 on initial scheduler instance
    t1 = datetime(2026, 7, 13, 12, 0, tzinfo=timezone.utc)
    sched1 = AutonomousLifecycleScheduler(state_dir, lock_ttl_seconds=30.0)
    sched1.register_plot(tenant_id, farm_id, plot_id, gh, cadence_seconds=3600, now_utc=t1)
    res1 = sched1.run_plot_cycle_managed(
        _EventLifecycle("2026-07-13T12:00:00+00:00", 0.42, False),
        tenant_id=tenant_id,
        farm_id=farm_id,
        plot_id=plot_id,
        geometry_hash=gh,
        force=True,
        now_utc=t1,
    )
    assert res1["status"] == "COMPLETED"
    assert res1["event_hypothesis_persistence"]["revisions_recorded"] == 1
    assert seen_calls[0]["prior_event_history"] == []
    assert seen_calls[0]["fencing_generation"] == 1
    assert sched1.get_status(plot_id=plot_id)["event_hypothesis_revision_count"] == 1

    # Simulate restart: fresh AutonomousLifecycleScheduler on the same state_dir!
    sched2 = AutonomousLifecycleScheduler(state_dir, lock_ttl_seconds=30.0)
    hist_after_restart = sched2.get_event_hypothesis_history(scope_hash)
    assert len(hist_after_restart) == 1
    assert hist_after_restart[0]["event_key"] == "anom_cw_20260708"
    assert hist_after_restart[0]["prior_top_hypothesis"] == "irrigation_event"
    assert hist_after_restart[0]["revised_confidence"] == pytest.approx(0.42)
    assert hist_after_restart[0]["rewrites_historical_knowledge"] is False

    # Cycle 2 receives persisted Cycle 1 history via prior_event_history and appends revised Cycle 2 snapshot!
    t2 = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)
    res2 = sched2.run_plot_cycle_managed(
        _EventLifecycle("2026-07-25T12:00:00+00:00", 0.71, True),
        tenant_id=tenant_id,
        farm_id=farm_id,
        plot_id=plot_id,
        geometry_hash=gh,
        force=True,
        now_utc=t2,
    )
    assert res2["status"] == "COMPLETED"
    assert len(seen_calls[1]["prior_event_history"]) == 1
    assert seen_calls[1]["prior_event_history"][0]["event_key"] == "anom_cw_20260708"
    assert seen_calls[1]["prior_event_history"][0]["revised_confidence"] == pytest.approx(0.42)
    assert seen_calls[1]["fencing_generation"] == 2

    hist_final = sched2.get_event_hypothesis_history(scope_hash, event_key="anom_cw_20260708")
    assert len(hist_final) == 2
    assert [h["revised_confidence"] for h in hist_final] == [pytest.approx(0.42), pytest.approx(0.71)]
    assert all(h["rewrites_historical_knowledge"] is False for h in hist_final)
    assert sched2.get_status(plot_id=plot_id)["event_hypothesis_revision_count"] == 2

    # Stale lease attempting record_event_hypothesis_revisions MUST raise LeaseLostError without writing!
    with sched2.acquire_plot_lock(tenant_id, farm_id, plot_id, gh, lock_ttl_seconds=10.0, now_utc=t2) as stale_lease:
        with sched2.acquire_plot_lock(
            tenant_id, farm_id, plot_id, gh, lock_ttl_seconds=30.0, now_utc=t2 + timedelta(seconds=20),
        ):
            with pytest.raises(LeaseLostError):
                sched2.record_event_hypothesis_revisions(
                    scope_hash=scope_hash,
                    cycle_id="cyc_stale_event_write",
                    intervention_report=_make_lifecycle_payload("2026-07-26T00:00:00+00:00", "rainfall_pulse", 0.99, True),
                    lease=stale_lease,
                    now_utc=t2 + timedelta(seconds=21),
                )
    assert len(sched2.get_event_hypothesis_history(scope_hash)) == 2


def test_v43_p1_02_score_write_fencing_blocks_stale_lease_and_persists_fencing_generation(tmp_path: Path):
    """V43-P1-02: Stale fencing_guard inside BEGIN IMMEDIATE aborts score & reconciliation_state writes with zero bytes written."""
    import sqlite3

    from services.agribrain.layer05_asmae.history.autonomous_scheduler import (
        AutonomousLifecycleScheduler,
        LeaseLostError,
    )
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    wl = CanonicalWorldlineService(root=tmp_path / "wl_sf", require_durable_anchor=False)
    ledger = ProspectiveForecastLedger(tmp_path / "ledger_sf", require_worldline_proof=True)
    pipeline = ProspectiveObservationScoringPipeline(worldline=wl, ledger=ledger)
    sched = AutonomousLifecycleScheduler(tmp_path / "sched_sf", lock_ttl_seconds=10.0)

    tid, fid, pid, gh = "t_sf", "f_sf", "p_sf", "g_sf"
    iss_dt = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    tgt_dt = iss_dt + timedelta(days=7)
    kw = _make_base_issuance_kwargs(
        forecast_id="fc_sf_01",
        plot_id=pid,
        tenant_id=tid,
        geometry_hash=gh,
        issued_at=iss_dt.isoformat(),
        target_valid_time=tgt_dt.isoformat(),
        horizon_days=7,
    )
    kw["farm_id"] = fid
    ledger.record_forecast_issuance(**kw, server_now_override=iss_dt)

    _commit_obs_event(
        wl,
        plot_id=pid,
        tenant_id=tid,
        geometry_hash=gh,
        scene_id="S2_SF_01",
        source="sentinel2",
        acquired_at=tgt_dt.isoformat(),
        committed_at=(tgt_dt + timedelta(hours=3)).isoformat(),
        metrics={"ndvi_mean": 0.62},
    )

    scope = ledger._resolve_scope(plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh)
    anchor_bytes_before = scope.anchor_path.read_bytes()

    t0 = datetime(2026, 6, 9, 12, 0, tzinfo=timezone.utc)
    with sched.acquire_plot_lock(tid, fid, pid, gh, lock_ttl_seconds=10.0, now_utc=t0) as lease_old:
        assert lease_old.fencing_generation == 1
        with sched.acquire_plot_lock(
            tid, fid, pid, gh, lock_ttl_seconds=30.0, now_utc=t0 + timedelta(seconds=20),
        ) as lease_new:
            assert lease_new.fencing_generation == 2
            stale_guard = lambda: lease_old.assert_lease_valid(now_utc=t0 + timedelta(seconds=21))
            active_guard = lambda: lease_new.assert_lease_valid(now_utc=t0 + timedelta(seconds=21))

            # 1. Stale worker blocked inside score BEGIN IMMEDIATE -> ZERO rows in SQLite scores/reconciliation_state, ZERO JSONL/state/anchor writes!
            with pytest.raises(LeaseLostError):
                ledger.reconcile_with_worldline(
                    plot_id=pid,
                    tenant_id=tid,
                    farm_id=fid,
                    geometry_hash=gh,
                    worldline=wl,
                    as_of_time=(tgt_dt + timedelta(hours=6)).isoformat(),
                    fencing_guard=stale_guard,
                    fencing_generation=lease_old.fencing_generation,
                )

            scores_jsonl = ledger._scores_path(scope)
            rec_state_json = ledger._reconciliation_state_path(scope)
            assert (not scores_jsonl.exists()) or scores_jsonl.stat().st_size == 0
            assert not rec_state_json.exists()
            assert scope.anchor_path.read_bytes() == anchor_bytes_before
            with sqlite3.connect(str(ledger._sqlite_path(scope))) as conn:
                assert conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM reconciliation_state").fetchone()[0] == 0

            # 2. Active worker commits score & reconciliation_state cleanly and persists fencing_generation=2
            rec_ok = pipeline.reconcile_plot_prospective_scores(
                plot_id=pid,
                tenant_id=tid,
                farm_id=fid,
                geometry_hash=gh,
                as_of_time=(tgt_dt + timedelta(hours=6)).isoformat(),
                fencing_guard=active_guard,
                fencing_generation=lease_new.fencing_generation,
            )
            assert rec_ok["scored_now_count"] == 1
            assert rec_ok["scored_receipts"][0]["fencing_generation"] == 2
            saved_state = json.loads(rec_state_json.read_text(encoding="utf-8"))
            assert saved_state["fencing_generation"] == 2
            assert ledger.verify_chain_integrity(
                plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh
            )["chain_valid"] is True

            # 3. Subsequent stale reconciliation_state-only write (no new scores) MUST still fail inside BEGIN IMMEDIATE!
            with pytest.raises(LeaseLostError):
                ledger.reconcile_with_worldline(
                    plot_id=pid,
                    tenant_id=tid,
                    farm_id=fid,
                    geometry_hash=gh,
                    worldline=wl,
                    as_of_time=(tgt_dt + timedelta(hours=12)).isoformat(),
                    fencing_guard=stale_guard,
                    fencing_generation=lease_old.fencing_generation,
                )
            assert json.loads(rec_state_json.read_text(encoding="utf-8"))["reconciled_at"] == (tgt_dt + timedelta(hours=6)).isoformat()


def test_v44_f_durable_production_anchoring_ed25519_hmac_receipts_and_tier_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """V4.4-F: AGRIBRAIN_LEDGER_ANCHOR_KEY_FILE (Ed25519/HMAC), anchor_receipts.jsonl, and dev-tier preservation."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    monkeypatch.delenv("AGRIBRAIN_LEDGER_ANCHOR_SECRET", raising=False)
    monkeypatch.delenv("AGRIBRAIN_CALIBRATION_TRUST_SECRET", raising=False)
    monkeypatch.delenv("AGRIBRAIN_LEDGER_ANCHOR_KEY_FILE", raising=False)
    monkeypatch.delenv("NODE_ENV", raising=False)
    monkeypatch.delenv("AGRIBRAIN_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)

    ledger_root = tmp_path / "ledger_anchor_v44"
    anchor_root = tmp_path / "anchors_v44"

    # 1. Scope A anchored under DEV_EPHEMERAL_ANCHOR_NONPROD
    dev_ledger = ProspectiveForecastLedger(ledger_root, anchor_root=anchor_root, require_production_anchor=False)
    kw_a = _make_base_issuance_kwargs(
        forecast_id="fc_dev_a1", plot_id="p_dev_a", tenant_id="t_v44", geometry_hash="g_dev_a"
    )
    kw_a["farm_id"] = "f_v44"
    dev_ledger.record_forecast_issuance(**kw_a)
    scope_a = dev_ledger._resolve_scope(plot_id="p_dev_a", tenant_id="t_v44", farm_id="f_v44", geometry_hash="g_dev_a")
    receipts_a = dev_ledger._anchor_receipts_path(scope_a)
    assert receipts_a.is_file()
    info_a = dev_ledger.verify_chain_integrity(plot_id="p_dev_a", tenant_id="t_v44", farm_id="f_v44", geometry_hash="g_dev_a")
    assert info_a["anchor_verified"] is True
    assert info_a["anchored_at_issuance_tier"] == "DEV_EPHEMERAL_ANCHOR_NONPROD"
    assert info_a["anchor_authority_tier"] == "DEV_EPHEMERAL_ANCHOR_NONPROD"
    assert info_a["anchor_receipt_count"] == 1

    # 2. Provision durable Ed25519 key file (JSON with explicit anchor_key_id)
    priv_key = ed25519.Ed25519PrivateKey.generate()
    priv_pem = priv_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    ed_json_path = tmp_path / "anchor_ed25519.json"
    ed_json_path.write_text(
        json.dumps({"anchor_key_id": "prod-ed25519-k1", "private_key_pem": priv_pem}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGRIBRAIN_LEDGER_ANCHOR_KEY_FILE", str(ed_json_path))

    # Verifying Scope A under non-strict ledger STILL retains DEV_EPHEMERAL_ANCHOR_NONPROD (never masquerades as prod!)
    info_a_later = dev_ledger.verify_chain_integrity(plot_id="p_dev_a", tenant_id="t_v44", farm_id="f_v44", geometry_hash="g_dev_a")
    assert info_a_later["anchor_verified"] is True
    assert info_a_later["anchored_at_issuance_tier"] == "DEV_EPHEMERAL_ANCHOR_NONPROD"
    assert info_a_later["anchor_authority_tier"] == "DEV_EPHEMERAL_ANCHOR_NONPROD"

    # Even appending a second issuance to Scope A while Ed25519 key is active preserves original issuance tier
    kw_a2 = _make_base_issuance_kwargs(
        forecast_id="fc_dev_a2", plot_id="p_dev_a", tenant_id="t_v44", geometry_hash="g_dev_a"
    )
    kw_a2["farm_id"] = "f_v44"
    dev_ledger.record_forecast_issuance(**kw_a2)
    info_a2 = dev_ledger.verify_chain_integrity(plot_id="p_dev_a", tenant_id="t_v44", farm_id="f_v44", geometry_hash="g_dev_a")
    assert info_a2["anchored_at_issuance_tier"] == "DEV_EPHEMERAL_ANCHOR_NONPROD"
    assert info_a2["anchor_authority_tier"] == "DEV_EPHEMERAL_ANCHOR_NONPROD"
    assert info_a2["anchor_receipt_count"] == 2

    # Strict production ledger MUST reject Scope A (issued under dev tier!)
    prod_ledger = ProspectiveForecastLedger(ledger_root, anchor_root=anchor_root, require_production_anchor=True)
    with pytest.raises(IntegrityTamperError, match="production trust"):
        prod_ledger.verify_chain_integrity(plot_id="p_dev_a", tenant_id="t_v44", farm_id="f_v44", geometry_hash="g_dev_a")

    # 3. Fresh Scope B under Ed25519 key file records & verifies cleanly under require_production_anchor=True
    kw_b = _make_base_issuance_kwargs(
        forecast_id="fc_prod_b1", plot_id="p_prod_b", tenant_id="t_v44", geometry_hash="g_prod_b"
    )
    kw_b["farm_id"] = "f_v44"
    prod_ledger.record_forecast_issuance(**kw_b)
    info_b = prod_ledger.verify_chain_integrity(plot_id="p_prod_b", tenant_id="t_v44", farm_id="f_v44", geometry_hash="g_prod_b")
    assert info_b["anchor_verified"] is True
    assert info_b["anchored_at_issuance_tier"] == "PROVISIONED_ED25519_ANCHOR"
    assert info_b["anchor_authority_tier"] == "PROVISIONED_ED25519_ANCHOR"
    assert info_b["anchor_key_id"] == "prod-ed25519-k1"
    assert info_b["anchor_receipt_count"] == 1

    # Tampering anchor.json or anchor_receipts.jsonl triggers IntegrityTamperError
    scope_b = prod_ledger._resolve_scope(plot_id="p_prod_b", tenant_id="t_v44", farm_id="f_v44", geometry_hash="g_prod_b")
    anchor_b_orig = scope_b.anchor_path.read_text(encoding="utf-8")
    tampered_b = json.loads(anchor_b_orig)
    tampered_b["issuance_count"] = 99
    scope_b.anchor_path.write_text(json.dumps(tampered_b), encoding="utf-8")
    with pytest.raises(IntegrityTamperError):
        prod_ledger.verify_chain_integrity(plot_id="p_prod_b", tenant_id="t_v44", farm_id="f_v44", geometry_hash="g_prod_b")
    scope_b.anchor_path.write_text(anchor_b_orig, encoding="utf-8")

    # 4. Raw secret file via AGRIBRAIN_LEDGER_ANCHOR_KEY_FILE yields PROVISIONED_HMAC_ANCHOR_SECRET
    raw_sec_file = tmp_path / "anchor_hmac.key"
    raw_sec_file.write_text("super-strong-prod-hmac-secret-v44", encoding="utf-8")
    monkeypatch.setenv("AGRIBRAIN_LEDGER_ANCHOR_KEY_FILE", str(raw_sec_file))
    kw_c = _make_base_issuance_kwargs(
        forecast_id="fc_prod_c1", plot_id="p_prod_c", tenant_id="t_v44", geometry_hash="g_prod_c"
    )
    kw_c["farm_id"] = "f_v44"
    prod_ledger.record_forecast_issuance(**kw_c)
    info_c = prod_ledger.verify_chain_integrity(plot_id="p_prod_c", tenant_id="t_v44", farm_id="f_v44", geometry_hash="g_prod_c")
    assert info_c["anchor_verified"] is True
    assert info_c["anchored_at_issuance_tier"] == "PROVISIONED_HMAC_ANCHOR_SECRET"
    assert info_c["anchor_authority_tier"] == "PROVISIONED_HMAC_ANCHOR_SECRET"


def test_v43_p1_05_bitemporal_per_issuance_crop_chronology_blocks_scoring_time_promotion(tmp_path: Path):
    """V43-P1-05: Never promote unverified issuances via scoring-time crop_identity_verified=True; enforce per-issuance chronology & cycle bounds."""
    from unittest.mock import patch

    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        ProspectiveObservationScoringPipeline,
    )

    def _seed_cohort(name: str, crop_post_fn):
        wl = CanonicalWorldlineService(root=tmp_path / f"wl_{name}", require_durable_anchor=False)
        ledger = ProspectiveForecastLedger(tmp_path / f"ledger_{name}", require_worldline_proof=True)
        pipeline = ProspectiveObservationScoringPipeline(worldline=wl, ledger=ledger)
        pid, tid, fid, geom = f"p_{name}", f"t_{name}", f"f_{name}", f"g_{name}"
        base_dt = datetime(2025, 1, 15, 12, 0, tzinfo=timezone.utc)
        for cyc in range(12):
            iss_dt = base_dt + timedelta(days=cyc * 15)
            for h_days in (7, 14):
                target_dt = iss_dt + timedelta(days=h_days)
                kw = _make_base_issuance_kwargs(
                    forecast_id=f"fc_{name}_{cyc}_h{h_days}",
                    plot_id=pid,
                    tenant_id=tid,
                    geometry_hash=geom,
                    issued_at=iss_dt.isoformat(),
                    target_valid_time=target_dt.isoformat(),
                    horizon_days=h_days,
                )
                kw["farm_id"] = fid
                kw["issuance_cycle_id"] = f"{name}_cyc_{cyc:02d}"
                kw["crop_posterior"] = crop_post_fn(cyc, iss_dt, target_dt)
                kw["predicted_channels"]["ndvi"] = {
                    "mean": 0.61 if cyc < 10 else 0.68,
                    "raw_mean": 0.60,
                    "bma_mean": 0.61,
                    "sigma": 0.05,
                    "raw_sigma": 0.06,
                    "bma_sigma": 0.05,
                    "y_pers": 0.50,
                    "y_pers_observed_at": (iss_dt - timedelta(days=2)).isoformat(),
                    "y_clim": 0.53,
                }
                ledger.record_forecast_issuance(**kw, server_now_override=iss_dt)
                ev = _commit_obs_event(
                    wl,
                    plot_id=pid,
                    tenant_id=tid,
                    geometry_hash=geom,
                    scene_id=f"S2_{name}_{cyc}_{h_days}",
                    source="sentinel2",
                    acquired_at=target_dt.isoformat(),
                    committed_at=(target_dt + timedelta(hours=3)).isoformat(),
                    metrics={"ndvi_mean": 0.62},
                )
                with patch("services.agribrain.layer05_asmae.history.prospective_scoring_pipeline.datetime") as mdt:
                    mdt.now.return_value = target_dt + timedelta(hours=4)
                    mdt.side_effect = lambda *a, **k: datetime(*a, **k)
                    pipeline.ingest_and_score_observation(
                        plot_id=pid,
                        tenant_id=tid,
                        farm_id=fid,
                        geometry_hash=geom,
                        observation_event_id=ev["event_id"],
                        as_of_time=(target_dt + timedelta(hours=4)).isoformat(),
                    )
        return pipeline, pid, tid, fid, geom

    # Case 1: Mixed cohort where 1st cycle is unverified on issuance -> scoring-time crop_identity_verified=True MUST NOT promote it!
    p1, pid1, tid1, fid1, g1 = _seed_cohort(
        "no_promote",
        lambda cyc, iss_dt, _tgt: {
            "crop": "citrus",
            "crop_identity_verified": False if cyc < 6 else True,
            "crop_confirmed_at": iss_dt.isoformat(),
            "crop_season_id": "citrus_cycle_2025" if cyc < 6 else "citrus_cycle_2026",
        },
    )
    q1 = p1.evaluate_continuous_qualification(
        plot_id=pid1, tenant_id=tid1, farm_id=fid1, geometry_hash=g1, crop_identity_verified=True
    )
    assert q1["per_issuance_bitemporal_chronology_enforced"] is True
    assert q1["verified_crop_seasons_evaluated"] == ["citrus_cycle_2026"]
    assert q1["distinct_verified_crop_seasons_evaluated"] == 1
    assert q1["crop_identity_verified"] is False
    assert q1["qualification_passed"] is False
    assert any(k.startswith("unverified_crop_") for k in q1["by_crop_season_channel_horizon"])

    # Case 2: Missing crop_confirmed_at -> fails affirmative cc_utc check, falls into unverified_crop_*
    p2, pid2, tid2, fid2, g2 = _seed_cohort(
        "no_cc",
        lambda cyc, _iss_dt, _tgt: {
            "crop": "citrus",
            "crop_identity_verified": True,
            "crop_season_id": "citrus_cycle_2025" if cyc < 6 else "citrus_cycle_2026",
        },
    )
    q2 = p2.evaluate_continuous_qualification(
        plot_id=pid2, tenant_id=tid2, farm_id=fid2, geometry_hash=g2, crop_identity_verified=True
    )
    assert q2["verified_crop_seasons_evaluated"] == []
    assert q2["qualification_passed"] is False

    # Case 3: authoritative_crop_cycles bounds check + scoring-time crop_identity_verified=False denial
    p3, pid3, tid3, fid3, g3 = _seed_cohort(
        "bounds",
        lambda cyc, iss_dt, _tgt: {
            "crop": "citrus",
            "crop_identity_verified": True,
            "crop_confirmed_at": iss_dt.isoformat(),
            "crop_season_id": "citrus_cycle_2025" if cyc < 6 else "citrus_cycle_2026",
        },
    )
    # 2025 cycle observations span Jan..Apr 2025; restrict 2025 cycle end to 2025-02-01 so later 2025 scores fall out of bounds,
    # while keeping 2026 cycle covering Apr..Aug 2025.
    auth_cycles = [
        {"crop_season_id": "citrus_cycle_2025", "crop_cycle_start": "2025-01-01", "crop_cycle_end": "2025-02-01"},
        {"crop_season_id": "citrus_cycle_2026", "crop_cycle_start": "2025-04-01", "crop_cycle_end": "2025-12-31"},
    ]
    q3_bounded = p3.evaluate_continuous_qualification(
        plot_id=pid3, tenant_id=tid3, farm_id=fid3, geometry_hash=g3, authoritative_crop_cycles=auth_cycles
    )
    assert set(q3_bounded["verified_crop_seasons_evaluated"]) == {"citrus_cycle_2025", "citrus_cycle_2026"}
    assert any(k.startswith("unverified_crop_") for k in q3_bounded["by_crop_season_channel_horizon"])

    # Tightening citrus_cycle_2025 to future dates excludes all 2025 scores -> fails seasonal diversity!
    q3_bad_bounds = p3.evaluate_continuous_qualification(
        plot_id=pid3,
        tenant_id=tid3,
        farm_id=fid3,
        geometry_hash=g3,
        authoritative_crop_cycles=[
            {"crop_season_id": "citrus_cycle_2025", "crop_cycle_start": "2026-01-01", "crop_cycle_end": "2026-03-01"},
            {"crop_season_id": "citrus_cycle_2026", "crop_cycle_start": "2025-04-01", "crop_cycle_end": "2025-12-31"},
        ],
    )
    assert q3_bad_bounds["verified_crop_seasons_evaluated"] == ["citrus_cycle_2026"]
    assert q3_bad_bounds["qualification_passed"] is False

    # Passing crop_identity_verified=False restricts/denies even verified issuances
    q3_denied = p3.evaluate_continuous_qualification(
        plot_id=pid3, tenant_id=tid3, farm_id=fid3, geometry_hash=g3, crop_identity_verified=False
    )
    assert q3_denied["crop_identity_verified"] is False
    assert q3_denied["verified_crop_seasons_evaluated"] == []
    assert q3_denied["qualification_passed"] is False


def test_v43_p2_01_append_only_immutable_event_history_migration_and_chain_verification(tmp_path: Path):
    """V43-P2-01: Strictly append-only event_hypothesis_revisions, safe migration, idempotent retry, conflict error & chain verification."""
    import sqlite3

    from services.agribrain.layer05_asmae.history.autonomous_scheduler import (
        AutonomousLifecycleScheduler,
        EventHistoryImmutabilityError,
        compute_plot_scope_hash,
    )

    state_dir = tmp_path / "sched_p201"
    db_path = state_dir / "autonomous_scheduler_state.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Pre-seed legacy pre-V4.4 schema lacking revision_sha256, prev_revision_sha256, knowledge_cutoff_at
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE event_hypothesis_revisions (
                scope_hash TEXT NOT NULL,
                event_key TEXT NOT NULL,
                cycle_id TEXT NOT NULL,
                as_of_cutoff TEXT NOT NULL,
                event_type TEXT,
                epistemic_classification TEXT,
                prior_top_hypothesis TEXT,
                revised_top_hypothesis TEXT,
                prior_confidence REAL,
                revised_confidence REAL,
                rewrites_historical_knowledge INTEGER NOT NULL DEFAULT 0,
                recorded_at TEXT NOT NULL,
                revision_json TEXT NOT NULL,
                PRIMARY KEY (scope_hash, event_key, cycle_id)
            );
            """
        )
        conn.commit()

    sched = AutonomousLifecycleScheduler(state_dir, lock_ttl_seconds=30.0)
    scope_hash = compute_plot_scope_hash("t_p201", "f_p201", "p_p201", "sha256:" + "e" * 64)

    with sqlite3.connect(str(db_path)) as conn:
        migrated_cols = {r[1] for r in conn.execute("PRAGMA table_info(event_hypothesis_revisions);").fetchall()}
        assert {"revision_sha256", "prev_revision_sha256", "knowledge_cutoff_at"}.issubset(migrated_cols)

    def _report(as_of_iso: str, k_iso: str, conf: float) -> dict:
        return {
            "knowledge_cutoff_K": k_iso,
            "structured_event_lifecycles": [
                {
                    "event_id": "ev_imm_01",
                    "event_type": "irrigation_pulse",
                    "event_category": "management_signal",
                    "stage_1_physical_change": {"timestamp": "2026-07-01T08:00:00+00:00"},
                    "stage_2_competing_hypotheses": [
                        {"rank": 1, "hypothesis": "irrigation_event", "prior_plausibility": 0.50}
                    ],
                    "stage_5_hypothesis_revision": {
                        "as_of_cutoff": as_of_iso,
                        "knowledge_cutoff_at": k_iso,
                        "rewrites_historical_knowledge": False,
                        "revised_hypotheses": [
                            {"rank": 1, "hypothesis": "irrigation_event", "revised_plausibility": conf}
                        ],
                    },
                    "stage_6_transferable_learning_signals": {
                        "event_id": "ev_imm_01",
                        "event_type": "irrigation_pulse",
                        "event_category": "management_signal",
                        "as_of_cutoff": as_of_iso,
                        "top_hypothesis": "irrigation_event",
                        "revised_confidence": conf,
                    },
                }
            ],
        }

    t1 = datetime(2026, 7, 5, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 7, 10, 10, 0, tzinfo=timezone.utc)

    # 2. First append links from genesis "0"*64
    r1 = sched.record_event_hypothesis_revisions(
        scope_hash=scope_hash,
        cycle_id="cyc_001",
        intervention_report=_report("2026-07-05T10:00:00+00:00", "2026-07-05T10:00:00+00:00", 0.55),
        now_utc=t1,
    )
    assert r1["revisions_recorded"] == 1
    assert r1["idempotent_skipped"] == 0

    # 3. Identical retry with a different wall-clock now_utc -> idempotent skip, recorded_at unchanged!
    r1_retry = sched.record_event_hypothesis_revisions(
        scope_hash=scope_hash,
        cycle_id="cyc_001",
        intervention_report=_report("2026-07-05T10:00:00+00:00", "2026-07-05T10:00:00+00:00", 0.55),
        now_utc=t1 + timedelta(minutes=15),
    )
    assert r1_retry["revisions_recorded"] == 0
    assert r1_retry["idempotent_skipped"] == 1
    hist1 = sched.get_event_hypothesis_history(scope_hash)
    assert len(hist1) == 1
    assert hist1[0]["recorded_at"] == t1.isoformat()
    assert hist1[0]["prev_revision_sha256"] == "0" * 64

    # 4. Conflicting overwrite on same (scope_hash, event_key, cycle_id) -> raises EventHistoryImmutabilityError!
    with pytest.raises(EventHistoryImmutabilityError):
        sched.record_event_hypothesis_revisions(
            scope_hash=scope_hash,
            cycle_id="cyc_001",
            intervention_report=_report("2026-07-05T10:00:00+00:00", "2026-07-05T10:00:00+00:00", 0.99),
            now_utc=t1 + timedelta(minutes=20),
        )

    # 5. Append cycle 2 revision -> links prev_revision_sha256 to cycle 1 revision_sha256
    r2 = sched.record_event_hypothesis_revisions(
        scope_hash=scope_hash,
        cycle_id="cyc_002",
        intervention_report=_report("2026-07-10T10:00:00+00:00", "2026-07-10T10:00:00+00:00", 0.82),
        now_utc=t2,
    )
    assert r2["revisions_recorded"] == 1

    hist_early = sched.get_event_hypothesis_history(
        scope_hash, as_of_knowledge_cutoff="2026-07-06T00:00:00+00:00"
    )
    assert [h["cycle_id"] for h in hist_early] == ["cyc_001"]

    hist_all = sched.get_event_hypothesis_history(scope_hash)
    assert [h["cycle_id"] for h in hist_all] == ["cyc_001", "cyc_002"]
    assert hist_all[1]["prev_revision_sha256"] == hist_all[0]["revision_sha256"]

    chain_ok = sched.verify_event_history_chain(scope_hash)
    assert chain_ok["chain_valid"] is True
    assert chain_ok["revision_count"] == 2
    assert chain_ok["errors"] == []

    # 6. Direct SQLite tamper is caught by verify_event_history_chain!
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "UPDATE event_hypothesis_revisions SET revised_confidence = 0.12 WHERE scope_hash = ? AND cycle_id = ?",
            (scope_hash, "cyc_001"),
        )
        conn.commit()
    chain_bad = sched.verify_event_history_chain(scope_hash)
    assert chain_bad["chain_valid"] is False
    assert len(chain_bad["errors"]) >= 1


def test_v44b_canonical_crop_interval_record_id_flows_through_actual_issuance_writer_to_two_season_gate(
    tmp_path: Path,
):
    """V44-B: CropIntervalRecord.record_id flows through load_canonical_plot_domain_context & CanonicalForecastIssuanceService into 2-season qualification."""
    from unittest.mock import patch

    import numpy as np

    from services.agribrain.geometry_contract import compute_geometry_hash
    from services.agribrain.layer0.archive.raster_store import RasterStore
    from services.agribrain.layer05_asmae.history.prospective_scoring_pipeline import (
        CanonicalForecastIssuanceService,
        ProspectiveObservationScoringPipeline,
        load_canonical_plot_domain_context,
    )
    from services.agribrain.layer05_asmae.history.world_model_contracts import (
        CropIntervalRecord,
        canonical_domain_cache_path,
    )

    # 1. Verify CropIntervalRecord canonical properties & binding helper directly
    rec_2025 = CropIntervalRecord(
        record_id="crop_cycle_wheat_2025",
        crop_code="wheat",
        variety="durum",
        status="ACTIVE",
        valid_from="2025-01-01T00:00:00+00:00",
        valid_to="2025-06-30T23:59:59+00:00",
        known_from="2025-01-02T00:00:00+00:00",
        source="crop_cycle",
        verified=True,
        confirmed=True,
        authority="CONFIRMED_AGRONOMIST",
        registry_recognized=True,
        declared_at="2025-01-02T00:00:00+00:00",
        confirmation_source="agronomist_confirmed",
    )
    assert rec_2025.canonical_crop_cycle_id == "crop_cycle_wheat_2025"
    assert rec_2025.canonical_confirmed_at == "2025-01-02T00:00:00+00:00"
    binding_2025 = rec_2025.to_canonical_issuance_binding()
    assert binding_2025["record_id"] == "crop_cycle_wheat_2025"
    assert binding_2025["crop_cycle_id"] == "crop_cycle_wheat_2025"
    assert binding_2025["crop_season_id"] == "crop_cycle_wheat_2025"
    assert binding_2025["crop_identity_verified"] is True
    assert binding_2025["crop_confirmed_at"] == "2025-01-02T00:00:00+00:00"
    assert binding_2025["crop_cycle_start"] == "2025-01-01T00:00:00+00:00"
    assert binding_2025["crop_cycle_end"] == "2025-06-30T23:59:59+00:00"

    # 2. Seed scoped domain cache + weather + scenes on disk across 2 distinct verified crop cycles
    poly = {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[2.655, 36.507], [2.660, 36.507], [2.660, 36.512], [2.655, 36.512], [2.655, 36.507]]],
        },
    }
    gh = compute_geometry_hash(poly)
    tid, fid, pid = "t_v44b", "f_v44b", "p_v44b"
    artifacts_dir = tmp_path / "artifacts_v44b"

    dom_cache_path = canonical_domain_cache_path(
        artifacts_dir, tenant_id=tid, farm_id=fid, plot_id=pid, geometry_hash=gh,
    )
    dom_cache_path.parent.mkdir(parents=True, exist_ok=True)
    dom_cache_payload = {
        "tenant_id": tid,
        "farm_id": fid,
        "plot_id": pid,
        "geometry_hash": gh,
        "tenant_verified_at": "2025-01-01T00:00:00+00:00",
        "plot_doc": {
            "_id": pid,
            "tenantId": tid,
            "farmId": fid,
            "geoJson": poly,
            "soilType": "loam",
        },
        "farm_doc": {"_id": fid, "tenantId": tid, "userId": tid},
        "soil_analyses": [
            {
                "_id": "soil_v44b_01",
                "texture": "loam",
                "validFrom": "2025-01-01T00:00:00+00:00",
                "knownFrom": "2025-01-01T00:00:00+00:00",
            }
        ],
        "crop_cycles": [
            {
                "_id": "crop_cycle_wheat_2025",
                "cropCode": "wheat",
                "variety": "durum",
                "status": "ACTIVE",
                "plantDate": "2025-01-01T00:00:00+00:00",
                "harvestDate": "2025-04-30T23:59:59+00:00",
                "declaredCropAt": "2025-01-02T00:00:00+00:00",
                "createdAt": "2025-01-02T00:00:00+00:00",
                "confirmedAt": "2025-01-02T00:00:00+00:00",
                "confirmed": True,
                "verified": True,
                "confirmationSource": "agronomist_confirmed",
                "authority": "CONFIRMED_AGRONOMIST",
            },
            {
                "_id": "crop_cycle_wheat_2026",
                "cropCode": "wheat",
                "variety": "bread",
                "status": "ACTIVE",
                "plantDate": "2025-05-05T00:00:00+00:00",
                "harvestDate": "2025-12-31T23:59:59+00:00",
                "declaredCropAt": "2025-05-06T00:00:00+00:00",
                "createdAt": "2025-05-06T00:00:00+00:00",
                "confirmedAt": "2025-05-06T00:00:00+00:00",
                "confirmed": True,
                "verified": True,
                "confirmationSource": "agronomist_confirmed",
                "authority": "CONFIRMED_AGRONOMIST",
            },
        ],
        "confirmed_crop_labels": [],
        "crop_tasks": [],
        "crop_observations": [],
    }
    dom_cache_path.write_text(json.dumps(dom_cache_payload), encoding="utf-8")

    # Weather cache covering Jan..Dec 2025
    wx = {}
    start_wx = datetime(2025, 1, 1, tzinfo=timezone.utc)
    for d_off in range(360):
        d = (start_wx + timedelta(days=d_off)).date()
        wx[d.isoformat()] = {
            "temp_max": 23.0,
            "temp_min": 11.0,
            "precipitation": 0.0,
            "et0": 3.0,
            "available_at": (d + timedelta(days=1)).isoformat() + "T00:00:00+00:00",
        }
    wx_dir = artifacts_dir / "archive_pilot_reports" / tid / fid / pid
    wx_dir.mkdir(parents=True, exist_ok=True)
    (wx_dir / "historical_weather_cache.json").write_text(
        json.dumps({"tenant_id": tid, "farm_id": fid, "plot_id": pid, "geometry_hash": gh, "daily_weather": wx}),
        encoding="utf-8",
    )

    # Verify load_canonical_plot_domain_context resolves record_id & cycle bounds cleanly
    ctx_2025 = load_canonical_plot_domain_context(
        artifacts_dir,
        tenant_id=tid,
        farm_id=fid,
        plot_id=pid,
        geometry_hash=gh,
        as_of_dt=datetime(2025, 3, 1, 12, 0, tzinfo=timezone.utc),
    )
    assert ctx_2025["crop_identity_verified"] is True
    assert ctx_2025["crop_cycle_id"] == "crop_cycle_wheat_2025"
    assert ctx_2025["crop_season_id"] == "crop_cycle_wheat_2025"
    assert ctx_2025["crop_confirmed_at"] == "2025-01-02T00:00:00+00:00"
    assert ctx_2025["crop_cycle_start"] == "2025-01-01T00:00:00+00:00"
    assert ctx_2025["crop_cycle_end"] == "2025-04-30T23:59:59+00:00"
    assert ctx_2025["crop_context"]["record_id"] == "crop_cycle_wheat_2025"
    assert ctx_2025["crop_context"]["crop_cycle_id"] == "crop_cycle_wheat_2025"
    assert ctx_2025["crop_context"]["crop_season_id"] == "crop_cycle_wheat_2025"

    # 3. Issue 12 cycles through the ACTUAL CanonicalForecastIssuanceService writer across both crop cycles
    class _LocalStore:
        def __init__(self, base: Path) -> None:
            self.base_dir = str(base)
            base.mkdir(parents=True, exist_ok=True)
            self.raster_store = RasterStore()

    store = _LocalStore(artifacts_dir / "scenes" / pid)
    h, w = 8, 8
    dx = (2.660 - 2.655) / w
    dy = (36.512 - 36.507) / h
    sdir0 = Path(store.base_dir) / "S2_SEED_00"
    sdir0.mkdir(parents=True, exist_ok=True)
    store.raster_store.save_band(str(sdir0 / "B04.npz"), np.full((h, w), 0.08, dtype=np.float32))
    store.raster_store.save_band(str(sdir0 / "B08.npz"), np.full((h, w), 0.34, dtype=np.float32))
    store.raster_store.save_band(str(sdir0 / "SCL.npz"), np.full((h, w), 4, dtype=np.int16))
    (sdir0 / "metadata.json").write_text(
        json.dumps({
            "scene_id": "S2_SEED_00",
            "sensor": "sentinel2",
            "acquisition_datetime": "2025-01-10T10:30:00+00:00",
            "crs": "EPSG:4326",
            "transform": [2.655, dx, 0.0, 36.512, 0.0, -dy],
            "width": w,
            "height": h,
        }),
        encoding="utf-8",
    )

    wl = CanonicalWorldlineService(root=artifacts_dir / "wl", require_durable_anchor=False)
    _commit_obs_event(
        wl,
        plot_id=pid,
        tenant_id=tid,
        geometry_hash=gh,
        scene_id="S2_SEED_00",
        source="sentinel2",
        acquired_at="2025-01-10T10:30:00+00:00",
        committed_at="2025-01-10T12:00:00+00:00",
        metrics={"ndvi_mean": 0.62},
    )
    ledger = ProspectiveForecastLedger(
        artifacts_dir / "prospective_forecast_ledger",
        require_worldline_proof=True,
        enforce_server_issuance_clock=True,
    )
    real_recon = HistoricalStateReconstructor(
        worldline=wl, checkpoint_root=artifacts_dir / "cp", scene_store=store, n_ensemble=4,
    )

    # Wrap query_as_of to keep real crop_context_as_of / reconstruction metadata while supplying deterministic calibrated NDVI channel for the 2-season skill/coverage gate
    class _CalibratedForecastRecon:
        def __init__(self, inner: HistoricalStateReconstructor) -> None:
            self._inner = inner
            self.scene_store = inner.scene_store
            self.call_idx = 0

        def reconstruct(self, **kwargs):
            return self._inner.reconstruct(**kwargs)

        def query_as_of(self, **kwargs):
            if self.call_idx == 0:
                out = self._inner.query_as_of(**kwargs)
            else:
                k_iso = str(kwargs["knowledge_cutoff_K"])
                k_dt = datetime.fromisoformat(k_iso)
                horizons = kwargs.get("forecast_horizons_days") or (7, 14)
                out = {
                    "knowledge_cutoff_K": k_iso,
                    "model_version": "asmae_v44b",
                    "calibration_version": "cal_v44b",
                    "input_manifest_hash": "m" * 64,
                    "observation_lineage_hash": "o" * 64,
                    "crop_chronology_hash": "c" * 64,
                    "weather_lineage_hash": "w" * 64,
                    "specialist_config_hash": "s" * 64,
                    "state_means": {"vigor": 0.6},
                    "state_stds": {"vigor": 0.05},
                    "channel_calibration": {},
                    "cross_layer_pre_priors": {},
                    "crop_context_as_of": {
                        "crop": "wheat",
                        "crop_identity_verified": True,
                    },
                    "causal_forecasts": [
                        {
                            "horizon_days": int(h_d),
                            "target_valid_time": (k_dt + timedelta(days=int(h_d))).isoformat(),
                            "weather_forecast": {},
                            "bma_weights": {"asmae_causal_calibrated": 1.0},
                            "predicted_channels": {},
                        }
                        for h_d in horizons
                    ],
                }
            cyc_num = self.call_idx
            self.call_idx += 1
            iss_dt = datetime.fromisoformat(str(out["knowledge_cutoff_K"]))
            for fc in out.get("causal_forecasts") or []:
                fc["predicted_channels"] = {
                    "ndvi": {
                        "mean": 0.61 if cyc_num < 10 else 0.68,
                        "raw_mean": 0.60,
                        "bma_mean": 0.61,
                        "sigma": 0.05,
                        "raw_sigma": 0.06,
                        "bma_sigma": 0.05,
                        "y_pers": 0.50,
                        "y_pers_observed_at": (iss_dt - timedelta(days=2)).isoformat(),
                        "y_clim": 0.54,
                    }
                }
            return out

    wrapped_recon = _CalibratedForecastRecon(real_recon)
    svc = CanonicalForecastIssuanceService(
        artifacts_dir=artifacts_dir, worldline=wl, ledger=ledger, reconstructor=wrapped_recon, scene_store=store,
    )
    pipeline = ProspectiveObservationScoringPipeline(
        worldline=wl, ledger=ledger, scene_store=store, reconstructor=wrapped_recon, artifacts_dir=artifacts_dir,
    )

    # Cycle dates: 6 cycles in crop_cycle_wheat_2025 (Jan..Mar), 6 cycles in crop_cycle_wheat_2026 (May..Aug)
    cycle_dates = [
        datetime(2025, 1, 15, 12, 0, tzinfo=timezone.utc) + timedelta(days=i * 15) for i in range(6)
    ] + [
        datetime(2025, 5, 15, 12, 0, tzinfo=timezone.utc) + timedelta(days=i * 15) for i in range(6)
    ]

    for cyc_i, iss_dt in enumerate(cycle_dates):
        iss_out = svc.issue_canonical_prospective_forecasts(
            tenant_id=tid,
            farm_id=fid,
            plot_id=pid,
            geometry_hash=gh,
            forecast_horizons_days=(7, 14),
            server_now_override=iss_dt,
            skip_reconstruct_if_fresh=(cyc_i > 0),
            forecast_id_prefix="v44b",
        )
        assert len(iss_out["issued_forecast_ids"]) == 2
        for h_days in (7, 14):
            target_dt = iss_dt + timedelta(days=h_days)
            ev = _commit_obs_event(
                wl,
                plot_id=pid,
                tenant_id=tid,
                geometry_hash=gh,
                scene_id=f"S2_V44B_{cyc_i}_{h_days}",
                source="sentinel2",
                acquired_at=target_dt.isoformat(),
                committed_at=(target_dt + timedelta(hours=3)).isoformat(),
                metrics={"ndvi_mean": 0.62},
            )
            with patch("services.agribrain.layer05_asmae.history.prospective_scoring_pipeline.datetime") as mdt:
                mdt.now.return_value = target_dt + timedelta(hours=4)
                mdt.side_effect = lambda *a, **k: datetime(*a, **k)
                pipeline.ingest_and_score_observation(
                    plot_id=pid,
                    tenant_id=tid,
                    farm_id=fid,
                    geometry_hash=gh,
                    observation_event_id=ev["event_id"],
                    as_of_time=(target_dt + timedelta(hours=4)).isoformat(),
                )

    scope = ledger._resolve_scope(plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh)
    stored_iss = ledger._verify_chain_unlocked(scope)["issuances"]
    assert len(stored_iss) == 24
    for idx_i, iss_rec in enumerate(stored_iss):
        cp = iss_rec["crop_posterior"]
        expected_id = "crop_cycle_wheat_2025" if idx_i < 12 else "crop_cycle_wheat_2026"
        assert cp["crop_cycle_id"] == expected_id
        assert cp["crop_season_id"] == expected_id
        assert cp["crop_identity_verified"] is True
        assert cp["crop_confirmed_at"] <= iss_rec["knowledge_cutoff_time"]
        assert cp["crop_cycle_start"]
        assert cp["crop_cycle_end"]

    qual = pipeline.evaluate_continuous_qualification(
        plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh,
    )
    assert qual["qualification_passed"] is True, qual
    assert set(qual["verified_crop_seasons_evaluated"]) == {"crop_cycle_wheat_2025", "crop_cycle_wheat_2026"}
    assert qual["distinct_verified_crop_seasons_evaluated"] == 2
    assert qual["crop_identity_verified"] is True

    # 4. Negative check: an issuance whose frozen crop_confirmed_at > iss_knowledge_cutoff MUST be rejected!
    wl_neg = CanonicalWorldlineService(root=tmp_path / "wl_v44b_neg", require_durable_anchor=False)
    ledger_neg = ProspectiveForecastLedger(tmp_path / "ledger_v44b_neg", require_worldline_proof=True)
    pipe_neg = ProspectiveObservationScoringPipeline(worldline=wl_neg, ledger=ledger_neg)
    iss_neg_dt = datetime(2025, 2, 1, 12, 0, tzinfo=timezone.utc)
    tgt_neg_dt = iss_neg_dt + timedelta(days=7)
    kw_neg = _make_base_issuance_kwargs(
        forecast_id="fc_neg_post_iss_cc",
        plot_id="p_neg",
        tenant_id="t_neg",
        geometry_hash="g_neg",
        issued_at=iss_neg_dt.isoformat(),
        target_valid_time=tgt_neg_dt.isoformat(),
        horizon_days=7,
    )
    kw_neg["farm_id"] = "f_neg"
    kw_neg["crop_posterior"] = {
        "crop": "wheat",
        "crop_identity_verified": True,
        "crop_cycle_id": "crop_cycle_wheat_2025",
        "crop_season_id": "crop_cycle_wheat_2025",
        "crop_confirmed_at": (iss_neg_dt + timedelta(days=5)).isoformat(),
    }
    ledger_neg.record_forecast_issuance(**kw_neg, server_now_override=iss_neg_dt)
    ev_neg = _commit_obs_event(
        wl_neg,
        plot_id="p_neg",
        tenant_id="t_neg",
        geometry_hash="g_neg",
        scene_id="S2_NEG_01",
        source="sentinel2",
        acquired_at=tgt_neg_dt.isoformat(),
        committed_at=(tgt_neg_dt + timedelta(hours=3)).isoformat(),
        metrics={"ndvi_mean": 0.62},
    )
    with patch("services.agribrain.layer05_asmae.history.prospective_scoring_pipeline.datetime") as mdt:
        mdt.now.return_value = tgt_neg_dt + timedelta(hours=4)
        mdt.side_effect = lambda *a, **k: datetime(*a, **k)
        pipe_neg.ingest_and_score_observation(
            plot_id="p_neg", tenant_id="t_neg", farm_id="f_neg", geometry_hash="g_neg",
            observation_event_id=ev_neg["event_id"], as_of_time=(tgt_neg_dt + timedelta(hours=4)).isoformat(),
        )
    q_neg = pipe_neg.evaluate_continuous_qualification(
        plot_id="p_neg", tenant_id="t_neg", farm_id="f_neg", geometry_hash="g_neg",
    )
    assert q_neg["verified_crop_seasons_evaluated"] == []
    assert q_neg["crop_confirmed_after_as_of_cutoff"] is True
    assert q_neg["crop_identity_verified"] is False


def test_v44d_paused_worker_blocked_at_durable_write_boundary_after_takeover(tmp_path: Path):
    """V44-D: Paused Worker A (gen=1) is blocked inside BEGIN IMMEDIATE on both issuance and reconciliation after Worker B advances watermark (gen=2)."""
    import sqlite3

    from services.agribrain.layer05_asmae.history.autonomous_scheduler import (
        AutonomousLifecycleScheduler,
    )

    wl = CanonicalWorldlineService(root=tmp_path / "wl_v44d", require_durable_anchor=False)
    ledger = ProspectiveForecastLedger(tmp_path / "ledger_v44d", require_worldline_proof=True)
    sched = AutonomousLifecycleScheduler(tmp_path / "sched_v44d", lock_ttl_seconds=10.0)

    tid, fid, pid, gh = "t_v44d", "f_v44d", "p_v44d", "g_v44d"
    iss_dt = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    tgt_dt = iss_dt + timedelta(days=7)

    # Seed one initial issuance and one future observation so Worker A has work for BOTH issuance & reconciliation
    kw_seed = _make_base_issuance_kwargs(
        forecast_id="fc_seed_01",
        plot_id=pid,
        tenant_id=tid,
        geometry_hash=gh,
        issued_at=iss_dt.isoformat(),
        target_valid_time=tgt_dt.isoformat(),
        horizon_days=7,
    )
    kw_seed["farm_id"] = fid
    ledger.record_forecast_issuance(**kw_seed, server_now_override=iss_dt)

    _commit_obs_event(
        wl,
        plot_id=pid,
        tenant_id=tid,
        geometry_hash=gh,
        scene_id="S2_V44D_01",
        source="sentinel2",
        acquired_at=tgt_dt.isoformat(),
        committed_at=(tgt_dt + timedelta(hours=3)).isoformat(),
        metrics={"ndvi_mean": 0.62},
    )

    scope = ledger._resolve_scope(plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh)
    anchor_bytes_before = scope.anchor_path.read_bytes()
    iss_jsonl_before = ledger._issuance_path(scope).read_bytes()

    t0 = datetime(2026, 6, 9, 12, 0, tzinfo=timezone.utc)
    # 1. Worker A acquires lease (gen=1) and passes its own lease check BEFORE pausing
    with sched.acquire_plot_lock(tid, fid, pid, gh, lock_ttl_seconds=10.0, now_utc=t0, ledger=ledger) as lease_a:
        assert lease_a.fencing_generation == 1
        assert lease_a.assert_lease_valid(now_utc=t0 + timedelta(seconds=1)) == 1
        # Simulate Worker A passing its pre-pause guard & holding gen=1 while pausing

        # 2. Lease expires; Worker B takes over (gen=2) and advances ledger watermark inside acquire_plot_lock
        with sched.acquire_plot_lock(
            tid, fid, pid, gh, lock_ttl_seconds=30.0, now_utc=t0 + timedelta(seconds=20), ledger=ledger,
        ) as lease_b:
            assert lease_b.fencing_generation == 2
            with sqlite3.connect(str(ledger._sqlite_path(scope))) as conn:
                wm_row = conn.execute("SELECT min_generation FROM scope_fencing_watermarks").fetchone()
                assert wm_row is not None and int(wm_row[0]) == 2

            # 3. Worker A wakes up from pause and attempts issuance AND reconciliation with stale gen=1
            iss_a_dt = tgt_dt + timedelta(hours=4)
            kw_worker_a = _make_base_issuance_kwargs(
                forecast_id="fc_worker_a_stale",
                plot_id=pid,
                tenant_id=tid,
                geometry_hash=gh,
                issued_at=iss_a_dt.isoformat(),
                target_valid_time=(iss_a_dt + timedelta(days=7)).isoformat(),
                horizon_days=7,
            )
            kw_worker_a["farm_id"] = fid

            with pytest.raises(ProspectiveLedgerError, match="stale_fencing_generation_blocked_at_write_boundary"):
                ledger.record_forecast_issuance(
                    **kw_worker_a,
                    server_now_override=iss_a_dt,
                    fencing_generation=lease_a.fencing_generation,
                )

            with pytest.raises(ProspectiveLedgerError, match="stale_fencing_generation_blocked_at_write_boundary"):
                ledger.reconcile_with_worldline(
                    plot_id=pid,
                    tenant_id=tid,
                    farm_id=fid,
                    geometry_hash=gh,
                    worldline=wl,
                    as_of_time=(tgt_dt + timedelta(hours=6)).isoformat(),
                    fencing_generation=lease_a.fencing_generation,
                )

            # Even a stale cached guard returning 1 without raising MUST still be blocked at SQLite BEGIN IMMEDIATE!
            with pytest.raises(ProspectiveLedgerError, match="stale_fencing_generation_blocked_at_write_boundary"):
                ledger.record_forecast_issuance(
                    **kw_worker_a,
                    server_now_override=iss_a_dt,
                    fencing_guard=lambda: 1,
                )

            # Assert ZERO Worker-A rows in SQLite or JSONL or anchor
            assert ledger._issuance_path(scope).read_bytes() == iss_jsonl_before
            scores_jsonl = ledger._scores_path(scope)
            assert (not scores_jsonl.exists()) or scores_jsonl.stat().st_size == 0
            assert not ledger._reconciliation_state_path(scope).exists()
            assert scope.anchor_path.read_bytes() == anchor_bytes_before
            with sqlite3.connect(str(ledger._sqlite_path(scope))) as conn:
                assert conn.execute("SELECT COUNT(*) FROM issuances").fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM issuances WHERE forecast_id = 'fc_worker_a_stale'").fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM reconciliation_state").fetchone()[0] == 0

            # 4. Worker B (gen=2) commits cleanly!
            rec_b = ledger.reconcile_with_worldline(
                plot_id=pid,
                tenant_id=tid,
                farm_id=fid,
                geometry_hash=gh,
                worldline=wl,
                as_of_time=(tgt_dt + timedelta(hours=6)).isoformat(),
                fencing_guard=lambda: lease_b.assert_lease_valid(now_utc=t0 + timedelta(seconds=21)),
            )
            assert rec_b["scored_now_count"] == 1
            assert rec_b["scored_receipts"][0]["fencing_generation"] == 2
            assert ledger.verify_chain_integrity(plot_id=pid, tenant_id=tid, farm_id=fid, geometry_hash=gh)["chain_valid"] is True


def test_v44e_100_cycles_linear_event_storage_and_same_day_collision_preservation(tmp_path: Path):
    """V44-E: 100 repeated cycles on two same-day same-type events maintain O(1) row sizes, linear DB growth, and valid SHA-256 chains."""
    import sqlite3

    from services.agribrain.layer05_asmae.history.autonomous_scheduler import (
        AutonomousLifecycleScheduler,
        compute_plot_scope_hash,
    )
    from services.agribrain.layer05_asmae.history.intervention_intelligence import (
        CausalInterventionEvaluator,
    )

    state_dir = tmp_path / "sched_v44e"
    sched = AutonomousLifecycleScheduler(state_dir, lock_ttl_seconds=30.0)
    evaluator = CausalInterventionEvaluator()

    tid, fid, pid, gh = "t_v44e", "f_v44e", "p_v44e", "sha256:" + "d" * 64
    scope_hash = compute_plot_scope_hash(tid, fid, pid, gh)

    # Dry weather so both same-day irrigation events evaluate cleanly
    weather = {}
    start_w = datetime(2026, 5, 1, tzinfo=timezone.utc)
    for d_off in range(45):
        d = (start_w + timedelta(days=d_off)).date()
        weather[d.isoformat()] = {
            "temp_max": 29.0,
            "temp_min": 15.0,
            "precipitation": 0.0,
            "et0": 4.0,
            "available_at": (d + timedelta(days=1)).isoformat() + "T00:00:00+00:00",
        }

    trajectory = [
        {
            "scene_id": "S2_V44E_00",
            "source": "sentinel2",
            "acquisition_time": "2026-05-05T10:00:00+00:00",
            "committed_at": "2026-05-05T12:00:00+00:00",
            "obs_channels": {"ndvi": 0.50, "ndmi": 0.12},
            "posterior_state_means": {"vigor": 0.50, "root_zone_water": 0.25, "canopy_water": 0.26},
        },
        {
            "scene_id": "S2_V44E_01",
            "source": "sentinel2",
            "acquisition_time": "2026-05-09T10:00:00+00:00",
            "committed_at": "2026-05-09T12:00:00+00:00",
            "obs_channels": {"ndvi": 0.49, "ndmi": 0.11},
            "posterior_state_means": {"vigor": 0.49, "root_zone_water": 0.24, "canopy_water": 0.25},
        },
        {
            "scene_id": "S2_V44E_02",
            "source": "sentinel2",
            "acquisition_time": "2026-05-17T10:00:00+00:00",
            "committed_at": "2026-05-17T12:00:00+00:00",
            "obs_channels": {"ndvi": 0.57, "ndmi": 0.21},
            "posterior_state_means": {"vigor": 0.58, "root_zone_water": 0.33, "canopy_water": 0.37},
        },
    ]

    # Two distinct same-day same-type events on 2026-05-10 (08:00Z morning vs 18:00Z evening)
    same_day_mgmt = [
        {
            "event_id": "irr_20260510_am",
            "type": "irrigation",
            "status": "applied",
            "timestamp": "2026-05-10T08:00:00+00:00",
            "known_from": "2026-05-10T08:30:00+00:00",
            "amount_mm": 15.0,
            "source_observation_ids": ["obs_am_01"],
            "spatial_support_signature": "zone_north",
        },
        {
            "event_id": "irr_20260510_pm",
            "type": "irrigation",
            "status": "applied",
            "timestamp": "2026-05-10T18:00:00+00:00",
            "known_from": "2026-05-10T18:30:00+00:00",
            "amount_mm": 15.0,
            "source_observation_ids": ["obs_pm_01"],
            "spatial_support_signature": "zone_south",
        },
    ]

    seen_keys_per_cycle: List[Tuple[str, str]] = []
    db_sizes_checkpoints: Dict[int, int] = {}
    base_cutoff = datetime(2026, 5, 20, 0, 0, tzinfo=timezone.utc)

    for cyc in range(1, 101):
        prior_hist = sched.get_event_hypothesis_history(scope_hash, limit=5000)
        cutoff_dt = base_cutoff + timedelta(hours=cyc)
        report = evaluator.evaluate_interventions_and_events(
            trajectory=trajectory,
            daily_weather=weather,
            management_events=same_day_mgmt,
            valid_time_T=cutoff_dt.isoformat(),
            knowledge_cutoff_K=cutoff_dt.isoformat(),
            soil_context={"soil_texture": "loam"},
            prior_event_history=prior_hist,
        )
        lifecycles = report["structured_event_lifecycles"]
        assert len(lifecycles) == 2
        k_am = lifecycles[0]["event_key"]
        k_pm = lifecycles[1]["event_key"]
        assert k_am != k_pm
        seen_keys_per_cycle.append((k_am, k_pm))

        # Verify O(1) linked metadata on stage_5_hypothesis_revision (no recursive prior_cycle_revisions bloat)
        for lc in lifecycles:
            s5 = lc["stage_5_hypothesis_revision"]
            assert "prior_cycle_revisions" not in s5
            assert "cycle_revision_history" not in s5
            assert s5["cycle_revision_index"] == cyc
            assert s5["prior_revision_count"] == cyc - 1
            if cyc == 1:
                assert s5["previous_revision_sha256"] is None
            else:
                assert isinstance(s5["previous_revision_sha256"], str) and len(s5["previous_revision_sha256"]) == 64

        pers = sched.record_event_hypothesis_revisions(
            scope_hash=scope_hash,
            cycle_id=f"cyc_{cyc:03d}",
            intervention_report=report,
            now_utc=cutoff_dt,
        )
        assert pers["revisions_recorded"] == 2
        if cyc in (10, 50, 100):
            with sqlite3.connect(str(sched.db_path)) as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            db_sizes_checkpoints[cyc] = sched.db_path.stat().st_size

    # Event keys remained 100% identical across all 100 cycles
    assert len(set(seen_keys_per_cycle)) == 1
    key_am, key_pm = seen_keys_per_cycle[0]

    # Verify O(1) per-row revision_json size in SQLite (no quadratic growth!)
    with sqlite3.connect(str(sched.db_path)) as conn:
        row_lens = [
            int(r[0])
            for r in conn.execute(
                "SELECT LENGTH(revision_json) FROM event_hypothesis_revisions WHERE scope_hash = ? ORDER BY rowid ASC",
                (scope_hash,),
            ).fetchall()
        ]
    assert len(row_lens) == 200
    assert max(row_lens) <= 2048
    first_cycle_max = max(row_lens[:2])
    last_cycle_max = max(row_lens[-2:])
    assert last_cycle_max / max(1, first_cycle_max) < 1.5

    # Verify linear O(N) total DB growth (cycle 100 <= 12x cycle 10, nowhere near 100x quadratic)
    assert db_sizes_checkpoints[100] <= db_sizes_checkpoints[10] * 12

    # Simulate scheduler restart and verify both event chains and all 200 revisions survive cleanly
    sched_restarted = AutonomousLifecycleScheduler(state_dir, lock_ttl_seconds=30.0)
    chain = sched_restarted.verify_event_history_chain(scope_hash)
    assert chain["chain_valid"] is True
    assert chain["revision_count"] == 200
    assert chain["event_key_count"] == 2

    hist_am = sched_restarted.get_event_hypothesis_history(scope_hash, event_key=key_am, limit=5000)
    hist_pm = sched_restarted.get_event_hypothesis_history(scope_hash, event_key=key_pm, limit=5000)
    assert len(hist_am) == 100
    assert len(hist_pm) == 100
    for idx in range(1, 100):
        assert hist_am[idx]["prev_revision_sha256"] == hist_am[idx - 1]["revision_sha256"]
        assert hist_pm[idx]["prev_revision_sha256"] == hist_pm[idx - 1]["revision_sha256"]





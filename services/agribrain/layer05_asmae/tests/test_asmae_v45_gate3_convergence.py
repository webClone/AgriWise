"""ASMAE V4.5 Gate 3 Convergence Tests (V45-E, V45-I, V45-P, V45-Q).

Fast, deterministic, network-free unit and contract tests verifying every
major Gate 3 fix across controlled learning, retrovalidation, coregistration,
spatial operators, SIRE grid alignment, physical bounds, invariants, and
deterministic canonical serialization.
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import numpy as np
import pytest

from services.agribrain.common.plot_namespace import PlotNamespace
from services.agribrain.layer05_asmae.config import (
    IDX_CHLOROPHYLL,
    IDX_LAI,
    IDX_ROOT_ZONE_WATER,
    IDX_STRESS_MEMORY,
    IDX_VIGOR,
    N_STATES,
    STATE_BOUNDS,
    STATE_NAMES,
)
from services.agribrain.layer05_asmae.deterministic import hash_grid_dict
from services.agribrain.layer05_asmae.engine import _is_test_override_active
from services.agribrain.layer05_asmae.geometry.coregistration import (
    _common_registration_band,
    coregister_scene_to_reference,
)
from services.agribrain.layer05_asmae.geometry.operator_builder import (
    DEFAULT_MIN_FOOTPRINT_SUPPORT,
    build_observation_operator,
    compute_fractional_overlaps,
)
from services.agribrain.layer05_asmae.geometry.operator_diagnostics import (
    check_condition_number,
)
from services.agribrain.layer05_asmae.geometry.psf import get_psf_model
from services.agribrain.layer05_asmae.geometry.spatial_reference import (
    TargetMicrozoneGrid,
)
from services.agribrain.layer05_asmae.history.archive_operator_builder import (
    ArchiveOperatorBuilder,
)
from services.agribrain.layer05_asmae.history.controlled_learning import (
    ASMAECandidateModelExecutor,
    ASMAEProductionGridCandidateModelExecutor,
    CAUSAL_LEARNING_DIAGNOSTIC_FLAG_V45,
    ControlledScientificLearner,
    LEARNING_MODE_CAUSAL_FORECASTING_REPLAY,
    LEARNING_MODE_RETROSPECTIVE_RECONSTRUCTION,
    LearningDatasetAdmissionContract,
    LearningProposalReceipt,
    _allowed_state_update_mask,
)
from services.agribrain.layer05_asmae.history.historical_retrovalidation import (
    HistoricalRetrovalidator,
)
from services.agribrain.layer05_asmae.invariants import enforce_asmae_invariants
from services.agribrain.layer05_asmae.retrovalidation.calibration_score import (
    _channel_observation_sigma,
    compute_calibration_score,
)
from services.agribrain.layer05_asmae.retrovalidation.engine import (
    _compute_holdout_observation_targets,
    _freeze_priors,
    _ts_at_or_before,
)
from services.agribrain.layer05_asmae.schema import (
    ASMAEOutput,
    ASMAESceneRuntime,
    MicroZoneStateVector,
    ObservationOperatorRuntime,
)
from services.agribrain.layer05_asmae.state.descriptors import (
    STATE_DESCRIPTOR_BY_NAME,
)
from services.agribrain.layer10_sire.adapters.l1_adapter import L1SpatialData
from services.agribrain.layer10_sire.runner import align_surface_to_display_grid
from services.agribrain.layer10_sire.schema import (
    GroundingClass,
    Layer10Input,
    SurfaceArtifact,
    SurfaceType,
)
from services.agribrain.layer10_sire.surfaces.asmae import generate_asmae_surfaces
from services.agribrain.scientific_contracts.observation import (
    ASMAEObservationPayload,
)
from services.agribrain.scientific_contracts.state_schema_ref import (
    CANONICAL_13_STATE_CATALOG,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_verified_score(
    idx: int,
    *,
    y_obs: float = 0.60,
    y_pred: float = 0.56,
    pred_sigma: float = 0.03,
    y_pers: float = 0.50,
    expert_errors: Dict[str, float] | None = None,
    channel: str = "ndvi",
    include_committed_at: bool = True,
) -> Dict[str, Any]:
    dt = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc) + timedelta(days=idx * 5)
    rec: Dict[str, Any] = {
        "score_id": f"sc_g3_{idx:03d}",
        "forecast_id": f"fc_g3_{idx:03d}",
        "observation_event_id": f"obs_g3_{idx:03d}",
        "model_version": "asmae_hist_recon_v1",
        "channel": channel,
        "crop_season_id": "citrus_2026",
        "observed_at": dt.isoformat(),
        "scored_at": (dt + timedelta(hours=3)).isoformat(),
        "worldline_verified": True,
        "prospective_qualification_eligible": True,
        "issuance_authority_mode": "LIVE_SERVER_CLOCK_PROSPECTIVE",
        "baseline_frozen_at_issuance": True,
        "verification_mode": "canonical_worldline_verified",
        "observation_source": "sentinel2",
        "y_obs": y_obs,
        "y_pred": y_pred,
        "pred_sigma": pred_sigma,
        "y_pers": y_pers,
    }
    if include_committed_at:
        rec["obs_committed_at"] = (dt + timedelta(hours=2)).isoformat()
    if expert_errors is not None:
        rec["expert_errors"] = expert_errors
    return rec


def _make_metric_scene(
    scene_id: str,
    *,
    sensor: str = "S2",
    width: int = 16,
    height: int = 16,
    origin_x: float = 500000.0,
    origin_y: float = 4500000.0,
    pixel_size_m: float = 10.0,
    crs: str = "EPSG:32631",
    bands: Dict[str, np.ndarray] | None = None,
) -> ASMAESceneRuntime:
    return ASMAESceneRuntime(
        scene_id=scene_id,
        sensor=sensor,
        acquisition_time=datetime(2026, 4, 1, 10, 30, tzinfo=timezone.utc),
        crs=crs,
        transform=[origin_x, pixel_size_m, 0.0, origin_y, 0.0, -pixel_size_m],
        width=width,
        height=height,
        bands=bands if bands is not None else {"NDVI": np.full((height, width), 0.5, dtype=np.float32)},
        masks={},
    )


# ---------------------------------------------------------------------------
# V45-E Tests
# ---------------------------------------------------------------------------

def test_v45e_propose_controlled_update_preserves_qr_without_diagnostic_flag():
    """Without CAUSAL_LEARNING_DIAGNOSTIC_FLAG_V45, q_scale and r_scale stay 1.0 (production filter equivalence)."""
    learner = ControlledScientificLearner()
    init_weights = {
        "asmae_causal_calibrated": 0.40,
        "water_balance": 0.30,
        "phenology_memory": 0.30,
    }
    err_pattern = [0.036, -0.042, 0.030, -0.048, 0.062, -0.040, 0.028, -0.064, 0.035, -0.044]
    scores: List[Dict[str, Any]] = []
    for i in range(20):
        base_err = err_pattern[i % len(err_pattern)]
        exp_errs = {
            "asmae_causal_calibrated": base_err * 0.45,
            "water_balance": base_err * 1.35,
            "phenology_memory": base_err * 1.45,
        }
        bma_err = sum(init_weights[k] * exp_errs[k] for k in init_weights)
        scores.append(
            _make_verified_score(
                i,
                y_obs=0.60,
                y_pred=0.60 + bma_err,
                pred_sigma=0.030,
                expert_errors=exp_errs,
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
        plot_qualified=False,
    )
    assert res["candidate_parameters"]["q_scale"] == pytest.approx(1.0)
    assert res["candidate_parameters"]["r_scale"] == pytest.approx(1.0)
    assert res["effective_parameters"]["q_scale"] == pytest.approx(1.0)
    assert res["effective_parameters"]["r_scale"] == pytest.approx(1.0)

    with pytest.raises(ValueError, match="invalid_causal_learning_diagnostic_flag"):
        learner.propose_controlled_update(
            current_bma_weights=init_weights,
            current_q_scale=1.0,
            current_r_scale=1.0,
            prospective_score_receipts=scores,
            causal_learning_diagnostic_flag="unsupported_diag_flag",
        )


def test_v45e_forward_predict_channel_fails_closed_on_unknown_channel():
    """_forward_predict_channel must return None on unknown/empty channels (no silent vigor/water fallback)."""
    nominal_state = [
        0.5 * (STATE_BOUNDS[name][0] + STATE_BOUNDS[name][1])
        for name in STATE_NAMES
    ]
    assert ASMAECandidateModelExecutor._forward_predict_channel("unknown_channel_xyz", nominal_state) is None
    assert ASMAECandidateModelExecutor._forward_predict_channel("", nominal_state) is None
    ndvi_pred = ASMAECandidateModelExecutor._forward_predict_channel("ndvi", nominal_state)
    assert ndvi_pred is not None and np.isfinite(ndvi_pred)


def test_v45e_allowed_state_update_mask_and_tier4_block_forbidden_and_not_assimilated():
    """SAR channels cannot update vigor/chlorophyll, and NOT_ASSIMILATED stress_memory is blocked in mask & Tier-4."""
    sar_mask, sar_has_allowed = _allowed_state_update_mask("sar_vv")
    assert sar_has_allowed is True
    assert bool(sar_mask[IDX_VIGOR]) is False
    assert bool(sar_mask[IDX_CHLOROPHYLL]) is False
    assert bool(sar_mask[IDX_LAI]) is False
    assert bool(sar_mask[IDX_STRESS_MEMORY]) is False

    sm_mask, sm_has_allowed = _allowed_state_update_mask("stress_memory_index")
    assert sm_has_allowed is False
    assert not np.any(sm_mask)

    # Exercise Tier-4 executor directly with a NOT_ASSIMILATED channel (stress_memory_index)
    executor = ASMAEProductionGridCandidateModelExecutor(
        canonical_grid={
            "grid_id": "g3_tier4_2x2",
            "height": 2,
            "width": 2,
            "inside_mask": [[True, True], [True, True]],
            "cell_area_m2": 100.0,
        },
        n_ensemble=6,
    )
    train_recs = [
        {
            "obs_id": f"obs_t4_{i}",
            "channel": "stress_memory_index",
            "y_obs": 0.35,
            "y_pred": 0.30,
            "pred_sigma": 0.05,
            "observed_at": (datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc) + timedelta(days=i * 3)).isoformat(),
            "obs_committed_at": (datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc) + timedelta(days=i * 3)).isoformat(),
            "scored_at": (datetime(2026, 3, 1, 13, 0, tzinfo=timezone.utc) + timedelta(days=i * 3)).isoformat(),
            "provenance_status": "provenanced",
        }
        for i in range(4)
    ]
    heldout_recs = [
        {
            "obs_id": f"obs_t4_h_{i}",
            "channel": "stress_memory_index",
            "y_obs": 0.36,
            "y_pred": 0.31,
            "pred_sigma": 0.05,
            "observed_at": (datetime(2026, 3, 20, 10, 0, tzinfo=timezone.utc) + timedelta(days=i * 3)).isoformat(),
            "obs_committed_at": (datetime(2026, 3, 20, 12, 0, tzinfo=timezone.utc) + timedelta(days=i * 3)).isoformat(),
            "scored_at": (datetime(2026, 3, 20, 13, 0, tzinfo=timezone.utc) + timedelta(days=i * 3)).isoformat(),
            "provenance_status": "provenanced",
        }
        for i in range(2)
    ]
    params = {
        "bma_weights": {"asmae_causal_calibrated": 1.0},
        "q_scale": 1.0,
        "r_scale": 1.0,
        "knkf_blend_weight": 0.0,
    }
    out = executor(
        train_records=train_recs,
        heldout_records=heldout_recs,
        baseline_params=params,
        candidate_params=params,
    )
    diag = out["kalman_replay_diagnostics"]
    assert diag["excluded_forbidden_or_not_assimilated_count"] == 5
    assert diag["channel_updates_executed"] == 0


def test_v45e_admission_contract_excludes_unprovenanced_in_causal_replay_mode():
    """Records missing committed_at and obs_committed_at are rejected in CAUSAL_FORECASTING_REPLAY mode."""
    rec_missing_commit = _make_verified_score(0, include_committed_at=False)
    rec_with_commit = _make_verified_score(1, include_committed_at=True)

    causal_contract = LearningDatasetAdmissionContract(
        learning_replay_mode=LEARNING_MODE_CAUSAL_FORECASTING_REPLAY,
    )
    admitted_causal, audit_causal = causal_contract.admit_records(
        prospective_score_receipts=[rec_missing_commit, rec_with_commit],
        historical_walkforward_residuals=[],
    )
    assert len(admitted_causal) == 1
    assert admitted_causal[0]["obs_id"] == "obs_g3_001"
    assert audit_causal["degraded_unprovenanced_excluded_count"] == 1
    assert audit_causal["rejected_by_reason"].get("prospective_degraded_unprovenanced_missing_committed_at") == 1

    retro_contract = LearningDatasetAdmissionContract(
        learning_replay_mode=LEARNING_MODE_RETROSPECTIVE_RECONSTRUCTION,
    )
    admitted_retro, audit_retro = retro_contract.admit_records(
        prospective_score_receipts=[rec_missing_commit],
        historical_walkforward_residuals=[],
    )
    assert len(admitted_retro) == 1
    assert admitted_retro[0]["causal_provenance_status"] == "degraded_unprovenanced"
    assert admitted_retro[0]["is_causal_provenanced"] is False
    assert audit_retro["degraded_unprovenanced_admitted_count"] == 1


def test_v45e_learning_proposal_receipt_resists_post_init_mutation():
    """LearningProposalReceipt deep-freezes nested structures so external/direct tampering fails or cannot corrupt SHA-256."""
    learner = ControlledScientificLearner()
    init_weights = {"asmae_causal_calibrated": 0.5, "water_balance": 0.5}
    scores = [
        _make_verified_score(
            i,
            y_obs=0.60,
            y_pred=0.58,
            pred_sigma=0.03,
            expert_errors={"asmae_causal_calibrated": -0.01, "water_balance": -0.03},
        )
        for i in range(18)
    ]
    res = learner.propose_controlled_update(
        current_bma_weights=init_weights,
        current_q_scale=1.0,
        current_r_scale=1.0,
        prospective_score_receipts=scores,
        min_verified_samples=15,
        causal_learning_diagnostic_flag=CAUSAL_LEARNING_DIAGNOSTIC_FLAG_V45,
    )
    receipt = LearningProposalReceipt(
        **{**res, "block_reasons": tuple(res["block_reasons"])}
    )
    assert receipt.verify_integrity() is True

    # Mutating caller dict post-init must not affect frozen receipt
    orig_q = receipt.candidate_parameters["q_scale"]
    res["candidate_parameters"]["q_scale"] = 99.0
    res["block_reasons"].append("injected_tamper")
    assert receipt.candidate_parameters["q_scale"] == orig_q
    assert "injected_tamper" not in receipt.block_reasons
    assert receipt.verify_integrity() is True

    # Direct mutation on receipt containers is blocked by MappingProxyType / tuple
    with pytest.raises(TypeError):
        receipt.candidate_parameters["q_scale"] = 99.0  # type: ignore[index]
    assert isinstance(receipt.block_reasons, tuple)
    assert receipt.verify_integrity() is True


def test_v45e_retrovalidation_ts_at_or_before_and_freeze_priors_fail_closed():
    """_ts_at_or_before and _freeze_priors fail closed on missing/unparseable or future timestamps."""
    cutoff = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
    assert _ts_at_or_before(None, cutoff) is False
    assert _ts_at_or_before("", cutoff) is False
    assert _ts_at_or_before("not-a-timestamp", cutoff) is False
    assert _ts_at_or_before("2026-05-01T12:00:01Z", cutoff) is False
    assert _ts_at_or_before("2026-05-01T12:00:00Z", cutoff) is True
    assert _ts_at_or_before("2026-04-30T23:59:59+00:00", cutoff) is True

    priors = {
        "valid_prior": {"source_timestamp": "2026-04-20T00:00:00Z", "value": 0.4},
        "valid_naive_prior": {"source_timestamp": "2026-04-30T00:00:00", "value": 0.5},
        "future_prior": {"source_timestamp": "2026-05-02T00:00:00Z", "value": 0.9},
        "future_naive_prior": {"source_timestamp": "2026-05-02T00:00:00", "value": 0.95},
        "undated_prior": {"value": 0.6},
        "bad_ts_prior": {"generated_at": "invalid-date", "value": 0.7},
    }
    frozen = _freeze_priors(priors, cutoff.isoformat())
    assert "valid_prior" in frozen
    assert "valid_naive_prior" in frozen
    assert "future_prior" not in frozen
    assert "future_naive_prior" not in frozen
    assert "undated_prior" not in frozen
    assert "bad_ts_prior" not in frozen
    assert _freeze_priors(priors, None) == {}
    assert _compute_holdout_observation_targets({"mz_0": [0.7, 0.2]}, [], []) == {}


def test_v45e_calibration_score_normalizes_state_units_dimensionally():
    """Raw chlorophyll (ug/cm^2) and LAI (m^2/m^2) sigmas must not inflate dimensionless reflectance sigma."""
    sigmas = [0.02] * N_STATES
    sigmas[IDX_CHLOROPHYLL] = 40.0  # large raw units [0, 80] ug/cm^2
    sigmas[IDX_LAI] = 4.0           # large raw units [0, 8] m^2/m^2

    ref_state = [0.5 * (STATE_BOUNDS[name][0] + STATE_BOUNDS[name][1]) for name in STATE_NAMES]
    sigma_ndvi = _channel_observation_sigma("ndvi", sigmas, ref_state)
    sigma_unknown = _channel_observation_sigma("unregistered_dimensionless_idx", sigmas, ref_state)

    assert sigma_ndvi is not None and sigma_ndvi < 0.20
    assert sigma_unknown is not None and sigma_unknown < 0.25

    # Error of 0.45 on NDVI is > 2 * sigma_ndvi (~0.10), so calibration must NOT pass as well-calibrated
    score = compute_calibration_score(
        holdout_errors=[{"ndvi": 0.45}, {"ndvi": -0.45}],
        sigmas={"mz_0": sigmas},
        alpha=2.0,
    )
    assert score == 0.0


def test_v45e_historical_retrovalidation_uses_causal_channel_emulator_names():
    """HistoricalRetrovalidator emits causal_channel_emulator_* expert keys and expert_mode."""
    retro = HistoricalRetrovalidator()
    trajectory = [
        {
            "acquisition_time": "2026-04-01T10:00:00+00:00",
            "prior_state_means": {"root_zone_water": 0.25, "vigor": 0.60},
            "prior_predictions": {
                "ndvi": {"sensor": "S2", "y_obs": 0.60, "y_pred_prior": 0.58, "pred_sigma": 0.05},
            },
        },
        {
            "acquisition_time": "2026-04-06T10:00:00+00:00",
            "prior_state_means": {"root_zone_water": 0.24, "vigor": 0.62},
            "prior_predictions": {
                "ndvi": {"sensor": "S2", "y_obs": 0.63, "y_pred_prior": 0.60, "pred_sigma": 0.05},
            },
        },
        {
            "acquisition_time": "2026-04-11T10:00:00+00:00",
            "prior_state_means": {"root_zone_water": 0.23, "vigor": 0.64},
            "prior_predictions": {
                "ndvi": {"sensor": "S2", "y_obs": 0.65, "y_pred_prior": 0.62, "pred_sigma": 0.05},
            },
        },
    ]
    res = retro.evaluate(trajectory, evaluate_multi_horizon=False)
    assert res["expert_mode"] == "causal_channel_emulator"
    assert res["bma"]["expert_mode"] == "causal_channel_emulator"
    expert_keys = set(res["bma"]["weights"].keys())
    assert {
        "causal_channel_emulator_optical_physiology",
        "causal_channel_emulator_sar_structure",
        "causal_channel_emulator_water_balance",
        "causal_channel_emulator_phenology_memory",
        "asmae_causal_calibrated",
    } == expert_keys


# ---------------------------------------------------------------------------
# V45-I Tests
# ---------------------------------------------------------------------------

def test_v45i_coregistration_rejects_missing_common_band_and_uniform_masked_panels():
    """Cross-sensor missing common band never silently accepts; uniform masked panels don't fake shifts."""
    s2_ref = _make_metric_scene(
        "s2_ref",
        sensor="S2",
        bands={"NDVI": np.full((16, 16), 0.55, dtype=np.float32)},
    )
    s1_moving = _make_metric_scene(
        "s1_mov",
        sensor="S1",
        bands={"VV": np.full((16, 16), -12.0, dtype=np.float32)},
    )
    assert _common_registration_band(s1_moving, s2_ref) == (None, None, "")
    cross_res = coregister_scene_to_reference(s1_moving, s2_ref)
    assert cross_res.accepted is False
    assert cross_res.cross_sensor_grid_aligned is True
    assert cross_res.rejection_reason == "cross_sensor_alignment_unverified"

    # Uniform-textured masked panels must fail gradient energy instead of locking onto mask edges
    panel_a = np.full((24, 24), np.nan, dtype=np.float32)
    panel_b = np.full((24, 24), np.nan, dtype=np.float32)
    panel_a[4:20, 4:20] = 0.5
    panel_b[5:21, 5:21] = 0.5
    sc_a = _make_metric_scene("mask_a", width=24, height=24, bands={"NDVI": panel_a})
    sc_b = _make_metric_scene("mask_b", width=24, height=24, bands={"NDVI": panel_b})
    mask_res = coregister_scene_to_reference(sc_a, sc_b)
    assert mask_res.accepted is False
    assert mask_res.rejection_reason == "insufficient_gradient_energy"


def test_v45i_operator_builder_min_support_band_psf_and_condition_check():
    """Boundary sliver pixels are masked, PSF matches S2 band resolution, and condition check fails closed."""
    target_grid = TargetMicrozoneGrid(
        crs="EPSG:32631",
        origin_x=0.0,
        origin_y=20.0,
        width_m=20.0,
        height_m=20.0,
        n_rows=2,
        n_cols=2,
        resolution_m=10,
    )
    # col 0 spans x in [-8, 2] (only 0.20 overlap < DEFAULT_MIN_FOOTPRINT_SUPPORT=0.50); col 1 spans [2, 12] (1.0 overlap)
    scene = _make_metric_scene(
        "sliver_scene",
        width=2,
        height=2,
        origin_x=-8.0,
        origin_y=20.0,
        pixel_size_m=10.0,
    )
    overlaps = compute_fractional_overlaps(
        pixel_size_m=10.0,
        zone_size_m=10.0,
        source_origin_x=-8.0,
        source_origin_y=20.0,
        target_origin_x=0.0,
        target_origin_y=20.0,
        n_pixel_rows=2,
        n_pixel_cols=2,
        target_grid=target_grid,
        min_footprint_support=DEFAULT_MIN_FOOTPRINT_SUPPORT,
    )
    col0_entries = [ov for ov in overlaps if ov.pixel_col == 0]
    col1_entries = [ov for ov in overlaps if ov.pixel_col == 1]
    assert col0_entries and all(ov.is_masked is True for ov in col0_entries)
    assert col1_entries and all(ov.is_masked is False for ov in col1_entries)

    op = build_observation_operator(scene, candidate_resolution_m=10, target_grid=target_grid)
    assert op.H_matrix is not None
    row_sums = np.asarray(op.H_matrix.sum(axis=1)).ravel()
    # Pixel (0, 0) and (1, 0) must remain 0.0 rather than inflating to 1.0
    assert row_sums[0] == pytest.approx(0.0)
    assert row_sums[2] == pytest.approx(0.0)
    assert row_sums[1] == pytest.approx(1.0)
    assert row_sums[3] == pytest.approx(1.0)

    # PSF band models: 20m bands vs 10m bands
    assert get_psf_model("S2", band="B05").sigma_m == pytest.approx(10.0)
    assert get_psf_model("S2", band="B11").sigma_m == pytest.approx(10.0)
    assert get_psf_model("S2", band="B04").sigma_m == pytest.approx(5.0)
    assert get_psf_model("S2", band="ndvi").sigma_m == pytest.approx(5.0)

    # check_condition_number fail-closed on missing H_matrix or cond_proxy=0.0
    op_no_matrix = ObservationOperatorRuntime(
        operator_id="op_none",
        scene_id="sc",
        sensor="S2",
        source_resolution_m=10.0,
        target_resolution_m=10,
        source_crs="EPSG:32631",
        target_crs="EPSG:32631",
        source_transform=[0.0, 10.0, 0.0, 20.0, 0.0, -10.0],
        target_transform=[0.0, 10.0, 0.0, 20.0, 0.0, -10.0],
        H_matrix=None,
        condition_number_proxy=1.5,
    )
    assert check_condition_number(op_no_matrix).passed is False

    op_zero_cond = copy.copy(op)
    op_zero_cond.condition_number_proxy = 0.0
    assert check_condition_number(op_zero_cond).passed is False
    op_bool_cond = copy.copy(op)
    op_bool_cond.condition_number_proxy = True
    assert check_condition_number(op_bool_cond).passed is False
    assert check_condition_number(op).passed is True


def test_v45i_archive_operator_builder_extracts_gdal_origin(tmp_path):
    """ArchiveOperatorBuilder extracts canonical GDAL origin (ref_transform[0], ref_transform[3])."""
    scene = _make_metric_scene(
        "arch_sc_01",
        width=4,
        height=4,
        origin_x=500123.0,
        origin_y=4500456.0,
        pixel_size_m=10.0,
    )
    builder = ArchiveOperatorBuilder(cache_dir=str(tmp_path))
    ops = builder.build_operators([scene], candidate_resolution_m=5)
    assert len(ops) == 1
    assert ops[0].target_transform[0] == pytest.approx(500123.0)
    assert ops[0].target_transform[3] == pytest.approx(4500456.0)
    assert ops[0].H_matrix is not None


def test_v45i_sire_asmae_missing_resolution_and_alignment_fail_closed(monkeypatch):
    """Missing native_resolution_m in source_asmae_grid_spec and missing bounds/CRS in align_surface_to_display_grid fail closed."""
    monkeypatch.setattr("rollout.rollout_policy.should_render_l10_asmae", lambda _plot_id: True)

    l1_data = L1SpatialData(
        height=4,
        width=4,
        resolution_m=10.0,
        raster_maps={"asmae_vigor": [[0.5] * 4 for _ in range(4)]},
        asmae_feature_pack={
            "grid_spec": {
                "crs": "EPSG:32631",
                "bounds": [500000.0, 4500000.0, 500040.0, 4500040.0],
                "width": 4,
                "height": 4,
            }
        },
    )
    inp = Layer10Input(
        plot_namespace=PlotNamespace(tenant_id="t1", farm_id="f1", plot_id="p1"),
        field_tensor=SimpleNamespace(grid_spec=None),
        veg_int=SimpleNamespace(),
    )
    surfaces = generate_asmae_surfaces(inp, H=4, W=4, l1_data=l1_data)
    assert surfaces == []
    assert any(
        f.get("reason") == "ASMAE_GRID_ALIGNMENT_UNPROVEN:source_resolution_missing"
        for f in l1_data.asmae_alignment_failures
    )

    display_grid_spec = {
        "crs": "EPSG:4326",
        "bounds": [2.0, 41.0, 2.01, 41.01],
        "transform": [2.0, 0.0025, 0.0, 41.01, 0.0, -0.0025],
        "width": 4,
        "height": 4,
    }

    # Missing source bounds -> fail closed, display_grid_spec not stamped
    surf_no_bounds = SurfaceArtifact(
        surface_id="s_no_bounds",
        semantic_type=SurfaceType.NDVI_CLEAN,
        grid_ref="4x4",
        values=[[0.4] * 4 for _ in range(4)],
        units="index",
        native_resolution_m=10.0,
        grounding_class=GroundingClass.RASTER_GROUNDED,
        grid_spec={"crs": "EPSG:4326", "width": 4, "height": 4},
        provenance={},
    )
    res_no_bounds = align_surface_to_display_grid(surf_no_bounds, display_grid_spec)
    assert res_no_bounds.display_grid_spec is None
    assert res_no_bounds.state_update_allowed is False
    assert res_no_bounds.provenance["grid_alignment_failed"] is True
    assert res_no_bounds.provenance["grid_alignment_failure_reason"] == "missing_or_invalid_source_bounds"

    # CRS mismatch with invalid source grid -> fail closed, display_grid_spec not stamped
    surf_bad_crs = SurfaceArtifact(
        surface_id="s_bad_crs",
        semantic_type=SurfaceType.NDVI_CLEAN,
        grid_ref="4x4",
        values=[[0.4] * 4 for _ in range(4)],
        units="index",
        native_resolution_m=10.0,
        grounding_class=GroundingClass.RASTER_GROUNDED,
        grid_spec={
            "crs": "EPSG:32631",
            "bounds": [500000.0, 4500000.0, 500040.0, 4500040.0],
            "transform": [10.0, 0.0, 500000.0, 0.0, -10.0, 4500040.0],  # invalid Rasterio order
            "width": 4,
            "height": 4,
        },
        provenance={},
    )
    res_bad_crs = align_surface_to_display_grid(surf_bad_crs, display_grid_spec)
    assert res_bad_crs.display_grid_spec is None
    assert res_bad_crs.state_update_allowed is False
    assert res_bad_crs.provenance["grid_alignment_failed"] is True
    assert "crs_mismatch_invalid_source_grid" in res_bad_crs.provenance["grid_alignment_failure_reason"]


# ---------------------------------------------------------------------------
# V45-P & V45-Q Tests
# ---------------------------------------------------------------------------

def test_v45p_root_zone_water_upper_bound_consistent_across_contracts():
    """root_zone_water upper bound is 0.65 across config, descriptors, state_schema_ref, and observation contract."""
    assert STATE_BOUNDS["root_zone_water"] == (0.0, 0.65)
    assert STATE_DESCRIPTOR_BY_NAME["root_zone_water"].bounds == (0.0, 0.65)
    assert CANONICAL_13_STATE_CATALOG["root_zone_water"]["render_range"] == (0.0, 0.65)

    valid_obs = ASMAEObservationPayload(
        observation_id="obs_rzw_ok",
        target_state_variable="root_zone_water",
        microzone_id="mz_0_0",
        depth_stratum="ROOT_ZONE_5_30CM",
        observation_value=0.65,
        observation_units="volumetric fraction [0,1]",
        observation_variance=0.001,
        forward_operator_id="op_01",
        calibration_certificate_id="cert_01",
        truth_class="MEASURED_NATIVE",
        knowledge_cutoff=datetime(2026, 5, 1, tzinfo=timezone.utc),
    )
    assert valid_obs.observation_value == pytest.approx(0.65)

    with pytest.raises(ValueError, match="0.65"):
        ASMAEObservationPayload(
            observation_id="obs_rzw_bad",
            target_state_variable="root_zone_water",
            microzone_id="mz_0_0",
            depth_stratum="ROOT_ZONE_5_30CM",
            observation_value=0.66,
            observation_units="volumetric fraction [0,1]",
            observation_variance=0.001,
            forward_operator_id="op_01",
            calibration_certificate_id="cert_01",
            truth_class="MEASURED_NATIVE",
            knowledge_cutoff=datetime(2026, 5, 1, tzinfo=timezone.utc),
        )


def test_v45p_is_test_override_active_ignores_identifier_substrings(monkeypatch):
    """_is_test_override_active never infers test mode from plot_id/run_id substrings."""
    monkeypatch.delenv("ASMAE_TEST_OVERRIDE", raising=False)
    monkeypatch.delenv("AGRIBRAIN_ENV", raising=False)

    sub_inp = SimpleNamespace(
        plot_id="plot_test_unregistered",
        run_id="run_001_test",
        is_test_override=False,
    )
    assert _is_test_override_active(sub_inp) is False

    explicit_inp = SimpleNamespace(
        plot_id="plot_prod_001",
        run_id="run_prod_001",
        is_test_override=True,
    )
    assert _is_test_override_active(explicit_inp) is True


def test_v45q_invariants_fail_closed_on_nan_inf_and_unmasked_none():
    """invariants.py rejects NaN, Inf, and unmasked None, while permitting None at masked outside-parcel cells."""
    base_kwargs = dict(
        plot_id="p_inv",
        run_id="r_inv",
        generated_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
        diagnostics={"content_hash": "abc123", "retrovalidation": {"passed": True}},
        provenance={"content_hash": "abc123"},
    )

    out_nan = ASMAEOutput(
        **base_kwargs,
        raster_maps={"vigor": [[0.5, float("nan")], [0.4, 0.6]]},
        uncertainty_maps={"vigor": [[0.05, 0.05], [0.05, 0.05]]},
        confidence_maps={"vigor": [[0.8, 0.8], [0.8, 0.8]]},
    )
    v_nan = enforce_asmae_invariants(out_nan)
    assert any(v.check_name == "state_bounds" and v.severity == "error" and not v.auto_fixed for v in v_nan)

    out_inf = ASMAEOutput(
        **base_kwargs,
        raster_maps={"vigor": [[0.5, 0.5], [0.4, 0.6]]},
        uncertainty_maps={"vigor": [[0.05, float("inf")], [0.05, 0.05]]},
        confidence_maps={"vigor": [[0.8, 0.8], [0.8, 0.8]]},
    )
    v_inf = enforce_asmae_invariants(out_inf)
    assert any(v.check_name == "uncertainty_positive" and v.severity == "error" and not v.auto_fixed for v in v_inf)

    out_unmasked_none = ASMAEOutput(
        **base_kwargs,
        raster_maps={"vigor": [[None, 0.5], [0.4, 0.6]]},
        uncertainty_maps={"vigor": [[0.05, 0.05], [0.05, 0.05]]},
        confidence_maps={"vigor": [[0.8, 0.8], [0.8, 0.8]]},
    )
    v_unmasked = enforce_asmae_invariants(out_unmasked_none)
    assert any(v.check_name == "state_bounds" and v.severity == "error" and not v.auto_fixed for v in v_unmasked)

    # Masked outside-parcel None at (0, 0) is allowed when valid_mask[0][0] is False
    out_masked_none = ASMAEOutput(
        **base_kwargs,
        raster_maps={"vigor": [[None, 0.5], [0.4, 0.6]]},
        uncertainty_maps={"vigor": [[None, 0.05], [0.05, 0.05]]},
        confidence_maps={"vigor": [[None, 0.8], [0.8, 0.8]]},
        grid_spec={"valid_mask": [[False, True], [True, True]]},
    )
    v_masked = enforce_asmae_invariants(out_masked_none)
    assert not any(v.check_name in {"state_bounds", "uncertainty_positive", "confidence_bounds"} for v in v_masked)


def test_v45q_deterministic_hashing_and_serialization_reject_nan_inf_and_preserve_none():
    """hash_grid_dict distinguishes [None, 0.5] from [0.5] and rejects NaN/Inf; to_dict/content_hash reject NaN/Inf."""
    h_with_none = hash_grid_dict({"vigor": [[None, 0.5]]})
    h_without_none = hash_grid_dict({"vigor": [[0.5]]})
    assert h_with_none != h_without_none

    with pytest.raises(ValueError, match="Non-finite"):
        hash_grid_dict({"vigor": [[float("nan")]]})
    with pytest.raises(ValueError, match="Non-finite"):
        hash_grid_dict({"vigor": [[float("inf")]]})

    vec_nan = MicroZoneStateVector(microzone_id="mz_0", resolution_m=10, day="2026-05-01")
    vec_nan.values[0] = float("nan")
    with pytest.raises(ValueError, match="Non-finite"):
        vec_nan.to_dict()

    vec_inf_sig = MicroZoneStateVector(microzone_id="mz_0", resolution_m=10, day="2026-05-01")
    vec_inf_sig.sigma[0] = float("inf")
    with pytest.raises(ValueError, match="Non-finite"):
        vec_inf_sig.to_dict()

    out_nan_raster = ASMAEOutput(raster_maps={"vigor": [[float("nan")]]})
    with pytest.raises(ValueError):
        out_nan_raster.content_hash()

    out_inf_diag = ASMAEOutput(diagnostics={"retro_score": float("inf")})
    with pytest.raises(ValueError):
        out_inf_diag.content_hash()


def test_v45c_missing_qa_does_not_receive_favorable_defaults_or_production_usability():
    """TASK185-GEO-03 reopened: missing QA must not yield 1.0/0.5/good/True or production_usable=True."""
    from services.agribrain.layer05_asmae.geometry.layer0_package_adapter import (
        adapt_layer0_package_to_scene_candidate,
    )
    from services.agribrain.layer05_asmae.geometry.s2_scene_loader import (
        _process_s2_package,
    )
    from services.agribrain.layer05_asmae.geometry.scene_quality import (
        compute_clear_pixel_fraction,
        compute_polygon_coverage,
        compute_radiometric_quality,
    )

    assert compute_clear_pixel_fraction(None, None) == 0.0
    assert compute_clear_pixel_fraction(10.0, None) == 0.0
    assert compute_clear_pixel_fraction(None, 0.9) == 0.0
    assert compute_polygon_coverage(None, None) == 0.0
    assert compute_radiometric_quality(None, "unknown") == 0.0

    raw_pkg = {
        "scene_id": "S2_MISSING_QA_01",
        "source": "sentinel2",
        "reality": "real_raster",
        "acquisition_datetime": "2026-05-01T10:30:00Z",
        "product_binding": "exact_catalog_item",
        "provider_product_id": "S2A_MISSING_QA_01",
        "production_usable": True,
        "diagnostic_only": False,
        "packets": [{"ndvi_mean": 0.45}],
    }
    cand = adapt_layer0_package_to_scene_candidate(raw_pkg, "sentinel2")
    assert cand.qa_metrics["valid_fraction"] is None
    assert cand.qa_metrics["usable"] is None
    assert cand.qa_metrics["quality_class"] == "unknown"
    assert cand.qa_metrics["qa_missing"] is True

    loaded = _process_s2_package(cand, [])
    assert loaded is not None
    rt = loaded["runtime"]
    assert rt.production_usable is False
    assert rt.diagnostic_only is True
    assert rt.authority == "diagnostic"


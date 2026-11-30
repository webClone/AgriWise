"""Tests for V3-PERF-01: Array-Native EnKF & Vectorized State Pipeline."""

from __future__ import annotations

import copy
import gc
import json
import random
import time
import tracemalloc
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from scipy import sparse

import services.agribrain.layer05_asmae.assimilation.filter as filter_mod
from services.agribrain.layer05_asmae.assimilation.filter import (
    ENKF_NODE_BATCH_SIZE,
    _batch_scalar_etkf_target_update,
    _forecast_elapsed_interval,
    _predict_observation_array,
    _proxy_update_single_obs,
    benchmark_enkf_production_workloads,
    benchmark_enkf_scaling,
    blend_learning_memory,
    clamp_ensemble,
    compute_ensemble_statistics,
    forecast_step,
    initialize_ensemble,
    run_enkf,
    select_ensemble_size,
    update_step_ht,
    update_step_proxy,
    verify_spatial_tile_partition_invariance,
)
from services.agribrain.layer05_asmae.bma.posterior import run_bma
from services.agribrain.layer05_asmae.config import (
    ENSEMBLE_SIZE_CERTIFICATION,
    ENSEMBLE_SIZE_LARGE_PLOT,
    ENSEMBLE_SIZE_OFFLINE,
    ENSEMBLE_SIZE_SHADOW,
    ENSEMBLE_SIZE_STANDARD,
    LARGE_PLOT_MICROZONE_THRESHOLD,
    N_STATES,
    STATE_BOUNDS,
    STATE_NAMES,
)
from services.agribrain.layer05_asmae.constraints.radiometric import (
    enforce_radiometric_consistency,
)
from services.agribrain.layer05_asmae.engine import ASMAEEngine
from services.agribrain.layer05_asmae.geometry.support_contract import (
    build_scene_valid_support,
)
from services.agribrain.layer05_asmae.graph.microzone_graph import (
    MicrozoneEdge,
    MicrozoneGraph,
    MicrozoneNode,
)
from services.agribrain.layer05_asmae.graph.spatial_regularization import (
    apply_ensemble_graph_regularization,
)
from services.agribrain.layer05_asmae.observation.s1_sar_model import (
    SAR_FORWARD_MODELS,
    predict_sar_observation,
)
from services.agribrain.layer05_asmae.observation.s2_forward_model import (
    FORWARD_MODELS,
    predict_observation,
)
from services.agribrain.layer05_asmae.retrovalidation.engine import (
    _compute_spatial_agreement,
    _compute_temporal_plausibility,
)
from services.agribrain.layer05_asmae.retrovalidation.future_projection import (
    forecast_held_out_scene,
    predict_held_out_scene,
)


def _build_grid_graph(n_rows: int, n_cols: int) -> MicrozoneGraph:
    graph = MicrozoneGraph(resolution_m=10, geometry_hash="vec-test", n_rows=n_rows, n_cols=n_cols)
    node_ids = []
    for r in range(n_rows):
        for c in range(n_cols):
            nid = f"mz_{r:03d}_{c:03d}"
            node_ids.append(nid)
            graph.add_node(MicrozoneNode(nid, r, c, 10))
    for r in range(n_rows):
        for c in range(n_cols):
            src = f"mz_{r:03d}_{c:03d}"
            if c + 1 < n_cols:
                graph.add_edge(MicrozoneEdge(src, f"mz_{r:03d}_{c + 1:03d}", distance_weight=1.0))
            if r + 1 < n_rows:
                graph.add_edge(MicrozoneEdge(src, f"mz_{r + 1:03d}_{c:03d}", distance_weight=1.0))
    return graph


def _make_s2_scene(
    scene_id: str,
    acq_time: datetime,
    n_rows: int,
    n_cols: int,
    ndvi_base: float = 0.55,
    include_extra_bands: bool = True,
) -> SimpleNamespace:
    rng = np.random.default_rng(abs(hash(scene_id)) % (2**31))
    b04 = np.full((n_rows, n_cols), 0.12, dtype=float)
    b08 = b04 * (1.0 + ndvi_base) / max(1.0 - ndvi_base, 0.1)
    bands = {
        "B04": b04 + rng.uniform(-0.005, 0.005, (n_rows, n_cols)),
        "B08": b08,
    }
    if include_extra_bands:
        bands.update({
            "B05": np.full((n_rows, n_cols), 0.15, dtype=float),
            "B06": np.full((n_rows, n_cols), 0.25, dtype=float),
            "B8A": np.full((n_rows, n_cols), 0.35, dtype=float),
            "B11": np.full((n_rows, n_cols), 0.20, dtype=float),
            "B12": np.full((n_rows, n_cols), 0.14, dtype=float),
            "NDWI": np.full((n_rows, n_cols), -0.35, dtype=float),
            "BSI": np.full((n_rows, n_cols), -0.10, dtype=float),
        })
    scene = SimpleNamespace(
        scene_id=scene_id,
        sensor="S2",
        acquisition_time=acq_time,
        crs="EPSG:32631",
        transform=(500000.0, 10.0, 0.0, 4000000.0, 0.0, -10.0),
        width=n_cols,
        height=n_rows,
        source_reality="real_raster",
        real_provider_product=True,
        cloud_fraction=0.05,
        valid_fraction=1.0,
        crop_stage="vegetative",
        temporal_aggregation_days=1.0,
        bands=bands,
        masks={"SCL": np.full((n_rows, n_cols), 4), "DATAMASK": np.ones((n_rows, n_cols))},
        valid_support=None,
        valid_support_hash="",
    )
    build_scene_valid_support(scene)
    return scene


def _make_s1_scene(scene_id: str, acq_time: datetime, n_rows: int, n_cols: int) -> SimpleNamespace:
    scene = SimpleNamespace(
        scene_id=scene_id,
        sensor="S1",
        acquisition_time=acq_time,
        crs="EPSG:32631",
        transform=(500000.0, 10.0, 0.0, 4000000.0, 0.0, -10.0),
        width=n_cols,
        height=n_rows,
        source_reality="real_raster",
        real_provider_product=True,
        cloud_fraction=0.0,
        valid_fraction=1.0,
        crop_stage="vegetative",
        temporal_aggregation_days=1.0,
        bands={
            "sar_vv": np.full((n_rows, n_cols), 0.35, dtype=float),
            "sar_vh": np.full((n_rows, n_cols), 0.42, dtype=float),
            "sar_ratio": np.full((n_rows, n_cols), 0.38, dtype=float),
        },
        masks={"DATAMASK": np.ones((n_rows, n_cols))},
        valid_support=None,
        valid_support_hash="",
    )
    build_scene_valid_support(scene)
    return scene


def _make_identity_op(scene: SimpleNamespace, node_ids: list[str]) -> SimpleNamespace:
    n = len(node_ids)
    return SimpleNamespace(
        scene_id=scene.scene_id,
        source_crs=scene.crs,
        valid_support_hash=scene.valid_support_hash,
        target_resolution_m=10,
        H_matrix=sparse.eye(n, format="csr", dtype=float),
        node_ids=node_ids,
        registration_uncertainty_m=0.0,
    )


def _dict_reference_enkf(
    scenes: list,
    operators: list,
    graph: MicrozoneGraph,
    priors: dict,
    n_ensemble: int,
    crop_context: dict,
    rng: random.Random,
    weather_daily_series: dict,
    soil_context: dict,
    management_events: list,
) -> tuple[dict, list[dict]]:
    """Reference dict-based EnKF path mirroring pre-V3-PERF-01 stepping."""
    node_ids = graph.node_ids_ordered()
    ensemble, _ = initialize_ensemble(
        node_ids=node_ids,
        n_ensemble=n_ensemble,
        priors=priors,
        crop_context=crop_context,
        rng=rng,
        scenes=scenes,
        return_array=False,
    )
    pairs = sorted(
        zip(scenes, operators),
        key=lambda p: str(getattr(p[0], "acquisition_time", "") or ""),
    )
    prev_t = None
    timeline = []
    for t, (scene, op) in enumerate(pairs):
        scene_t = getattr(scene, "acquisition_time", None)
        ensemble, _ = _forecast_elapsed_interval(
            ensemble=ensemble,
            previous_time=prev_t,
            current_time=scene_t,
            priors=priors,
            crop_context=crop_context,
            rng=rng,
            scenes=scenes,
            weather_daily_series=weather_daily_series,
            soil_context=soil_context,
            management_events=management_events,
        )
        prev_t = scene_t or prev_t
        if getattr(op, "H_matrix", None) is not None:
            ensemble, reports = update_step_ht(ensemble, scene, op, rng, node_ids=node_ids)
        else:
            ensemble, reports = update_step_proxy(ensemble, scene, op, rng, node_ids=node_ids)
        accepted = sorted({
            state
            for rep in reports
            if isinstance(rep, dict) and rep.get("update_applied") is True
            for state in (
                rep.get("accepted_target_states")
                if rep.get("accepted_target_states") is not None
                else rep.get("target_states", [])
            )
            if state in STATE_NAMES and state not in rep.get("excluded_target_states", [])
        })
        if accepted:
            ensemble, _ = apply_ensemble_graph_regularization(ensemble, graph, accepted)
        ensemble = clamp_ensemble(ensemble)
        timeline.append(compute_ensemble_statistics(ensemble, node_ids))
    return compute_ensemble_statistics(ensemble, node_ids), timeline


def test_predict_observation_array_matches_all_scalar_forward_models():
    rng = np.random.default_rng(12345)
    states = np.empty((12, 6, N_STATES), dtype=float)
    for idx, state_name in enumerate(STATE_NAMES):
        lo, hi = STATE_BOUNDS[state_name]
        states[..., idx] = rng.uniform(lo, hi, size=states.shape[:2])

    for obs_name in FORWARD_MODELS:
        actual = _predict_observation_array(obs_name, states, "S2")
        expected = np.asarray([
            [predict_observation(obs_name, member.tolist()) for member in zone]
            for zone in states
        ], dtype=float)
        np.testing.assert_allclose(actual, expected, rtol=0.0, atol=1e-12)

    for obs_name in SAR_FORWARD_MODELS:
        actual = _predict_observation_array(obs_name, states, "S1")
        expected = np.asarray([
            [predict_sar_observation(obs_name, member.tolist()) for member in zone]
            for zone in states
        ], dtype=float)
        np.testing.assert_allclose(actual, expected, rtol=0.0, atol=1e-12)

    # Verify partial/None-padded states (like physics experts) match scalar fallbacks too
    partial = np.full((3, 4, N_STATES), np.nan, dtype=float)
    partial[..., STATE_NAMES.index("phenology_progress")] = np.linspace(0.1, 0.9, 12).reshape(3, 4)
    partial[..., STATE_NAMES.index("stress_memory")] = 0.25
    partial[..., STATE_NAMES.index("surface_wetness_event")] = 0.3
    partial[..., STATE_NAMES.index("root_zone_water")] = 0.22
    partial[..., STATE_NAMES.index("canopy_water")] = np.nan

    for obs_name, sensor, fn in (
        ("phenology_index", "S2", predict_observation),
        ("stress_memory_index", "S2", predict_observation),
        ("ndmi", "S2", predict_observation),
        ("sar_vv", "S1", predict_sar_observation),
    ):
        actual = _predict_observation_array(obs_name, partial, sensor)
        expected = np.asarray([
            [
                fn(obs_name, [None if np.isnan(v) else float(v) for v in member])
                for member in zone
            ]
            for zone in partial
        ], dtype=float)
        np.testing.assert_allclose(actual, expected, rtol=0.0, atol=1e-12)


def test_initialize_blend_forecast_equivalence():
    node_ids = [f"mz_{r:03d}_{c:03d}" for r in range(3) for c in range(4)]
    priors = {
        "layer2": {"usable_as_prior": True, "growth_position": 0.65},
        "layer3": {"usable_as_prior": True, "et0": 4.2, "water_limitation_probability": 0.3},
        "learning_memory": {
            "usable_as_prior": True,
            "status": "available",
            "memory_data": {
                "memory_status": "provisional",
                "variables": {
                    "canopy_water_response": {
                        "value": 0.62,
                        "trust": 0.9,
                        "confidence": 0.8,
                        "evidence_count": 5,
                    },
                    "recurring_stress_zone": {
                        "value": 0.2,
                        "trust": 0.7,
                        "confidence": 0.8,
                        "evidence_count": 4,
                    },
                },
            },
        },
    }
    crop_ctx = {"crop_coefficient": 1.05, "t_opt": 24.0, "t_max": 38.0}
    soil_ctx = {"field_capacity": 0.34, "wilting_point": 0.14, "rooting_depth_m": 0.5}

    arr_init, w_arr = initialize_ensemble(
        node_ids, 10, priors, crop_ctx, random.Random(777), return_array=True,
    )
    dict_init, w_dict = initialize_ensemble(
        node_ids, 10, priors, crop_ctx, random.Random(777), return_array=False,
    )
    assert isinstance(arr_init, np.ndarray)
    assert isinstance(dict_init, dict)
    assert w_arr == pytest.approx(w_dict, abs=1e-15)
    dict_as_arr = np.asarray([dict_init[nid] for nid in node_ids], dtype=float)
    assert np.max(np.abs(arr_init - dict_as_arr)) < 1e-12

    # blend_learning_memory in-place equivalence
    arr_blend = arr_init.copy()
    dict_blend = copy.deepcopy(dict_init)
    arr_blend, wb1 = blend_learning_memory(arr_blend, priors, crop_ctx)
    dict_blend, wb2 = blend_learning_memory(dict_blend, priors, crop_ctx)
    assert wb1 == pytest.approx(wb2, abs=1e-15)
    assert np.max(np.abs(arr_blend - np.asarray([dict_blend[nid] for nid in node_ids]))) < 1e-12

    # forecast_step equivalence
    weather_day = {
        "precipitation_mm": 6.5,
        "et0_mm": 4.0,
        "temp_max_c": 31.0,
        "temp_mean_c": 22.0,
        "humidity_mean_pct": 68.0,
        "solar_radiation_mj_m2": 19.0,
    }
    events = [{"timestamp": "2026-07-02T08:00:00Z", "type": "irrigation", "amount_mm": 8.0, "status": "CONFIRMED"}]
    arr_fc = forecast_step(
        arr_init, priors, crop_ctx, random.Random(99),
        weather_day=weather_day, soil_context=soil_ctx,
        management_events=events, process_day="2026-07-02", delta_days=1.0,
    )
    dict_fc = forecast_step(
        dict_init, priors, crop_ctx, random.Random(99),
        weather_day=weather_day, soil_context=soil_ctx,
        management_events=events, process_day="2026-07-02", delta_days=1.0,
    )
    assert isinstance(arr_fc, np.ndarray)
    assert isinstance(dict_fc, dict)
    assert np.max(np.abs(arr_fc - np.asarray([dict_fc[nid] for nid in node_ids]))) < 1e-12

    # _forecast_elapsed_interval multi-day equivalence
    t0 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 7, 4, 14, 0, tzinfo=timezone.utc)
    weather_series = {
        "2026-07-01": weather_day,
        "2026-07-02": weather_day,
        "2026-07-03": weather_day,
        "2026-07-04": weather_day,
    }
    arr_el, seg_arr = _forecast_elapsed_interval(
        arr_init.copy(), t0, t1, priors, crop_ctx, random.Random(314), [], weather_series, soil_ctx, events,
    )
    dict_el, seg_dict = _forecast_elapsed_interval(
        copy.deepcopy(dict_init), t0, t1, priors, crop_ctx, random.Random(314), [], weather_series, soil_ctx, events,
    )
    assert isinstance(arr_el, np.ndarray)
    assert isinstance(dict_el, dict)
    assert seg_arr == seg_dict
    assert np.max(np.abs(arr_el - np.asarray([dict_el[nid] for nid in node_ids]))) < 1e-12


def test_update_steps_array_vs_dict_equivalence():
    graph = _build_grid_graph(3, 4)
    node_ids = graph.node_ids_ordered()
    t0 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    s2_scene = _make_s2_scene("s2_eq", t0, 3, 4, ndvi_base=0.68)
    s1_scene = _make_s1_scene("s1_eq", t0 + timedelta(days=1), 3, 4)
    op_s2 = _make_identity_op(s2_scene, node_ids)

    arr0, _ = initialize_ensemble(node_ids, 12, {}, {}, random.Random(101), return_array=True)
    dict0 = {nid: arr0[i].tolist() for i, nid in enumerate(node_ids)}

    # update_step_ht equivalence
    arr_ht, rep_ht_arr = update_step_ht(arr0.copy(), s2_scene, op_s2, random.Random(102), node_ids=node_ids)
    dict_ht, rep_ht_dict = update_step_ht(copy.deepcopy(dict0), s2_scene, op_s2, random.Random(102), node_ids=node_ids)
    assert isinstance(arr_ht, np.ndarray)
    assert isinstance(dict_ht, dict)
    assert np.max(np.abs(arr_ht - np.asarray([dict_ht[nid] for nid in node_ids]))) < 1e-12
    assert [r["obs_name"] for r in rep_ht_arr] == [r["obs_name"] for r in rep_ht_dict]

    # update_step_proxy equivalence (on both S2 and S1 scenes)
    arr_px, rep_px_arr = update_step_proxy(arr0.copy(), s2_scene, None, random.Random(103), node_ids=node_ids)
    dict_px, rep_px_dict = update_step_proxy(copy.deepcopy(dict0), s2_scene, None, random.Random(103), node_ids=node_ids)
    assert isinstance(arr_px, np.ndarray)
    assert isinstance(dict_px, dict)
    assert np.max(np.abs(arr_px - np.asarray([dict_px[nid] for nid in node_ids]))) < 1e-12
    assert len(rep_px_arr) == len(rep_px_dict)
    for ra, rd in zip(rep_px_arr, rep_px_dict):
        assert ra["obs_name"] == rd["obs_name"]
        assert ra["update_applied"] == rd["update_applied"]
        assert ra["mode"] == rd["mode"]

    arr_px_s1, _ = update_step_proxy(arr_px.copy(), s1_scene, None, random.Random(104), node_ids=node_ids)
    dict_px_s1, _ = update_step_proxy(copy.deepcopy(dict_px), s1_scene, None, random.Random(104), node_ids=node_ids)
    assert np.max(np.abs(arr_px_s1 - np.asarray([dict_px_s1[nid] for nid in node_ids]))) < 1e-12

    # Direct _proxy_update_single_obs equivalence
    mapping = SimpleNamespace(sensor="S2", target_state_indices=(0, 1, 12))
    arr_single = arr0.copy()
    dict_single = copy.deepcopy(dict0)
    _proxy_update_single_obs(arr_single, node_ids, "ndvi", 0.72, mapping, 0.04, 0.0016, random.Random(0))
    _proxy_update_single_obs(dict_single, node_ids, "ndvi", 0.72, mapping, 0.04, 0.0016, random.Random(0))
    assert np.max(np.abs(arr_single - np.asarray([dict_single[nid] for nid in node_ids]))) < 1e-12
    # NOT_ASSIMILATED stress_memory (index 12) untouched
    assert np.array_equal(arr_single[:, :, 12], arr0[:, :, 12])


def test_run_enkf_array_native_matches_dict_reference_and_is_deterministic():
    graph = _build_grid_graph(4, 5)
    node_ids = graph.node_ids_ordered()
    t0 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    scenes = [
        _make_s2_scene("s2_1", t0, 4, 5, ndvi_base=0.50),
        _make_s1_scene("s1_1", t0 + timedelta(days=2), 4, 5),
        _make_s2_scene("s2_2", t0 + timedelta(days=5), 4, 5, ndvi_base=0.65),
    ]
    ops_ht = [
        _make_identity_op(scenes[0], node_ids),
        _make_identity_op(scenes[1], node_ids),
        _make_identity_op(scenes[2], node_ids),
    ]
    ops_proxy = [
        SimpleNamespace(
            scene_id=s.scene_id,
            source_crs=s.crs,
            valid_support_hash=s.valid_support_hash,
            target_resolution_m=10,
            H_matrix=None,
        )
        for s in scenes
    ]
    weather = {
        (t0 + timedelta(days=d)).date().isoformat(): {
            "precipitation_mm": 2.0 if d == 1 else 0.0,
            "et0_mm": 3.8,
            "temp_max_c": 30.0,
            "temp_mean_c": 21.0,
            "humidity_mean_pct": 62.0,
            "solar_radiation_mj_m2": 20.0,
        }
        for d in range(6)
    }
    soil = {"field_capacity": 0.32, "wilting_point": 0.14, "rooting_depth_m": 0.45}
    crop = {"crop_coefficient": 1.0}
    priors = {"layer2": {"usable_as_prior": True, "growth_position": 0.55}}

    # 1. Mixed Ht run_enkf vs dict reference + determinism
    res_ht_a = run_enkf(
        scenes, ops_ht, graph, priors, resolution_m=10, mode="shadow",
        crop_context=crop, rng=random.Random(2026),
        weather_daily_series=weather, soil_context=soil,
    )
    res_ht_b = run_enkf(
        scenes, ops_ht, graph, priors, resolution_m=10, mode="shadow",
        crop_context=crop, rng=random.Random(2026),
        weather_daily_series=weather, soil_context=soil,
    )
    ref_ht, ref_ht_tl = _dict_reference_enkf(
        scenes, ops_ht, graph, priors, 20, crop, random.Random(2026), weather, soil, [],
    )
    arr_means = np.asarray([res_ht_a["raster_maps"][n] for n in node_ids])
    arr_sigmas = np.asarray([res_ht_a["uncertainty_maps"][n] for n in node_ids])
    ref_means = np.asarray([ref_ht["means"][n] for n in node_ids])
    ref_sigmas = np.asarray([ref_ht["sigmas"][n] for n in node_ids])
    assert np.max(np.abs(arr_means - ref_means)) < 1e-12
    assert np.max(np.abs(arr_sigmas - ref_sigmas)) < 1e-12
    assert res_ht_a["raster_maps"] == res_ht_b["raster_maps"]
    assert res_ht_a["uncertainty_maps"] == res_ht_b["uncertainty_maps"]

    # JSON serializability check on means/sigmas/state_timeline
    serialized = json.dumps({
        "raster_maps": res_ht_a["raster_maps"],
        "uncertainty_maps": res_ht_a["uncertainty_maps"],
        "state_timeline": res_ht_a["state_timeline"],
    })
    assert isinstance(serialized, str) and len(serialized) > 0
    for snap in res_ht_a["state_timeline"]:
        for nid, vec in snap["means"].items():
            assert isinstance(vec, list) and len(vec) == N_STATES
            assert all(type(v) is float for v in vec)

    # 2. Proxy-mode run_enkf vs dict reference
    with patch("services.agribrain.layer05_asmae.chain_integrity.assert_scene_operator_binding"):
        res_px = run_enkf(
            scenes, ops_proxy, graph, priors, resolution_m=10, mode="shadow",
            crop_context=crop, rng=random.Random(2027),
            weather_daily_series=weather, soil_context=soil,
        )
    ref_px, _ = _dict_reference_enkf(
        scenes, ops_proxy, graph, priors, 20, crop, random.Random(2027), weather, soil, [],
    )
    assert np.max(np.abs(
        np.asarray([res_px["raster_maps"][n] for n in node_ids])
        - np.asarray([ref_px["means"][n] for n in node_ids])
    )) < 1e-12
    assert np.max(np.abs(
        np.asarray([res_px["uncertainty_maps"][n] for n in node_ids])
        - np.asarray([ref_px["sigmas"][n] for n in node_ids])
    )) < 1e-12


def test_downstream_vectorized_stages_correctness():
    graph = _build_grid_graph(3, 4)
    node_ids = graph.node_ids_ordered()
    t0 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    scene = _make_s2_scene("s2_ds", t0, 3, 4, ndvi_base=0.60)
    op = _make_identity_op(scene, node_ids)

    rng = np.random.default_rng(55)
    means = {
        nid: [
            float(rng.uniform(STATE_BOUNDS[s][0], STATE_BOUNDS[s][1]))
            for s in STATE_NAMES
        ]
        for nid in node_ids
    }
    means_prev = {
        nid: [
            float(np.clip(means[nid][i] - 0.02 * (STATE_BOUNDS[s][1] - STATE_BOUNDS[s][0]), STATE_BOUNDS[s][0], STATE_BOUNDS[s][1]))
            for i, s in enumerate(STATE_NAMES)
        ]
        for nid in node_ids
    }
    # Radiometric consistency
    rad_res = enforce_radiometric_consistency(
        means, {}, graph, operators=[op], scenes=[scene],
        state_timeline=[{"scene_id": scene.scene_id, "means": means}],
    )
    assert rad_res["radiometric_mode"] == "ht_per_pixel"
    assert rad_res["n_checked"] > 0

    # Holdout prediction & forecast
    pred_res = predict_held_out_scene(means, scene, op)
    assert pred_res["status"] == "predicted"
    assert "ndvi" in pred_res["errors"]
    fc_res = forecast_held_out_scene(means, scene, op, delta_days=2.0)
    assert fc_res["status"] == "predicted"
    assert len(fc_res["forecast_state"]) == len(node_ids)

    # Temporal plausibility & spatial agreement (both cached and uncached edge paths)
    tl = [
        {"elapsed_days_since_previous_scene": 0.0, "means": means_prev},
        {"elapsed_days_since_previous_scene": 2.0, "means": means},
    ]
    assert 0.0 <= _compute_temporal_plausibility(tl) <= 1.0
    score_uncached = _compute_spatial_agreement(means, graph)
    apply_ensemble_graph_regularization(
        np.asarray([means[n] for n in node_ids])[:, None, :], graph, ["vigor"],
    )
    score_cached = _compute_spatial_agreement(means, graph)
    assert score_uncached == score_cached

    # BMA consensus & disagreement
    state_result = {
        "raster_maps": means,
        "uncertainty_maps": {nid: [0.05] * N_STATES for nid in node_ids},
    }
    retro_result = {
        "status": "success_with_holdouts",
        "expert_holdout_errors": {
            "optical_physiology": 0.12,
            "sar_structure": 0.18,
            "water_balance": 0.15,
        },
    }
    bma_res = run_bma(
        state_result,
        priors={},
        graph=graph,
        retro_result=retro_result,
        evidence_context={
            "scenes": [scene, _make_s1_scene("s1_ds", t0, 3, 4)],
            "weather_daily_series": {"2026-07-01": {"precipitation_mm": 5.0, "et0_mm": 4.0}},
            "soil_context": {"field_capacity": 0.35, "wilting_point": 0.12},
        },
    )
    assert bma_res["status"] == "success"
    assert len(bma_res["consensus"]) == len(node_ids)
    assert len(bma_res["per_microzone_disagreement"]) == len(node_ids)

    # Engine grid conversion
    engine = ASMAEEngine.__new__(ASMAEEngine)
    grids = engine._microzone_to_grid(means)
    assert set(grids.keys()) == set(STATE_NAMES)
    assert len(grids["vigor"]) == 3 and len(grids["vigor"][0]) == 4
    scalar_grid = engine._microzone_scalar_to_grid({nid: float(i) for i, nid in enumerate(node_ids)})
    assert len(scalar_grid) == 3 and len(scalar_grid[0]) == 4


def test_large_grid_proxy_forecast_performance_and_memory_bounds():
    n_rows, n_cols = 100, 100  # 10,000 microzones x 30 ensemble members x 13 states
    n_nodes = n_rows * n_cols
    n_ens = 30
    graph = _build_grid_graph(n_rows, n_cols)
    node_ids = graph.node_ids_ordered()
    t0 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    scene = _make_s2_scene("s2_perf", t0, n_rows, n_cols, include_extra_bands=False)

    tracemalloc.start()
    start = time.perf_counter()

    arr, _ = initialize_ensemble(node_ids, n_ens, {}, {}, random.Random(1), return_array=True)
    arr = forecast_step(
        arr, {}, {"crop_coefficient": 1.0}, random.Random(2),
        weather_day={"precipitation_mm": 4.0, "et0_mm": 4.5, "temp_max_c": 29.0},
        soil_context={"field_capacity": 0.35, "wilting_point": 0.12},
        delta_days=1.0,
    )
    arr, reports = update_step_proxy(arr, scene, None, random.Random(3), node_ids=node_ids)
    arr = clamp_ensemble(arr)
    stats = compute_ensemble_statistics(arr, node_ids)

    elapsed = time.perf_counter() - start
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert isinstance(arr, np.ndarray)
    assert arr.shape == (n_nodes, n_ens, N_STATES)
    assert len(stats["means"]) == n_nodes
    assert any(r.get("update_applied") is True for r in reports)
    # Vectorized pipeline should finish well within 5s and stay under 250 MB peak Python+NumPy heap
    assert elapsed < 5.0, f"Vectorized 10k-node step took too long: {elapsed:.2f}s"
    assert peak_bytes < 250 * 1024 * 1024, f"Peak memory too high: {peak_bytes / (1024*1024):.1f} MB"
    del arr, stats, graph, scene
    gc.collect()


def _make_block_stencil_op(scene: SimpleNamespace, node_ids: list[str], n_rows: int, n_cols: int) -> SimpleNamespace:
    """Build a row-normalized 2D local block/stencil H_t operator over (n_rows, n_cols)."""
    n = n_rows * n_cols
    diag_main = np.full(n, 0.70, dtype=float)
    diag_right = np.full(n - 1, 0.15, dtype=float)
    # Zero wrap-around across row boundaries
    diag_right[np.arange(1, n) % n_cols == 0] = 0.0
    diag_down = np.full(n - n_cols, 0.15, dtype=float)
    h_raw = sparse.diags(
        [diag_main, diag_right, diag_down],
        offsets=[0, 1, n_cols],
        shape=(n, n),
        format="csr",
        dtype=float,
    )
    row_sums = np.asarray(h_raw.sum(axis=1)).reshape(-1)
    inv_rows = sparse.diags(1.0 / np.maximum(row_sums, 1e-12), format="csr")
    h_norm = (inv_rows @ h_raw).tocsr()
    return SimpleNamespace(
        scene_id=scene.scene_id,
        source_crs=scene.crs,
        valid_support_hash=scene.valid_support_hash,
        target_resolution_m=10,
        H_matrix=h_norm,
        node_ids=node_ids,
        registration_uncertainty_m=0.0,
    )


def test_chunked_vs_unchunked_large_grid_ht_and_proxy_equivalence_and_memory(monkeypatch):
    assert ENKF_NODE_BATCH_SIZE == 8192

    # 1. 100 x 100 = 10,000 nodes (> 8192): full update_step_ht (identity + block H_t) & update_step_proxy
    n_rows, n_cols = 100, 100
    n_nodes = n_rows * n_cols
    n_ens = 24
    node_ids = [f"mz_{r:03d}_{c:03d}" for r in range(n_rows) for c in range(n_cols)]
    t0 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    scene = _make_s2_scene("s2_chunk_10k", t0, n_rows, n_cols, ndvi_base=0.64, include_extra_bands=True)
    op_identity = _make_identity_op(scene, node_ids)
    op_block = _make_block_stencil_op(scene, node_ids, n_rows, n_cols)

    base_arr, _ = initialize_ensemble(node_ids, n_ens, {}, {}, random.Random(404), return_array=True)

    # Measure peak memory on chunked H_t block update + proxy update over 10,000 nodes
    tracemalloc.start()
    ht_chunked_id, rep_id_chunked = update_step_ht(
        base_arr.copy(), scene, op_identity, random.Random(501), node_ids=node_ids,
    )
    ht_chunked_blk, rep_blk_chunked = update_step_ht(
        base_arr.copy(), scene, op_block, random.Random(502), node_ids=node_ids,
    )
    px_chunked, rep_px_chunked = update_step_proxy(
        base_arr.copy(), scene, None, random.Random(503), node_ids=node_ids,
    )
    _, peak_10k_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert peak_10k_bytes < 250 * 1024 * 1024, (
        f"10k-node chunked H_t + proxy peak memory exceeded 250 MB: {peak_10k_bytes / (1024 * 1024):.1f} MB"
    )
    assert any(r.get("update_applied") is True for r in rep_id_chunked)
    assert any(r.get("update_applied") is True for r in rep_blk_chunked)
    assert any(r.get("update_applied") is True for r in rep_px_chunked)

    # Compare against unchunked execution (batch_size = 100_000) and fine-chunked (batch_size = 2048)
    monkeypatch.setattr(filter_mod, "ENKF_NODE_BATCH_SIZE", 100_000)
    ht_unchunked_id, _ = update_step_ht(
        base_arr.copy(), scene, op_identity, random.Random(501), node_ids=node_ids,
    )
    ht_unchunked_blk, _ = update_step_ht(
        base_arr.copy(), scene, op_block, random.Random(502), node_ids=node_ids,
    )
    px_unchunked, _ = update_step_proxy(
        base_arr.copy(), scene, None, random.Random(503), node_ids=node_ids,
    )

    monkeypatch.setattr(filter_mod, "ENKF_NODE_BATCH_SIZE", 2048)
    ht_fine_blk, _ = update_step_ht(
        base_arr.copy(), scene, op_block, random.Random(502), node_ids=node_ids,
    )
    px_fine, _ = update_step_proxy(
        base_arr.copy(), scene, None, random.Random(503), node_ids=node_ids,
    )

    assert np.max(np.abs(ht_chunked_id - ht_unchunked_id)) < 1e-12
    assert np.max(np.abs(ht_chunked_blk - ht_unchunked_blk)) < 1e-12
    assert np.max(np.abs(ht_fine_blk - ht_unchunked_blk)) < 1e-12
    assert np.max(np.abs(px_chunked - px_unchunked)) < 1e-12
    assert np.max(np.abs(px_fine - px_unchunked)) < 1e-12

    # 2. Direct kernel verification on n_nodes = 16,384 (multi-chunk >= 16,384 regime)
    monkeypatch.setattr(filter_mod, "ENKF_NODE_BATCH_SIZE", 8192)
    n_large = 16384
    large_ids = [f"mz_{i:05d}" for i in range(n_large)]
    large_arr, _ = initialize_ensemble(large_ids, 20, {}, {}, random.Random(808), return_array=True)

    tracemalloc.start()
    preds_chunked = _predict_observation_array("ndvi", large_arr, "S2", batch_size=8192)
    preds_unchunked = _predict_observation_array("ndvi", large_arr, "S2", batch_size=32768)
    assert np.max(np.abs(preds_chunked - preds_unchunked)) < 1e-12

    obs_vec = np.linspace(0.45, 0.75, n_large, dtype=float)
    positions = np.arange(n_large, dtype=int)
    etkf_chunked = _batch_scalar_etkf_target_update(
        large_arr.copy(), large_ids, [0, 1, 7], preds_chunked, obs_vec, 0.0016, positions, batch_size=4096,
    )
    etkf_unchunked = _batch_scalar_etkf_target_update(
        large_arr.copy(), large_ids, [0, 1, 7], preds_chunked, obs_vec, 0.0016, positions, batch_size=32768,
    )
    assert np.max(np.abs(etkf_chunked - etkf_unchunked)) < 1e-12

    mapping = SimpleNamespace(sensor="S2", target_state_indices=(0, 1, 7))
    proxy_chunked = large_arr.copy()
    proxy_unchunked = large_arr.copy()
    _proxy_update_single_obs(
        proxy_chunked, large_ids, "ndvi", 0.68, mapping, 0.04, 0.0016, random.Random(0), batch_size=4096,
    )
    _proxy_update_single_obs(
        proxy_unchunked, large_ids, "ndvi", 0.68, mapping, 0.04, 0.0016, random.Random(0), batch_size=32768,
    )
    _, peak_16k_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert np.max(np.abs(proxy_chunked - proxy_unchunked)) < 1e-12
    assert peak_16k_bytes < 250 * 1024 * 1024
    del base_arr, large_arr, ht_chunked_id, ht_chunked_blk, px_chunked, ht_unchunked_id, ht_unchunked_blk, px_unchunked
    gc.collect()


def test_benchmark_enkf_scaling_multi_scale_matrix():
    bench = benchmark_enkf_scaling(
        plot_shapes=((10, 10), (32, 32), (100, 100)),
        ensemble_sizes=(15, 30),
        include_dict_reference_max_nodes=400,
    )

    # Result must be cleanly JSON-serializable
    encoded = json.dumps(bench)
    assert isinstance(encoded, str) and len(encoded) > 0

    assert bench["node_batch_size"] == ENKF_NODE_BATCH_SIZE
    assert bench["large_plot_microzone_threshold"] == LARGE_PLOT_MICROZONE_THRESHOLD
    assert bench["include_dict_reference_max_nodes"] == 400

    # Verify adaptive ensemble policy matrix across modes and plot regimes
    adaptive = bench["adaptive_ensemble_selection"]
    by_mode = adaptive["by_mode"]
    assert by_mode["shadow"]["small_plot"] == ENSEMBLE_SIZE_SHADOW
    assert by_mode["shadow"]["large_plot"] == ENSEMBLE_SIZE_LARGE_PLOT
    assert by_mode["standard"]["small_plot"] == ENSEMBLE_SIZE_STANDARD
    assert by_mode["standard"]["large_plot"] == ENSEMBLE_SIZE_LARGE_PLOT
    assert by_mode["certification"]["small_plot"] == ENSEMBLE_SIZE_CERTIFICATION
    assert by_mode["certification"]["large_plot"] == ENSEMBLE_SIZE_CERTIFICATION
    assert by_mode["training_export"]["small_plot"] == ENSEMBLE_SIZE_OFFLINE
    assert by_mode["training_export"]["large_plot"] == ENSEMBLE_SIZE_OFFLINE

    assert adaptive["by_plot_shape"]["10x10"]["exceeds_large_plot_threshold"] is False
    assert adaptive["by_plot_shape"]["32x32"]["exceeds_large_plot_threshold"] is False
    assert adaptive["by_plot_shape"]["100x100"]["exceeds_large_plot_threshold"] is True
    assert adaptive["by_plot_shape"]["100x100"]["shadow"] == select_ensemble_size("shadow", 10000)

    rows = bench["benchmarks"]
    assert len(rows) == 3 * 2 * 2  # 3 shapes x 2 ensemble sizes x 2 assimilation modes

    compared_rows = [r for r in rows if r["dict_reference_compared"]]
    assert len(compared_rows) == 4  # 10x10 x (15, 30) x (ht_per_pixel, proxy_mean_level)

    for row in rows:
        assert row["wall_time_ms"] > 0.0
        assert 0.0 <= row["peak_heap_delta_mb"] < 250.0
        assert row["chunked"] is (row["n_nodes"] > ENKF_NODE_BATCH_SIZE)
        if row["n_nodes"] <= 400:
            assert row["dict_reference_compared"] is True
            assert row["dict_reference_wall_time_ms"] > 0.0
            assert row["speedup_vs_dict_reference"] > 1.0, (
                f"Expected positive speedup over dict reference, got {row}"
            )
            assert row["max_abs_mean_diff"] < 1e-12
            assert row["max_abs_sigma_diff"] < 1e-12
        else:
            assert row["dict_reference_compared"] is False
            assert row["max_abs_mean_diff"] is None
            assert row["max_abs_sigma_diff"] is None
    gc.collect()


def test_benchmark_enkf_production_workloads_up_to_67k():
    try:
        report = benchmark_enkf_production_workloads(
            n_ensemble=20,
            include_100k=False,
            include_500k_stress=False,
            concurrent_plots=4,
            concurrent_plot_shape=(25, 40),
        )

        # Must be cleanly JSON-serializable
        encoded = json.dumps(report)
        assert isinstance(encoded, str) and len(encoded) > 0

        assert report["node_batch_size"] == ENKF_NODE_BATCH_SIZE
        assert report["n_ensemble"] == 20
        assert report["rss_source"] != "unavailable"
        assert report["baseline_process_rss_mb"] > 0.0
        assert report["peak_process_rss_mb"] >= report["baseline_process_rss_mb"]

        conc = report["concurrent_plot_throughput"]
        assert conc["n_plots"] == 4
        assert conc["n_nodes_per_plot"] == 1000
        assert conc["completed_node_counts"] == [1000, 1000, 1000, 1000]
        assert conc["concurrent_plot_throughput_plots_per_sec"] > 0.0
        assert report["concurrent_plot_throughput_plots_per_sec"] == conc["concurrent_plot_throughput_plots_per_sec"]

        tiers = report["tiers"]
        assert [t["n_nodes"] for t in tiers] == [100, 400, 10000, 67614]

        for tier in tiers:
            assert tier["forecast_step_ms"] > 0.0
            assert tier["assimilation_update_ms"]["ht_per_pixel"] > 0.0
            assert tier["assimilation_update_ms"]["proxy_mean_level"] > 0.0
            assert tier["serialization_stats_ms"] > 0.0
            assert tier["serialized_payload_bytes"] > 0
            assert tier["process_rss_mb"] > 0.0
            assert tier["peak_heap_delta_mb"] >= 0.0
            assert tier["chunked"] is (tier["n_nodes"] > ENKF_NODE_BATCH_SIZE)

            if tier["n_nodes"] <= 400:
                assert tier["dict_reference_compared"] is True
                eq = tier["dict_reference_equivalence"]
                assert eq is not None
                assert eq["ht_max_abs_mean_diff"] < 1e-12
                assert eq["ht_max_abs_sigma_diff"] < 1e-12
                assert eq["proxy_max_abs_mean_diff"] < 1e-12
                assert eq["proxy_max_abs_sigma_diff"] < 1e-12
                assert eq["ht_speedup_vs_dict"] > 1.0
                assert eq["proxy_speedup_vs_dict"] > 1.0
            else:
                assert tier["dict_reference_compared"] is False
                assert tier["dict_reference_equivalence"] is None
    finally:
        gc.collect()


def test_v41_spatial_tile_partition_invariance_and_benchmark_workload_labeling():
    """V4.1: Prove exact tile-partition numerical invariance (local + halo-coupled) and clean benchmark workload separation."""
    try:
        # 1. Local diagonal operator (halo_radius=0): exact invariance across 400, 100, 50 tile sizes
        inv_local = verify_spatial_tile_partition_invariance(
            n_nodes=400,
            tile_sizes=(400, 100, 50),
            n_members=20,
            halo_radius=0,
            seed=42,
        )
        assert isinstance(json.dumps(inv_local), str)
        assert inv_local["all_partitions_equivalent"] is True
        assert inv_local["max_abs_mean_diff"] < 1e-10
        assert inv_local["max_abs_std_diff"] < 1e-10
        assert len(inv_local["partitions"]) == 3
        for part in inv_local["partitions"]:
            assert part["numerically_equivalent"] is True
            assert part["max_abs_mean_diff"] < 1e-10
            assert part["max_abs_std_diff"] < 1e-10
        assert "nonlocal_operator_halo_requirement" in inv_local["halo_coupling_requirements"]
        assert "nonlocal_covariance_and_graph_reg_requirement" in inv_local["halo_coupling_requirements"]

        # 2. Non-local coupled band-stencil operator (halo_radius=2): halo-extended tiling preserves exact continuity
        inv_halo = verify_spatial_tile_partition_invariance(
            n_nodes=200,
            tile_sizes=(200, 64, 50),
            n_members=16,
            halo_radius=2,
            seed=99,
        )
        assert inv_halo["halo_radius"] == 2
        assert inv_halo["state_halo_width"] >= 4
        assert inv_halo["all_partitions_equivalent"] is True
        assert inv_halo["max_abs_mean_diff"] < 1e-10
        assert inv_halo["max_abs_std_diff"] < 1e-10

        # 3. Benchmark workload classification cleanly separates streaming independent tile stress vs 1,000-node concurrent plot throughput
        report = benchmark_enkf_production_workloads(
            n_ensemble=8,
            include_100k=False,
            include_500k_stress=True,
            concurrent_plots=2,
            concurrent_plot_shape=(25, 40),
        )
        assert isinstance(json.dumps(report), str)

        conc = report["concurrent_plot_throughput"]
        assert conc["nodes_per_plot"] == 1000
        assert conc["n_nodes_per_plot"] == 1000
        assert conc["workload_classification"] == "concurrent_small_parcel_throughput"
        assert conc["equivalent_to_500k_node_plots_per_sec"] is False

        scope_sep = report["benchmark_scope_separation"]
        assert scope_sep["concurrent_plot_throughput_nodes_per_plot"] == 1000
        assert "stress_500k_chunked" in scope_sep["streaming_independent_tile_stress_tiers"]
        assert "comprehensive_67614" in scope_sep["materialized_parcel_tiers"]

        stress_tiers = [t for t in report["tiers"] if t["tier"] == "stress_500k_chunked"]
        assert len(stress_tiers) == 1
        stress = stress_tiers[0]
        assert stress["n_nodes"] == 500_000
        assert stress["workload_classification"] == "streaming_independent_tile_stress"
        assert stress["full_coupled_spatial_ensemble_materialized"] is False
        assert stress["equivalent_to_concurrent_plot_throughput"] is False
        assert stress["streaming_tile_chunked"] is True

        for tier in report["tiers"]:
            if tier["tier"] != "stress_500k_chunked":
                assert tier["workload_classification"] == "full_parcel_materialized_enkf"
                assert tier["full_coupled_spatial_ensemble_materialized"] is True
                assert tier["equivalent_to_concurrent_plot_throughput"] is False
    finally:
        gc.collect()

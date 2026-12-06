"""V45-Gate1-Wave1B Comprehensive Unit & Adversarial Qualification Tests.

Covers End-to-End Scenarios 1-5:
  - Scenario 1 (V45-K / ASMAE-P2-001): Unregistered diagnostic parcel executing
    background standard run keeps full budget, does NOT inject pseudo scenes,
    does NOT mutate mode to quick_visual, publishes diagnostic-only result
    without production promotion; foreground quick_visual returns truthful
    immediate response; orchestrator_v2 does not report not_eligible as queued.
  - Scenario 2 (V45-L / ASMAE-P2-002, ASMAE-P2-007, OP-P7-003): Two concurrent
    processes encountering one stale 'reserving' job -> atomic persisted takeover,
    winning process proceeds through launch, loser deduplicates; stalled lock
    owner CANNOT unlink replacement owner's lockfile; recover_pending_jobs marks
    superseded=True so latest_compatible_job skips it; _validate_result accepts
    'failed_spatial_fallback'; recovery leader lock filesystem fallback is
    mutually exclusive; PID-alive does not bypass expires_at lease expiry.
  - Scenario 3 (V45-M / CG-P3-001, CG-P3-010, ASMAE-P2-004, OP-P7-004):
    Authority revocation after cache creation demotes ALL nested fields in
    asmae_evidence_state, plot_state_artifact, diagnostics, asmae_feature_pack,
    asmae_proof, weak_labels while preserving immutable output_content_hash &
    distinct served_projection_hash without mutating cached dict in place;
    missing/placeholder identity ('f750290c'/'g1'/'e1'/'default_plot'/'default_tenant')
    blocks canonical worldline mutation; runner failure path records validation
    ledger without NameError; cache-hit artifact_instance_hash matches unified
    formula; artifact_json_bytes / artifact_npz_bytes telemetry reads actual paths.
  - Scenario 4 (V45-N / ASMAE-SPATIAL-01, CG-P3-005): _serve_quick_visual
    rejects cross-tenant, cross-farm, G1/G2 geometry mismatch, future-dated T/K
    snapshots, and incompatible capability_plan_hash even when
    surfaces/raster_maps are non-empty.
  - Scenario 5 (V45-O / OP-P7-001): DataRefreshWorker /
    ScheduledArchiveWorldlineService due-plot execution succeeds without
    AttributeError and delegates cleanly into AutonomousLifecycleScheduler with
    full 4-part scope.
"""

from __future__ import annotations

import concurrent.futures
import copy
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

from core.observability import observability_registry
from rollout import validation_ledger as rollout_validation_ledger
from rollout.rollout_policy import (
    should_run_asmae_authority,
    should_run_asmae_visual_shadow,
)
from services.agribrain.common.plot_namespace import PlotNamespace
from services.agribrain.layer0.data_gateway.refresh_worker import DataRefreshWorker
from services.agribrain.layer05_asmae import (
    background_jobs,
    cache,
    plot_snapshot_store,
    snapshot_store,
)
from services.agribrain.layer05_asmae.evidence_capability import (
    prepare_capability_execution_context,
)
from services.agribrain.layer05_asmae.history.archive_metrics_store import (
    ArchiveMetricsStore,
)
from services.agribrain.layer05_asmae.history.archive_scheduler_service import (
    ScheduledArchiveWorldlineService,
    _resolve_geometry_fields,
)
from services.agribrain.layer05_asmae.history.autonomous_scheduler import (
    AutonomousLifecycleScheduler,
    compute_plot_scope_hash,
)
from services.agribrain.layer05_asmae.job_manifest import (
    JOB_RUNNER_CONTRACT_VERSION,
    build_job_identity,
    scientific_job_id,
    write_job_manifest,
)
from services.agribrain.layer05_asmae.plot_state import build_plot_state_artifact
from services.agribrain.layer05_asmae.runner import ASMAERunner
from services.agribrain.layer05_asmae.schema import (
    ASMAECertification,
    ASMAEOutput,
    ResolutionDecision,
    compute_artifact_instance_hash,
)
from services.agribrain.world_model.canonical_worldline import CanonicalWorldlineService


REPO_ROOT = Path(__file__).resolve().parents[4]
AGRIBRAIN_ROOT = Path(__file__).resolve().parents[2]


# =============================================================================
# Shared Isolation Fixtures & Helpers
# =============================================================================


@pytest.fixture
def isolated_asmae_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate cache, snapshot stores, jobs, worldlines, and validation ledger."""
    artifacts = tmp_path / "artifacts"
    cache_dir = artifacts / "asmae_cache"
    rasters_dir = artifacts / "asmae_rasters"
    operators_dir = artifacts / "asmae_operators"
    snap_dir = artifacts / "asmae_snapshots"
    plot_snap_dir = artifacts / "plot_snapshots"
    jobs_dir = artifacts / "asmae_jobs"
    worldline_dir = artifacts / "plot_worldlines"
    ledger_path = artifacts / "validation_ledger.jsonl"
    scene_bands_dir = artifacts / "scene_bands"

    for d in (
        cache_dir,
        rasters_dir,
        operators_dir,
        snap_dir,
        snap_dir / "nodes",
        plot_snap_dir,
        jobs_dir,
        worldline_dir,
        scene_bands_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    import numpy as np

    band_paths: Dict[str, str] = {}
    for fname in ("b04.npz", "b08.npz", "scl.npz"):
        fpath = scene_bands_dir / fname
        np.savez_compressed(fpath, data=np.ones((4, 4), dtype=np.float32))
        band_paths[fname] = str(fpath)

    monkeypatch.setattr(cache, "ARTIFACTS_DIR", str(artifacts))
    monkeypatch.setattr(cache, "CACHE_DIR", str(cache_dir))
    monkeypatch.setattr(cache, "RASTERS_DIR", str(rasters_dir))
    monkeypatch.setattr(cache, "OPERATORS_DIR", str(operators_dir))
    monkeypatch.setattr(snapshot_store, "SNAPSHOT_DIR", snap_dir)
    monkeypatch.setattr(snapshot_store, "SNAPSHOT_NODE_DIR", snap_dir / "nodes")
    monkeypatch.setattr(plot_snapshot_store, "PLOT_SNAPSHOT_ROOT", plot_snap_dir)
    monkeypatch.setattr(background_jobs, "JOBS_DIR", jobs_dir)
    monkeypatch.setattr(
        rollout_validation_ledger, "VALIDATION_LEDGER_PATH", ledger_path
    )
    plot_snapshot_store.clear_canonical_snapshot_cache()

    yield {
        "artifacts": artifacts,
        "cache_dir": cache_dir,
        "rasters_dir": rasters_dir,
        "operators_dir": operators_dir,
        "snap_dir": snap_dir,
        "plot_snap_dir": plot_snap_dir,
        "jobs_dir": jobs_dir,
        "worldline_dir": worldline_dir,
        "ledger_path": ledger_path,
        "band_paths": band_paths,
    }

    plot_snapshot_store.clear_canonical_snapshot_cache()


def _make_base_context(
    *,
    tenant_id: str = "tenant-w1b",
    farm_id: str = "farm-w1b",
    plot_id: str = "plot-w1b",
    geometry_hash: str = "geom-w1b-001",
    worldline_root: Optional[Path] = None,
    with_composites: bool = False,
    with_real_scene: bool = False,
    band_paths: Optional[Dict[str, str]] = None,
    is_background_run: bool = False,
    valid_time: Optional[str] = None,
    knowledge_cutoff_time: Optional[str] = None,
) -> Dict[str, Any]:
    ns = PlotNamespace(tenant_id=tenant_id, farm_id=farm_id, plot_id=plot_id)
    l0_pkgs: Dict[str, Any] = {}
    if with_real_scene:
        bp = band_paths or {}
        if not bp:
            import tempfile
            import numpy as np

            tmp_band_dir = Path(tempfile.gettempdir()) / "asmae_w1b_shared_bands"
            tmp_band_dir.mkdir(parents=True, exist_ok=True)
            for fname in ("b04.npz", "b08.npz", "scl.npz"):
                fpath = tmp_band_dir / fname
                if not fpath.exists():
                    np.savez_compressed(fpath, data=np.ones((4, 4), dtype=np.float32))
                bp[fname] = str(fpath)
        l0_pkgs["asmae_sentinel2_real"] = [
            {
                "scene_id": "S2A_REAL_SCENE_001",
                "sensor": "S2",
                "acquisition_time": "2026-08-10T10:15:00+00:00",
                "crs": "EPSG:32631",
                "transform": [10.0, 0.0, 480000.0, 0.0, -10.0, 4040000.0],
                "width": 4,
                "height": 4,
                "band_refs": {"B04": bp["b04.npz"], "B08": bp["b08.npz"]},
                "mask_refs": {"SCL": bp["scl.npz"]},
                "qa_score": 0.95,
                "valid_fraction": 0.95,
                "real_provider_product": True,
                "source_reality": "real_raster",
                "product_binding": "cdse_stac_v1",
                "provider_product_id": "S2A_MSIL2A_20260810_PROD",
                "binding_proof": {"provider": "cdse", "digest": "abc123"},
            }
        ]
    composites = (
        {
            "NDVI": {
                "pixel_array": [[0.55, 0.58], [0.60, 0.62]],
                "grid_spec": {
                    "crs": "EPSG:32631",
                    "transform": [10.0, 0.0, 480000.0, 0.0, -10.0, 4040000.0],
                },
            }
        }
        if with_composites
        else {}
    )
    ctx: Dict[str, Any] = {
        "plot_namespace": {
            "tenant_id": ns.tenant_id,
            "farm_id": ns.farm_id,
            "plot_id": ns.plot_id,
        },
        "tenant_id": ns.tenant_id,
        "farm_id": ns.farm_id,
        "plot_id": ns.plot_id,
        "worldline_namespace": ns.farm_id,
        "geometry_hash": geometry_hash,
        "polygon_geojson": {
            "type": "Polygon",
            "coordinates": [
                [
                    [2.65, 36.50],
                    [2.66, 36.50],
                    [2.66, 36.51],
                    [2.65, 36.51],
                    [2.65, 36.50],
                ]
            ],
        },
        "start_date": "2026-08-01",
        "end_date": "2026-08-10",
        "layer0_source_packages": l0_pkgs,
        "raster_composites": composites,
        "plot_timeseries": [
            {
                "timestamp": "2026-08-09T10:00:00+00:00",
                "ndvi": 0.56,
                "data_status": "observed",
            }
        ],
        "is_background_run": is_background_run,
        "source_policy": "satellite",
    }
    if worldline_root is not None:
        ctx["worldline_root"] = str(worldline_root)
    if valid_time is not None:
        ctx["observation_valid_time"] = valid_time
        ctx["valid_time"] = valid_time
    if knowledge_cutoff_time is not None:
        ctx["knowledge_cutoff_time"] = knowledge_cutoff_time
    return ctx


def _make_fake_engine_output(
    *,
    plot_id: str,
    run_id: str,
    geometry_hash: str,
    tenant_id: str = "tenant-w1b",
    farm_id: str = "farm-w1b",
    production_usable: bool = True,
    with_rasters: bool = True,
    as_of: str = "2026-08-10T00:00:00+00:00",
) -> ASMAEOutput:
    raster_maps = (
        {"vigor": [[0.61, 0.63], [0.64, 0.66]], "canopy_water": [[0.42, 0.44], [0.43, 0.45]]}
        if with_rasters
        else {}
    )
    uncertainty_maps = (
        {"vigor": [[0.04, 0.04], [0.05, 0.05]]} if with_rasters else {}
    )
    authority = "PRODUCTION" if production_usable else "DIAGNOSTIC"
    availability = "FULL_SPATIAL_1M" if with_rasters else "PARTIAL_PLOT_POSTERIOR"
    posterior = {
        "vigor": {"mean": 0.635, "std": 0.045, "ci95": [0.55, 0.72]},
        "canopy_water": {"mean": 0.435, "std": 0.03, "ci95": [0.38, 0.49]},
    }
    support_ledger = {
        "vigor": {
            "state": "vigor",
            "support_status": "assimilated" if with_rasters else "temporally_conditioned",
            "spatial_support": "microzone_1m" if with_rasters else "plot_level_only",
            "accepted_updates": 2 if with_rasters else 0,
            "source_nodes": ["S2A_REAL_SCENE_001"] if with_rasters else [],
        }
    }
    plot_state_art = build_plot_state_artifact(
        plot_id=plot_id,
        run_id=run_id,
        as_of=as_of,
        availability=availability,
        authority=authority,
        posterior=posterior,
        support_ledger=support_ledger,
        production_usable=production_usable,
        current_spatial_assimilation=with_rasters,
        geometry_hash=geometry_hash,
        evidence_hash="ev-hash-01",
        spatial_evidence_cutoff="2026-08-10T10:15:00+00:00",
    )
    return ASMAEOutput(
        plot_id=plot_id,
        run_id=run_id,
        generated_at=datetime(2026, 8, 10, 12, 0, 0, tzinfo=timezone.utc),
        resolution_decision=ResolutionDecision(
            candidate_resolutions_tested_m=[10, 5, 2.5, 1],
            selected_effective_resolution_m=1 if with_rasters else 10,
            selected_visual_resolution_m=1 if with_rasters else 10,
            safe_for_1m_claim=bool(production_usable and with_rasters),
        ),
        raster_maps=raster_maps,
        uncertainty_maps=uncertainty_maps,
        confidence_maps={"vigor": [[0.92, 0.91], [0.90, 0.93]]} if with_rasters else {},
        weak_labels=[{"label": "vigorous_canopy", "confidence": 0.9}] if production_usable else [],
        certification=ASMAECertification(
            plot_id=plot_id,
            certification_level="certified" if production_usable else "provisional",
            max_certified_resolution_m=1 if production_usable else 10,
            retro_score=0.88,
        ),
        diagnostics={
            "scene_stack_mode": "real_scenes" if with_rasters else "no_scenes",
            "scene_count": 2 if with_rasters else 0,
            "current_spatial_assimilation": with_rasters,
            "spatial_raster_available": with_rasters,
            "scientific_production_usable": production_usable,
            "production_usable": production_usable,
            "layer1_export_allowed": production_usable,
            "state_update_allowed": production_usable,
            "weak_label_export_allowed": production_usable,
            "prescription_driver_allowed": production_usable,
            "visual_allowed": True,
            "diagnostic_only": not production_usable,
            "state_availability": availability,
            "authority_level": authority,
            "posterior_available": True,
            "state_summary": {
                "vigor_mean": 0.635,
                "canopy_water_mean": 0.435,
                "salinity_stress_mean": 0.05,
            },
            "trust_summary": {
                "confidence_mean": 0.91,
                "uncertainty_mean": 0.045,
                "bma_status": "converged" if with_rasters else "unavailable",
                "bma_disagreement": 0.02,
            },
        },
        provenance={"completed_at": "2026-08-10T12:00:00+00:00"},
        grid_spec={"crs": "EPSG:32631", "width": 2, "height": 2},
        asmae_evidence_state={
            "production_usable": production_usable,
            "diagnostic_only": not production_usable,
            "authority": "production" if production_usable else "diagnostic",
            "authority_level": authority,
            "state_availability": availability,
            "posterior_available": True,
            "current_spatial_assimilation": with_rasters,
            "spatial_raster_available": with_rasters,
            "state_update_allowed": production_usable,
            "layer1_export_allowed": production_usable,
            "prescription_driver_allowed": production_usable,
            "scientific_surface_allowed": production_usable,
            "current_1m_approval_allowed": production_usable and with_rasters,
            "visualization_allowed": True,
            "composite_advisory_allowed": True,
            "real_asmae_evidence": with_rasters,
            "spatial_posterior_available": with_rasters,
            "visual_fusion_allowed": True,
        },
        asmae_feature_pack={
            "feature_status": {
                "vigor": {
                    "usable_for_field_approval": production_usable,
                    "usable_for_advisory": True,
                },
                "canopy_water": {
                    "usable_for_field_approval": production_usable,
                    "usable_for_advisory": True,
                },
            }
        },
        asmae_proof={
            "authority_level": authority,
            "state_availability": availability,
            "authority_proof": {
                "final_authority": authority,
                "scientific_production_usable": production_usable,
                "production_authority_allowed": production_usable,
                "field_approval_allowed": production_usable,
                "prescription_driver_allowed": production_usable,
                "visual_authority_allowed": True,
                "visual_allowed": True,
            },
        },
        plot_state_artifact=plot_state_art,
        as_of=as_of,
        spatial_evidence_cutoff="2026-08-10T10:15:00+00:00",
        tenant_id=tenant_id,
        farm_id=farm_id,
        geometry_hash=geometry_hash,
    )


# =============================================================================
# Scenario 1 (V45-K / ASMAE-P2-001)
# =============================================================================


class TestScenario1UnregisteredDiagnosticAndQuickVisual:
    def test_s1_unregistered_background_standard_keeps_budget_no_pseudo_no_mode_mutation_and_publishes_diagnostic_only(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASMAE_ENABLED", "true")
        monkeypatch.setenv("ASMAE_DIAGNOSTIC_SHADOW_RUN_ENABLED", "true")
        monkeypatch.setenv("L10_ASMAE_SURFACES_ENABLED", "true")

        plot_id = "unregistered-diag-parcel-v45k"
        assert should_run_asmae_authority(plot_id) is False
        assert should_run_asmae_visual_shadow(plot_id) is True

        runner = ASMAERunner({"disable_job_recovery": True})
        captured_inputs = []
        recorded_obs: List[Dict[str, Any]] = []

        def forbid_pseudo(*_args, **_kwargs):
            raise AssertionError("_generate_pseudo_scenes must NEVER run in background standard mode")

        def forbid_quick_visual(*_args, **_kwargs):
            raise AssertionError("_serve_quick_visual must NEVER run for mode='standard'")

        monkeypatch.setattr(runner, "_generate_pseudo_scenes", forbid_pseudo)
        monkeypatch.setattr(runner, "_serve_quick_visual", forbid_quick_visual)

        orig_obs_record = observability_registry.record

        def spy_obs_record(**kwargs):
            recorded_obs.append(dict(kwargs))
            return orig_obs_record(**kwargs)

        monkeypatch.setattr(observability_registry, "record", spy_obs_record)

        def fake_engine_run(inp):
            captured_inputs.append(inp)
            # Simulate an engine output that claims scientific_production_usable=True;
            # runner must still enforce diagnostic-only because the parcel is unregistered.
            return _make_fake_engine_output(
                plot_id=inp.plot_id,
                run_id=inp.run_id,
                geometry_hash=inp.geometry_hash,
                tenant_id=inp.tenant_id,
                farm_id=inp.farm_id,
                production_usable=True,
                with_rasters=True,
            )

        monkeypatch.setattr(runner._engine, "run", fake_engine_run)

        context = _make_base_context(
            tenant_id="tenant-v45k",
            farm_id="farm-v45k",
            plot_id=plot_id,
            geometry_hash="geom-v45k-001",
            worldline_root=isolated_asmae_env["worldline_dir"],
            with_composites=True,
            with_real_scene=False,
            is_background_run=True,
        )

        result = runner.execute(plot_id, "run-v45k-bg-01", context, mode="standard")

        assert len(captured_inputs) == 1
        inp = captured_inputs[0]
        # Mode never mutated to quick_visual; pseudo scenes never injected.
        assert inp.mode == "standard"
        assert inp.is_pseudo is False
        assert not context.get("is_pseudo")
        assert "experimental_s2_proxy" not in inp.layer0_source_packages
        assert "experimental_s1_proxy" not in inp.layer0_source_packages
        assert result.get("quick_visual_source") is None

        # Keeps full standard budget (15000.0 ms, NOT quick_visual's 150.0 ms).
        asmae_obs = [rec for rec in recorded_obs if rec.get("step") == "asmae"]
        assert asmae_obs
        assert asmae_obs[-1]["mode"] == "standard"
        assert asmae_obs[-1]["budget_ms"] == pytest.approx(15000.0)

        # Diagnostic-only publication without production promotion.
        assert result["production_usable"] is False
        assert result["diagnostic_only"] is True
        assert result["state_update_allowed"] is False
        assert result["layer1_export_allowed"] is False
        assert result["weak_label_export_allowed"] is False
        assert result["prescription_driver_allowed"] is False
        assert result["weak_labels"] == []
        assert result["authority_level"] == "DIAGNOSTIC"
        assert result["snapshot_status"] == "published"

        loaded_snap = snapshot_store.load_latest_snapshot(
            plot_id,
            geometry_hash="geom-v45k-001",
            tenant_id="tenant-v45k",
            farm_id="farm-v45k",
        )
        assert loaded_snap is not None
        assert loaded_snap["production_usable"] is False
        assert loaded_snap["diagnostic_only"] is True
        assert loaded_snap["authority_level"] == "DIAGNOSTIC"

        wl = CanonicalWorldlineService(root=isolated_asmae_env["worldline_dir"])
        wl_event = wl.load_event(
            plot_id,
            result["worldline_event_id"],
            tenant_id="tenant-v45k",
            namespace="farm-v45k",
        )
        assert wl_event["authority"] in ("DIAGNOSTIC", "DIAGNOSTIC_ONLY", "DIAGNOSTIC_NO_STATE_UPDATE")
        assert wl_event["payload"]["plot_state_artifact"]["production_usable"] is False
        assert wl_event["payload"]["plot_state_artifact"]["authority_level"] == "DIAGNOSTIC"

    def test_s1_foreground_shadow_vs_background_standard_pseudo_scene_boundary(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASMAE_ENABLED", "true")
        monkeypatch.setenv("ASMAE_DIAGNOSTIC_SHADOW_RUN_ENABLED", "true")

        plot_id = "unregistered-shadow-boundary-v45k"
        runner = ASMAERunner({"disable_job_recovery": True})
        pseudo_calls = []

        def fake_pseudo(self_arg, p_id, r_id, composites, start_d, end_d):
            pseudo_calls.append((p_id, r_id))
            return {"experimental_s2_proxy": [], "experimental_s1_proxy": []}

        monkeypatch.setattr(ASMAERunner, "_generate_pseudo_scenes", fake_pseudo)
        monkeypatch.setattr(
            runner._engine,
            "run",
            lambda inp: _make_fake_engine_output(
                plot_id=inp.plot_id,
                run_id=inp.run_id,
                geometry_hash=inp.geometry_hash,
                production_usable=False,
                with_rasters=False,
            ),
        )

        # Foreground shadow on unregistered parcel -> pseudo scenes eligible
        ctx_shadow = _make_base_context(
            plot_id=plot_id,
            geometry_hash="geom-shadow-1",
            worldline_root=isolated_asmae_env["worldline_dir"],
            with_composites=True,
            is_background_run=False,
        )
        runner.execute(plot_id, "run-shadow-1", ctx_shadow, mode="shadow")
        assert len(pseudo_calls) == 1
        assert ctx_shadow.get("is_pseudo") is True

        # Background standard on same unregistered parcel -> pseudo scenes forbidden
        ctx_bg = _make_base_context(
            plot_id=plot_id,
            geometry_hash="geom-shadow-1",
            worldline_root=isolated_asmae_env["worldline_dir"],
            with_composites=True,
            is_background_run=True,
        )
        runner.execute(plot_id, "run-bg-std-1", ctx_bg, mode="standard")
        assert len(pseudo_calls) == 1
        assert not ctx_bg.get("is_pseudo")

    def test_s1_foreground_quick_visual_returns_truthful_immediate_response(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASMAE_ENABLED", "true")
        monkeypatch.setenv("ASMAE_DIAGNOSTIC_SHADOW_RUN_ENABLED", "true")
        monkeypatch.setenv("L10_ASMAE_SURFACES_ENABLED", "true")

        plot_id = "unregistered-quick-visual-v45k"
        runner = ASMAERunner({"disable_job_recovery": True})

        def forbid_engine_run(*_args, **_kwargs):
            raise AssertionError("quick_visual must never execute full spatial engine")

        def forbid_pseudo(*_args, **_kwargs):
            raise AssertionError("quick_visual must never inject pseudo scenes")

        monkeypatch.setattr(runner._engine, "run", forbid_engine_run)
        monkeypatch.setattr(runner, "_generate_pseudo_scenes", forbid_pseudo)
        monkeypatch.setattr(background_jobs, "spawn_worker", lambda _p: True)

        # 1) No spatial scene -> immediate truthful resilient_plot_state + not_eligible refresh_job
        ctx_no_scene = _make_base_context(
            tenant_id="tenant-qv",
            farm_id="farm-qv",
            plot_id=plot_id,
            geometry_hash="geom-qv-1",
            with_composites=True,
            with_real_scene=False,
            is_background_run=False,
        )
        res_no_scene = runner.execute(
            plot_id, "run-qv-1", ctx_no_scene, mode="quick_visual"
        )
        assert res_no_scene["quick_visual_source"] == "resilient_plot_state"
        assert res_no_scene["snapshot_status"] == "missing"
        assert res_no_scene["raster_maps"] == {}
        assert res_no_scene["production_usable"] is False
        assert res_no_scene["diagnostic_only"] is True
        assert res_no_scene["refresh_job"]["status"] == "not_eligible"
        assert res_no_scene["refresh_job"]["job_id"] is None

        # 2) Real spatial scene present -> immediate resilient_plot_state + queued background job
        ctx_with_scene = _make_base_context(
            tenant_id="tenant-qv",
            farm_id="farm-qv",
            plot_id=plot_id,
            geometry_hash="geom-qv-1",
            with_real_scene=True,
            is_background_run=False,
        )
        res_queued = runner.execute(
            plot_id, "run-qv-2", ctx_with_scene, mode="quick_visual"
        )
        assert res_queued["quick_visual_source"] == "resilient_plot_state"
        assert res_queued["snapshot_status"] == "missing"
        assert res_queued["production_usable"] is False
        assert res_queued["diagnostic_only"] is True
        assert res_queued["refresh_job"]["status"] == "queued"
        assert res_queued["refresh_job"]["job_id"]

    def test_s1_orchestrator_v2_does_not_report_not_eligible_as_queued(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from layer0 import runner as short_l0_runner
        from layer0.data_gateway import broker as short_broker
        from layer0.providers import asmae_scene_fetcher as short_fetcher
        from services.agribrain.layer0.runner import Layer0Runner, Layer0RunnerOutput
        from services.agribrain.orchestrator_v2 import pre_asmae_layer2a as pre_l2a
        from services.agribrain.orchestrator_v2 import runner as orch_runner
        from services.agribrain.orchestrator_v2.intents import Intent
        from services.agribrain.orchestrator_v2.registry import LayerId
        from services.agribrain.orchestrator_v2.schema import OrchestratorInput
        from services.agribrain.layer05_asmae.history import archive_metrics_store
        from services.agribrain.world_model import canonical_worldline as cw_mod

        monkeypatch.setenv("ASMAE_ENABLED", "true")
        monkeypatch.setenv("ASMAE_DIAGNOSTIC_SHADOW_RUN_ENABLED", "true")
        monkeypatch.setattr(
            cw_mod,
            "CANONICAL_WORLDLINE_ROOT",
            isolated_asmae_env["worldline_dir"],
        )
        metrics_lookup_calls: List[Dict[str, Any]] = []

        def _fake_metrics_info(
            _self,
            plot_id: str,
            geometry_hash: Optional[str] = None,
            *,
            tenant_id: Optional[str] = None,
            farm_id: Optional[str] = None,
        ):
            metrics_lookup_calls.append(
                {
                    "plot_id": plot_id,
                    "geometry_hash": geometry_hash,
                    "tenant_id": tenant_id,
                    "farm_id": farm_id,
                }
            )
            return None

        monkeypatch.setattr(
            archive_metrics_store.ArchiveMetricsStore,
            "get_latest_metrics_info",
            _fake_metrics_info,
        )
        try:
            from layer05_asmae.history import archive_metrics_store as short_ams
        except ImportError:
            short_ams = None
        if short_ams is not None and short_ams is not archive_metrics_store:
            monkeypatch.setattr(
                short_ams.ArchiveMetricsStore,
                "get_latest_metrics_info",
                _fake_metrics_info,
            )
        for mod_broker in (short_broker,):
            monkeypatch.setattr(mod_broker, "get", lambda *_a, **_kw: {})
        monkeypatch.setattr(
            "services.agribrain.layer0.data_gateway.broker.get",
            lambda *_a, **_kw: {},
        )
        for fetcher_mod in (short_fetcher,):
            monkeypatch.setattr(fetcher_mod, "fetch_asmae_s2_scene_stack", lambda *_a, **_kw: [])
            monkeypatch.setattr(fetcher_mod, "fetch_asmae_s1_scene_stack", lambda *_a, **_kw: [])
            monkeypatch.setattr(fetcher_mod, "fetch_experimental_composite_s2_stack", lambda *_a, **_kw: [])
            monkeypatch.setattr(fetcher_mod, "fetch_experimental_composite_s1_stack", lambda *_a, **_kw: [])
        monkeypatch.setattr(
            "services.agribrain.layer0.providers.asmae_scene_fetcher.fetch_asmae_s2_scene_stack",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            "services.agribrain.layer0.providers.asmae_scene_fetcher.fetch_asmae_s1_scene_stack",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            "services.agribrain.layer0.providers.asmae_scene_fetcher.fetch_experimental_composite_s2_stack",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            "services.agribrain.layer0.providers.asmae_scene_fetcher.fetch_experimental_composite_s1_stack",
            lambda *_a, **_kw: [],
        )
        fake_l0_run = lambda _self, inp: short_l0_runner.Layer0RunnerOutput(
            plot_id=inp.plot_id,
            geometry_hash=inp.geometry_hash,
            geometry_version=1,
            layer0_source_packages={},
            layer0_state_package=None,
        )
        monkeypatch.setattr(short_l0_runner.Layer0Runner, "run", fake_l0_run)
        monkeypatch.setattr(
            Layer0Runner,
            "run",
            lambda _self, inp: Layer0RunnerOutput(
                plot_id=inp.plot_id,
                geometry_hash=inp.geometry_hash,
                geometry_version=1,
                layer0_source_packages={},
                layer0_state_package=None,
            ),
        )
        crop_digest = hashlib.sha256(b"crop-post-v45k").hexdigest()
        phen_digest = hashlib.sha256(b"phen-post-v45k").hexdigest()
        monkeypatch.setattr(
            "services.agribrain.layer2_veg_int.crop_posterior.infer_crop_posterior",
            lambda **_kwargs: {
                "content_hash": crop_digest,
                "lineage_id": "crop-lin-1",
                "generated_at": "2026-08-10T00:00:00+00:00",
                "authority": "DIAGNOSTIC",
                "declared_crop_normalized": "wheat",
                "crop_group_posterior": {"cereal": 0.9},
            },
        )
        monkeypatch.setattr(
            pre_l2a,
            "commit_crop_posterior_worldline",
            lambda *_a, **_kw: {"event_id": "crop-wl-ev-1"},
        )
        monkeypatch.setattr(
            pre_l2a,
            "build_pre_asmae_layer2a_input",
            lambda inp, *_a, **_kw: SimpleNamespace(inputs=inp),
        )
        monkeypatch.setattr(
            pre_l2a,
            "run_pre_asmae_layer2a",
            lambda bundle: SimpleNamespace(
                bundle=bundle,
                asmae_context={
                    "phenology_posterior": {
                        "content_hash": phen_digest,
                        "effective_at": "2026-08-10T00:00:00+00:00",
                        "authority": "DIAGNOSTIC",
                    }
                },
            ),
        )
        monkeypatch.setattr(
            pre_l2a,
            "commit_phenology_posterior_worldline",
            lambda *_a, **_kw: {"event_id": "phen-wl-ev-1"},
        )

        captured_records: List[Dict[str, Any]] = []

        def fake_l1_run(
            inputs_arg, l0_out, raster_comp, asmae_out, asmae_run_rec, progress_cb=None
        ):
            captured_records.append(dict(asmae_run_rec or {}))
            ctx_pkg = SimpleNamespace(evidence_items=[])
            return SimpleNamespace(
                _context_package=ctx_pkg,
                static={},
                plot_timeseries=[],
                asmae_run_record=dict(asmae_run_rec or {}),
            )

        monkeypatch.setattr(
            orch_runner,
            "_safe_run",
            lambda lid, *args, progress_cb=None: orch_runner.LayerResult(
                layer_id=lid,
                status=orch_runner.LayerStatus.OK,
                output=fake_l1_run(*args, progress_cb=progress_cb),
            )
            if lid == LayerId.L1
            else orch_runner.LayerResult(layer_id=lid, status=orch_runner.LayerStatus.OK, output={}),
        )

        orch_inputs = OrchestratorInput(
            plot_namespace=PlotNamespace("tenant-orch", "farm-orch", "plot-orch-not-elig"),
            geometry_hash="geom-orch-001",
            date_range={"start": "2026-08-01", "end": "2026-08-10"},
            crop_config={"crop_type": "wheat"},
            operational_context={
                "asmae_mode": "standard",
                "lat": 36.5,
                "lng": 2.65,
                "polygon_coords": [(2.65, 36.5), (2.66, 36.5), (2.66, 36.51)],
                "raster_composites": {"NDVI": {}},
            },
        )
        orch_runner.run_orchestrator(orch_inputs, intent=Intent.DATA_QUERY)

        assert len(captured_records) == 2
        rec = captured_records[-1]
        assert rec["status"] == "not_eligible"
        assert rec["status"] != "queued"
        assert rec["job_id"] is None
        assert rec["failure_code"] == "NOT_ELIGIBLE_NO_EXECUTABLE_SPATIAL_SCENE"
        assert rec["acquisition_required"] is True
        assert any(
            c["plot_id"] == "plot-orch-not-elig"
            and c["tenant_id"] == "tenant-orch"
            and c["farm_id"] == "farm-orch"
            and c["geometry_hash"] == "geom-orch-001"
            for c in metrics_lookup_calls
        )


# =============================================================================
# Scenario 2 (V45-L / ASMAE-P2-002, ASMAE-P2-007, OP-P7-003)
# =============================================================================


class TestScenario2ConcurrencyLocksAndRecovery:
    def test_s2_two_concurrent_processes_stale_reserving_takeover_atomic_winner_launches_loser_deduplicates(
        self, isolated_asmae_env, tmp_path: Path
    ) -> None:
        jobs_dir = isolated_asmae_env["jobs_dir"]
        ns = PlotNamespace("tenant-s2", "farm-s2", "plot-s2-race")
        context, _ = prepare_capability_execution_context(
            _make_base_context(
                tenant_id=ns.tenant_id,
                farm_id=ns.farm_id,
                plot_id=ns.plot_id,
                geometry_hash="geom-s2-race-01",
                with_real_scene=True,
            )
        )
        config = {"disable_job_recovery": True}
        identity = build_job_identity(ns, context, config)
        job_id = scientific_job_id(identity)
        job_path = jobs_dir / f"{job_id}.job.json"
        manifest_path = jobs_dir / f"{job_id}.manifest.json"

        stale_ts = (
            datetime.now(timezone.utc)
            - timedelta(seconds=background_jobs.RESERVATION_STALE_SECONDS + 15)
        ).isoformat()
        stale_reservation = {
            "job_id": job_id,
            "plot_namespace": {
                "tenant_id": ns.tenant_id,
                "farm_id": ns.farm_id,
                "plot_id": ns.plot_id,
            },
            "tenant_id": ns.tenant_id,
            "farm_id": ns.farm_id,
            "plot_id": ns.plot_id,
            "run_id": f"ASMAE-RUN-{job_id}",
            "request_lineage_id": "req-stale-0",
            "status": "reserving",
            "stage": "identity_reserved",
            "reservation_owner_token": "dead-owner-token",
            "reservation_generation": 1,
            "created_at": stale_ts,
            "updated_at": stale_ts,
            "scientific_identity": identity,
            "manifest_ref": manifest_path.name,
            "revision": 0,
        }
        background_jobs._atomic_json(job_path, stale_reservation)

        worker_script = tmp_path / "stale_takeover_worker.py"
        worker_script.write_text(
            "\n".join(
                [
                    "import json, sys, time",
                    "from pathlib import Path",
                    "from services.agribrain.common.plot_namespace import PlotNamespace",
                    "from services.agribrain.layer05_asmae import background_jobs",
                    "jobs_dir = Path(sys.argv[1])",
                    "run_id = sys.argv[2]",
                    "ready_file = Path(sys.argv[3])",
                    "go_file = Path(sys.argv[4])",
                    "ctx = json.loads(Path(sys.argv[5]).read_text(encoding='utf-8'))",
                    "background_jobs.JOBS_DIR = jobs_dir",
                    "spawn_calls = []",
                    "def fake_spawn(jp):",
                    "    spawn_calls.append(str(jp))",
                    "    return True",
                    "background_jobs.spawn_worker = fake_spawn",
                    "ready_file.write_text('ready', encoding='utf-8')",
                    "while not go_file.exists():",
                    "    time.sleep(0.005)",
                    "ns = PlotNamespace('tenant-s2', 'farm-s2', 'plot-s2-race')",
                    "res = background_jobs.enqueue_standard_job(ns, run_id, ctx, {'disable_job_recovery': True})",
                    "print(json.dumps({'result': res, 'spawn_count': len(spawn_calls)}))",
                ]
            ),
            encoding="utf-8",
        )
        ctx_file = tmp_path / "race_ctx.json"
        ctx_file.write_text(json.dumps(context, default=str), encoding="utf-8")

        ready1 = tmp_path / "ready1.flag"
        ready2 = tmp_path / "ready2.flag"
        go_file = tmp_path / "go.flag"

        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(REPO_ROOT), str(AGRIBRAIN_ROOT), env.get("PYTHONPATH", "")]
        )
        p1 = subprocess.Popen(
            [sys.executable, str(worker_script), str(jobs_dir), "req-race-1", str(ready1), str(go_file), str(ctx_file)],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        p2 = subprocess.Popen(
            [sys.executable, str(worker_script), str(jobs_dir), "req-race-2", str(ready2), str(go_file), str(ctx_file)],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not (ready1.exists() and ready2.exists()):
            time.sleep(0.01)
        assert ready1.exists() and ready2.exists()
        go_file.write_text("go", encoding="utf-8")

        out1, err1 = p1.communicate(timeout=20)
        out2, err2 = p2.communicate(timeout=20)
        assert p1.returncode == 0, err1
        assert p2.returncode == 0, err2

        r1 = json.loads(out1.strip().splitlines()[-1])
        r2 = json.loads(out2.strip().splitlines()[-1])

        assert r1["result"]["job_id"] == job_id
        assert r2["result"]["job_id"] == job_id
        assert r1["result"]["status"] == "queued"
        assert r2["result"]["status"] == "queued"

        # Exactly one process wins takeover & spawns; loser deduplicates.
        assert r1["spawn_count"] + r2["spawn_count"] == 1
        assert sorted([bool(r1["result"]["deduplicated"]), bool(r2["result"]["deduplicated"])]) == [False, True]

        persisted = json.loads(job_path.read_text(encoding="utf-8"))
        assert persisted["status"] == "queued"
        assert persisted["reservation_generation"] >= 2
        assert persisted.get("manifest_hash")
        assert manifest_path.exists()

    def test_s2_reservation_fence_leaselost_retries_and_deduplicates(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs_dir = isolated_asmae_env["jobs_dir"]
        ns = PlotNamespace("tenant-fence", "farm-fence", "plot-fence")
        context, _ = prepare_capability_execution_context(
            _make_base_context(
                tenant_id=ns.tenant_id,
                farm_id=ns.farm_id,
                plot_id=ns.plot_id,
                geometry_hash="geom-fence-01",
                with_real_scene=True,
            )
        )
        config = {"disable_job_recovery": True}
        identity = build_job_identity(ns, context, config)
        job_id = scientific_job_id(identity)
        job_path = jobs_dir / f"{job_id}.job.json"
        manifest_path = jobs_dir / f"{job_id}.manifest.json"
        stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
        background_jobs._atomic_json(
            job_path,
            {
                "job_id": job_id,
                "plot_namespace": {"tenant_id": ns.tenant_id, "farm_id": ns.farm_id, "plot_id": ns.plot_id},
                "tenant_id": ns.tenant_id,
                "farm_id": ns.farm_id,
                "plot_id": ns.plot_id,
                "run_id": f"ASMAE-RUN-{job_id}",
                "status": "reserving",
                "reservation_owner_token": "old-token",
                "reservation_generation": 1,
                "created_at": stale_ts,
                "updated_at": stale_ts,
                "scientific_identity": identity,
                "manifest_ref": manifest_path.name,
                "revision": 0,
            },
        )

        # Simulate a second winner finishing publication while process A was writing manifest
        orig_write_manifest = background_jobs.write_job_manifest
        hijacked = {"done": False}

        def hijack_during_manifest(*args, **kwargs):
            res = orig_write_manifest(*args, **kwargs)
            if not hijacked["done"]:
                hijacked["done"] = True
                background_jobs._update_job(
                    job_path,
                    status="queued",
                    stage="manifest_persisted",
                    manifest_hash=res["manifest_hash"],
                    scientific_identity=identity,
                    reservation_owner_token="winner-B-token",
                    reservation_generation=99,
                    worker_contract_version=JOB_RUNNER_CONTRACT_VERSION,
                )
            return res

        monkeypatch.setattr(background_jobs, "write_job_manifest", hijack_during_manifest)
        spawns = []
        monkeypatch.setattr(background_jobs, "spawn_worker", lambda p: spawns.append(p) or True)

        out = background_jobs.enqueue_standard_job(ns, "req-loser", context, config)
        assert out["job_id"] == job_id
        assert out["status"] == "queued"
        assert out["deduplicated"] is True
        assert spawns == []

    def test_s2_stalled_lock_owner_cannot_unlink_replacement_owners_lockfile(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs_dir = isolated_asmae_env["jobs_dir"]
        job_path = jobs_dir / ("c" * 24 + ".job.json")
        background_jobs._atomic_json(
            job_path,
            {
                "job_id": "c" * 24,
                "plot_id": "plot-lock-test",
                "run_id": "run-lock-test",
                "status": "running",
                "lease_expires_at": (
                    datetime.now(timezone.utc) - timedelta(seconds=10)
                ).isoformat(),
            },
        )

        # 1) _record_lock owner-verified release
        write_lock = job_path.with_name(job_path.name + ".write.lock")
        entered_a = threading.Event()
        replaced_by_b = threading.Event()
        b_token_seen: List[str] = []

        def owner_a():
            with background_jobs._record_lock(job_path, timeout_seconds=5.0):
                entered_a.set()
                assert replaced_by_b.wait(timeout=5.0)
            # Exiting stalled owner A context must NOT remove B's write lock!

        t_a = threading.Thread(target=owner_a)
        t_a.start()
        assert entered_a.wait(timeout=5.0)

        # Age A's lockfile past LEASE_SECONDS so B steals it legitimately
        stale_mtime = time.time() - background_jobs.LEASE_SECONDS - 5
        os.utime(write_lock, (stale_mtime, stale_mtime))

        with background_jobs._record_lock(job_path, timeout_seconds=5.0):
            b_token = write_lock.read_text(encoding="utf-8").strip()
            b_token_seen.append(b_token)
            replaced_by_b.set()
            t_a.join(timeout=5.0)
            assert write_lock.exists()
            assert write_lock.read_text(encoding="utf-8").strip() == b_token

        assert not write_lock.exists()

        # 2) Worker _claim / _release_claim owner-verified release
        old_claim = background_jobs._claim(job_path)
        assert old_claim is not None
        os.utime(old_claim.path, (stale_mtime, stale_mtime))
        new_claim = background_jobs._claim(job_path)
        assert new_claim is not None
        assert new_claim.token != old_claim.token

        background_jobs._release_claim(old_claim)
        assert new_claim.path.exists()
        assert json.loads(new_claim.path.read_text(encoding="utf-8"))["claim_token"] == new_claim.token
        background_jobs._release_claim(new_claim)
        assert not new_claim.path.exists()

        # 3) supervise_job cleanup only unlinks lockfile if pid == child.pid
        sup_job_path = jobs_dir / ("d" * 24 + ".job.json")
        background_jobs._atomic_json(
            sup_job_path,
            {
                "job_id": "d" * 24,
                "plot_id": "plot-sup",
                "run_id": "run-sup",
                "status": "queued",
                "launch_token": "lt-1",
                "manifest_ref": ("d" * 24 + ".manifest.json"),
            },
        )
        sup_lock = sup_job_path.with_suffix(".lock")
        sup_lock.write_text(
            json.dumps({"pid": 999999, "claim_token": "replacement-owner"}),
            encoding="utf-8",
        )

        class FakeChild:
            pid = 111111
            returncode = 1

            def poll(self):
                return 1

            def wait(self, timeout=None):
                return 1

            def terminate(self):
                pass

            def kill(self):
                pass

        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: FakeChild())
        monkeypatch.setattr(background_jobs.bounded_executor, "on_worker_completed", lambda *_a: None)
        background_jobs.supervise_job(sup_job_path, "lt-1")
        assert sup_lock.exists()
        assert json.loads(sup_lock.read_text(encoding="utf-8"))["claim_token"] == "replacement-owner"

    def test_s2_recover_pending_jobs_marks_superseded_true_so_latest_compatible_job_skips_it(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs_dir = isolated_asmae_env["jobs_dir"]
        ns = PlotNamespace("tenant-sup", "farm-sup", "plot-sup")
        geom = "geom-sup-001"
        cap_hash = "cap-hash-sup-001"

        old_time = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
        new_time = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()

        old_id = "e" * 24
        new_id = "f" * 24
        for jid, created, run_id in (
            (old_id, old_time, "run-old"),
            (new_id, new_time, "run-new"),
        ):
            background_jobs._atomic_json(
                jobs_dir / f"{jid}.job.json",
                {
                    "job_id": jid,
                    "plot_namespace": {"tenant_id": ns.tenant_id, "farm_id": ns.farm_id, "plot_id": ns.plot_id},
                    "tenant_id": ns.tenant_id,
                    "farm_id": ns.farm_id,
                    "plot_id": ns.plot_id,
                    "run_id": run_id,
                    "status": "stalled",
                    "manifest_hash": f"mhash-{jid}",
                    "geometry_hash": geom,
                    "worker_contract_version": JOB_RUNNER_CONTRACT_VERSION,
                    "scientific_identity": {
                        "geometry_hash": geom,
                        "capability_plan_hash": cap_hash,
                    },
                    "created_at": created,
                    "updated_at": created,
                    "revision": 1,
                },
            )

        monkeypatch.setattr(background_jobs, "spawn_worker", lambda _p: True)
        recovered = background_jobs.recover_pending_jobs(namespace=ns)
        assert recovered == 1

        old_rec = json.loads((jobs_dir / f"{old_id}.job.json").read_text(encoding="utf-8"))
        assert old_rec["status"] == "superseded"
        assert old_rec["superseded"] is True
        assert old_rec["superseded_by_job_id"] == new_id

        latest = background_jobs.latest_compatible_job(
            ns,
            geometry_hash=geom,
            capability_plan_hash=cap_hash,
            worker_contract_version=JOB_RUNNER_CONTRACT_VERSION,
        )
        assert latest is not None
        assert latest["job_id"] == new_id

        # Even if the newer job is marked status='superseded' without boolean flag,
        # latest_compatible_job still skips it.
        background_jobs._update_job(jobs_dir / f"{new_id}.job.json", status="superseded")
        assert (
            background_jobs.latest_compatible_job(
                ns,
                geometry_hash=geom,
                capability_plan_hash=cap_hash,
                worker_contract_version=JOB_RUNNER_CONTRACT_VERSION,
            )
            is None
        )

    def test_s2_validate_result_accepts_failed_spatial_fallback(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        payload = {"plot_id": "plot-fb-1", "tenant_id": "t1", "farm_id": "f1"}
        identity = {"geometry_hash": "geom-fb-1", "capability_plan_hash": "cap-fb-1"}

        # Must accept 'failed_spatial_fallback' without raising ManifestError
        background_jobs._validate_result(
            {
                "plot_id": "plot-fb-1",
                "status": "failed_spatial_fallback",
                "capability_plan_hash": "cap-fb-1",
                "diagnostics": {"failure_code": "SPATIAL_FALLBACK"},
            },
            payload,
            identity,
        )

        # Invalid status still rejected
        with pytest.raises(background_jobs.ManifestError):
            background_jobs._validate_result(
                {"plot_id": "plot-fb-1", "status": "bogus_status"},
                payload,
                identity,
            )

        # End-to-end in run_job: failed_spatial_fallback transitions durable job to failed
        jobs_dir = isolated_asmae_env["jobs_dir"]
        ns = PlotNamespace("tenant-fb", "farm-fb", "plot-fb-1")
        context, _ = prepare_capability_execution_context(
            _make_base_context(
                tenant_id=ns.tenant_id,
                farm_id=ns.farm_id,
                plot_id=ns.plot_id,
                geometry_hash="geom-fb-1",
                worldline_root=isolated_asmae_env["worldline_dir"],
                with_real_scene=True,
            )
        )
        full_identity = build_job_identity(ns, context, {"disable_job_recovery": True})
        job_id = scientific_job_id(full_identity)
        job_path, manifest_path = background_jobs._paths(job_id)
        manifest = write_job_manifest(
            manifest_path,
            job_id=job_id,
            plot_id=ns.plot_id,
            namespace=ns,
            run_id="run-fb-1",
            context=context,
            config={"disable_job_recovery": True},
            identity=full_identity,
        )
        background_jobs._atomic_json(
            job_path,
            {
                "job_id": job_id,
                "plot_namespace": {"tenant_id": ns.tenant_id, "farm_id": ns.farm_id, "plot_id": ns.plot_id},
                "tenant_id": ns.tenant_id,
                "farm_id": ns.farm_id,
                "plot_id": ns.plot_id,
                "run_id": "run-fb-1",
                "status": "queued",
                "launch_token": "lt-fb-1",
                "manifest_ref": manifest_path.name,
                "manifest_hash": manifest["manifest_hash"],
                "scientific_identity": full_identity,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "revision": 1,
            },
        )

        from services.agribrain.layer05_asmae import runner as runner_mod

        monkeypatch.setattr(
            runner_mod.ASMAERunner,
            "execute",
            lambda _self, **_kw: {
                "plot_id": ns.plot_id,
                "status": "failed_spatial_fallback",
                "reason": "SPATIAL_FALLBACK_DISALLOWED",
                "capability_plan_hash": full_identity["capability_plan_hash"],
                "diagnostics": {"failure_code": "SPATIAL_FALLBACK_DISALLOWED"},
            },
        )
        background_jobs.run_job(job_path, launch_token="lt-fb-1")
        final_rec = json.loads(job_path.read_text(encoding="utf-8"))
        assert final_rec["status"] == "failed"
        assert final_rec["result_status"] == "failed_spatial_fallback"

    def test_s2_recovery_leader_lock_filesystem_fallback_mutually_exclusive(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from services.agribrain.app import mongo_client

        monkeypatch.setattr(
            mongo_client,
            "get_db",
            lambda: (_ for _ in ()).throw(RuntimeError("mongo unavailable")),
        )

        # Sequential exclusion while active, re-acquisition after expiry
        assert background_jobs.acquire_recovery_leader_lock(lease_seconds=30) is True
        assert background_jobs.acquire_recovery_leader_lock(lease_seconds=30) is False

        lock_file = isolated_asmae_env["jobs_dir"] / ".recovery_leader.lock"
        data = json.loads(lock_file.read_text(encoding="utf-8"))
        data["lease_expires_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=5)
        ).isoformat()
        background_jobs._atomic_json(lock_file, data)

        # Concurrent multi-thread race on expired lock -> strictly 1 winner
        barrier = threading.Barrier(6)

        def racer() -> bool:
            barrier.wait(timeout=5.0)
            return background_jobs.acquire_recovery_leader_lock(lease_seconds=30)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _i: racer(), range(6)))

        assert results.count(True) == 1
        assert results.count(False) == 5

        # recover_all_pending_jobs skips when leader lock cannot be acquired
        spawn_calls = []
        monkeypatch.setattr(background_jobs, "spawn_worker", lambda p: spawn_calls.append(p) or True)
        assert background_jobs.recover_all_pending_jobs() == 0
        assert spawn_calls == []

    def test_s2_pid_alive_does_not_bypass_expires_at_lease_expiry(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs_dir = isolated_asmae_env["jobs_dir"]
        alive_pid = os.getpid()
        assert background_jobs.is_pid_alive(alive_pid) is True

        expired_ts = (datetime.now(timezone.utc) - timedelta(seconds=15)).isoformat()
        job_id = "1" * 24
        job_path = jobs_dir / f"{job_id}.job.json"
        ns = PlotNamespace("tenant-pid", "farm-pid", "plot-pid-alive")
        payload = {
            "job_id": job_id,
            "plot_namespace": {"tenant_id": ns.tenant_id, "farm_id": ns.farm_id, "plot_id": ns.plot_id},
            "tenant_id": ns.tenant_id,
            "farm_id": ns.farm_id,
            "plot_id": ns.plot_id,
            "run_id": "run-pid-alive",
            "status": "running",
            "stage": "scientific_execution",
            "worker_pid": alive_pid,
            "supervisor_pid": alive_pid,
            "lease_owner": f"pid:{alive_pid}",
            "lease_token": "tok-alive",
            "lease_generation": 2,
            "lease_expires_at": expired_ts,
            "manifest_ref": f"{job_id}.manifest.json",
            "manifest_hash": "mhash-pid-alive",
            "created_at": expired_ts,
            "updated_at": expired_ts,
            "revision": 2,
        }
        background_jobs._atomic_json(job_path, payload)

        # Even though PID is alive, expires_at <= now means lease IS expired
        assert background_jobs._lease_expired(payload) is True
        executor = background_jobs.BoundedJobExecutor()
        assert alive_pid not in executor.get_active_worker_pids()

        public = background_jobs.get_job_status(job_id)
        assert public is not None
        assert public["status"] == "stalled"

        spawned = []
        monkeypatch.setattr(background_jobs, "spawn_worker", lambda p: spawned.append(p) or True)
        assert background_jobs.recover_pending_jobs(namespace=ns) == 1
        assert spawned == [job_path]


# =============================================================================
# Scenario 3 (V45-M / CG-P3-001, CG-P3-010, ASMAE-P2-004, OP-P7-004)
# =============================================================================


class TestScenario3AuthorityRevocationStrictIdentityAndTelemetry:
    def test_s3_authority_revocation_after_cache_creation_demotes_all_nested_targets_preserving_hashes(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plot_id = "6a09d9e91dd0c7ed6fce7d50"  # registered plot for initial cache creation
        monkeypatch.setenv("ASMAE_ENABLED", "true")
        monkeypatch.setenv("L10_ASMAE_SURFACES_ENABLED", "true")

        runner = ASMAERunner({"disable_job_recovery": True})
        prod_perms = {
            "compute_allowed": True,
            "diagnostic_allowed": True,
            "advisory_allowed": True,
            "plot_state_publication_allowed": True,
            "production_authority_allowed": True,
            "visual_authority_allowed": True,
            "training_export_allowed": True,
            "permission_contract_version": "bc10.20r3",
            "authority_phase": "production",
            "rollout_state": "production",
        }
        monkeypatch.setattr(runner, "execution_permissions", lambda _pid: dict(prod_perms))
        monkeypatch.setattr(
            runner._engine,
            "run",
            lambda inp: _make_fake_engine_output(
                plot_id=inp.plot_id,
                run_id=inp.run_id,
                geometry_hash=inp.geometry_hash,
                tenant_id=inp.tenant_id,
                farm_id=inp.farm_id,
                production_usable=True,
                with_rasters=True,
            ),
        )

        ctx1 = _make_base_context(
            tenant_id="tenant-s3",
            farm_id="farm-s3",
            plot_id=plot_id,
            geometry_hash="geom-s3-001",
            worldline_root=isolated_asmae_env["worldline_dir"],
            with_real_scene=True,
        )
        fresh = runner.execute(plot_id, "run-s3-fresh", ctx1, mode="standard")
        assert fresh["cache_status"] == "miss"
        assert fresh["production_usable"] is True
        assert fresh["weak_labels"]
        assert fresh["asmae_feature_pack"]["feature_status"]["vigor"]["usable_for_field_approval"] is True
        orig_content_hash = fresh["output_content_hash"]
        orig_plot_state_sci_hash = fresh["plot_state_artifact"]["scientific_content_hash"]
        prod_projection_hash = fresh["served_projection_hash"]

        # Read disk cache JSON before revocation so we verify no in-place disk mutation
        cache_files = list(isolated_asmae_env["cache_dir"].glob("*.json"))
        assert len(cache_files) == 1
        disk_before = json.loads(cache_files[0].read_text(encoding="utf-8"))

        # Load real deserialized cached dict under production input identity
        ctx1_copy = copy.deepcopy(ctx1)
        ctx1_copy["_asmae_execution_permissions"] = dict(prod_perms)
        inp_prod = runner._build_input(plot_id, "run-s3-fresh", ctx1_copy, "standard")
        deserialized_prod = cache.deserialize_cached_asmae(
            inp_prod,
            tenant_id="tenant-s3",
            farm_id="farm-s3",
            worker_contract_version=JOB_RUNNER_CONTRACT_VERSION,
        )
        assert deserialized_prod is not None
        assert deserialized_prod["production_usable"] is True
        assert deserialized_prod["weak_labels"]

        # Now revoke production + visual + advisory authority after cache creation
        revoked_perms = {
            "compute_allowed": True,
            "diagnostic_allowed": True,
            "advisory_allowed": False,
            "plot_state_publication_allowed": True,
            "production_authority_allowed": False,
            "visual_authority_allowed": False,
            "training_export_allowed": True,  # must still be blocked without production
            "permission_contract_version": "bc10.20r3",
            "authority_phase": "diagnostic",
            "rollout_state": "revoked",
        }
        monkeypatch.setattr(runner, "execution_permissions", lambda _pid: dict(revoked_perms))

        # Exercise runner.execute cache-hit path serving the pre-existing production cache
        from services.agribrain.layer05_asmae import runner as runner_mod

        monkeypatch.setattr(
            runner_mod,
            "deserialize_cached_asmae",
            lambda _inp, **_kw: copy.deepcopy(deserialized_prod),
        )
        ctx2 = _make_base_context(
            tenant_id="tenant-s3",
            farm_id="farm-s3",
            plot_id=plot_id,
            geometry_hash="geom-s3-001",
            worldline_root=isolated_asmae_env["worldline_dir"],
            with_real_scene=True,
        )
        served = runner.execute(plot_id, "run-s3-hit-revoked", ctx2, mode="standard")
        assert served["cache_status"] == "hit"

        # 1) Immutable output_content_hash preserved, served_projection_hash distinct
        assert served["content_hash"] == orig_content_hash
        assert served["output_content_hash"] == orig_content_hash
        assert served["served_projection_hash"] != prod_projection_hash

        # 2) Top-level flags + weak_labels purged
        assert served["production_usable"] is False
        assert served["diagnostic_only"] is True
        assert served["state_update_allowed"] is False
        assert served["layer1_export_allowed"] is False
        assert served["weak_label_export_allowed"] is False
        assert served["prescription_driver_allowed"] is False
        assert served["visual_allowed"] is False
        assert served["advisory_allowed"] is False
        assert served["authority_level"] == "DIAGNOSTIC"
        assert served["weak_labels"] == []

        # 3) plot_state_artifact demoted, scientific_content_hash preserved
        psa = served["plot_state_artifact"]
        assert psa["production_usable"] is False
        assert psa["authority_level"] == "DIAGNOSTIC"
        assert psa["scientific_content_hash"] == orig_plot_state_sci_hash
        assert psa["content_hash"] == orig_plot_state_sci_hash

        # 4) ALL nested fields in asmae_evidence_state demoted
        ev = served["asmae_evidence_state"]
        assert ev["production_usable"] is False
        assert ev["diagnostic_only"] is True
        assert ev["authority"] == "diagnostic"
        assert ev["authority_level"] == "DIAGNOSTIC"
        assert ev["state_update_allowed"] is False
        assert ev["layer1_export_allowed"] is False
        assert ev["prescription_driver_allowed"] is False
        assert ev["scientific_surface_allowed"] is False
        assert ev["current_1m_approval_allowed"] is False
        assert ev["visualization_allowed"] is False
        assert ev["composite_advisory_allowed"] is False
        assert ev["real_asmae_evidence"] is False
        assert ev["spatial_posterior_available"] is False
        assert ev["visual_fusion_allowed"] is False

        # 5) ALL nested fields in diagnostics demoted
        diag = served["diagnostics"]
        assert diag["production_usable"] is False
        assert diag["layer1_export_allowed"] is False
        assert diag["state_update_allowed"] is False
        assert diag["weak_label_export_allowed"] is False
        assert diag["visual_allowed"] is False
        assert diag["diagnostic_only"] is True
        assert diag["prescription_driver_allowed"] is False
        assert diag["authority_level"] == "DIAGNOSTIC"
        assert diag["authority_resolution"]["resolved_on_serve"] is True
        assert diag["authority_resolution"]["rollout_state"] == "revoked"

        # 6) asmae_feature_pack.feature_status[*] demoted
        for feat_entry in served["asmae_feature_pack"]["feature_status"].values():
            assert feat_entry["usable_for_field_approval"] is False
            assert feat_entry["usable_for_advisory"] is False

        # 7) asmae_proof.authority_proof demoted
        assert served["asmae_proof"]["authority_level"] == "DIAGNOSTIC"
        ap = served["asmae_proof"]["authority_proof"]
        assert ap["final_authority"] == "DIAGNOSTIC"
        assert ap["production_authority_allowed"] is False
        assert ap["field_approval_allowed"] is False
        assert ap["prescription_driver_allowed"] is False
        assert ap["visual_allowed"] is False
        assert ap["served_projection_hash"] == served["served_projection_hash"]

        # Verify in-memory dict copy invariance directly
        cached_in_mem = copy.deepcopy(disk_before)
        cached_in_mem.pop("_asmae_cache_commit", None)
        snapshot_mem = copy.deepcopy(cached_in_mem)
        _ = runner._apply_execution_authority(cached_in_mem, revoked_perms)
        assert cached_in_mem == snapshot_mem

        # Disk cache entry remains untouched
        disk_after = json.loads(cache_files[0].read_text(encoding="utf-8"))
        assert disk_after == disk_before

    @pytest.mark.parametrize(
        "placeholder",
        ["f750290c", "g1", "e1", "default_plot", "default_tenant", ""],
    )
    def test_s3_missing_or_placeholder_identity_blocks_canonical_worldline_mutation(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch, placeholder: str
    ) -> None:
        wl_commits = []

        def forbid_commit(*args, **kwargs):
            wl_commits.append((args, kwargs))
            raise AssertionError("Canonical worldline mutation must be blocked on placeholder/missing identity")

        monkeypatch.setattr(CanonicalWorldlineService, "commit_event", forbid_commit)
        monkeypatch.setattr(CanonicalWorldlineService, "commit_asmae_result", forbid_commit)
        monkeypatch.setattr(CanonicalWorldlineService, "commit_proposal", forbid_commit)

        # 1) runner.execute standard publication blocks placeholder geometry / tenant / plot
        monkeypatch.setenv("ASMAE_ENABLED", "true")
        runner = ASMAERunner({"disable_job_recovery": True})
        monkeypatch.setattr(
            runner._engine,
            "run",
            lambda inp: _make_fake_engine_output(
                plot_id=inp.plot_id,
                run_id=inp.run_id,
                geometry_hash=inp.geometry_hash or "geom-valid",
                production_usable=False,
                with_rasters=True,
            ),
        )

        ctx = _make_base_context(
            tenant_id=placeholder if placeholder in ("default_tenant", "") else "tenant-valid",
            farm_id="farm-valid",
            plot_id=placeholder if placeholder == "default_plot" else "plot-valid-id",
            geometry_hash=placeholder if placeholder in ("f750290c", "g1", "e1", "") else "geom-valid",
            worldline_root=isolated_asmae_env["worldline_dir"],
            with_real_scene=True,
        )
        # Ensure runner executes rather than _disabled_response when plot_id==""
        eff_plot = ctx["plot_id"] or "plot-valid-id"
        if placeholder == "":
            ctx["tenant_id"] = ""
            ctx["plot_namespace"]["tenant_id"] = ""
        res = runner.execute(eff_plot, f"run-ph-{placeholder or 'empty'}", ctx, mode="standard")
        assert res["failure_lineage_incomplete"] is True
        assert str(res.get("worldline_publish_error", "")).startswith(
            "worldline_identity_incomplete:"
        )
        assert wl_commits == []

        # 2) background_jobs failure / lifecycle / evidence commit blocks placeholder identity
        job_id = "2" * 24
        job_path = isolated_asmae_env["jobs_dir"] / f"{job_id}.job.json"
        payload = {
            "job_id": job_id,
            "plot_id": eff_plot,
            "tenant_id": ctx["tenant_id"],
            "farm_id": "farm-valid",
            "geometry_hash": ctx["geometry_hash"],
            "run_id": "run-bg-ph",
            "manifest_hash": "mhash-ph",
        }
        background_jobs._atomic_json(job_path, payload)
        saved = {"context": ctx}

        status, ev_id = background_jobs._commit_job_failure_event(
            {"status": "error", "reason": "boom"},
            payload,
            saved,
            job_path=job_path,
        )
        assert status == "lineage_incomplete"
        assert ev_id is None
        assert background_jobs._commit_job_evidence(
            {"snapshot_id": "snap-1", "status": "success"}, payload, saved
        ) is None
        assert wl_commits == []
        # No placeholder directories created under worldline_dir
        assert not (isolated_asmae_env["worldline_dir"] / "default_tenant").exists()

    def test_s3_runner_failure_path_records_validation_ledger_without_name_error(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASMAE_ENABLED", "true")
        runner = ASMAERunner({"disable_job_recovery": True})

        def crash_engine(_inp):
            raise RuntimeError("synthetic_engine_crash")

        monkeypatch.setattr(runner._engine, "run", crash_engine)

        ledger_calls: List[Dict[str, Any]] = []
        monkeypatch.setattr(
            rollout_validation_ledger,
            "record_asmae_run",
            lambda rec, ledger_path=None: ledger_calls.append(dict(rec)) or rec,
        )

        # Case 1: valid geometry_hash
        ctx_valid = _make_base_context(
            tenant_id="tenant-fail",
            farm_id="farm-fail",
            plot_id="plot-fail-1",
            geometry_hash="geom-real-xyz",
            with_real_scene=True,
        )
        err_res = runner.execute("plot-fail-1", "run-fail-1", ctx_valid, mode="standard")
        assert err_res["status"] == "error"
        assert err_res["failure_lineage_incomplete"] is False
        assert len(ledger_calls) == 1
        assert ledger_calls[0]["execution_status"] == "failed"
        assert ledger_calls[0]["geometry_hash"] == "geom-real-xyz"
        assert ledger_calls[0]["failure_lineage_incomplete"] is False

        # Case 2: placeholder geometry_hash -> never emits 'f750290c', records incomplete lineage
        ctx_missing = _make_base_context(
            tenant_id="tenant-fail",
            farm_id="farm-fail",
            plot_id="plot-fail-1",
            geometry_hash="f750290c",
            with_real_scene=True,
        )
        err_res_2 = runner.execute("plot-fail-1", "run-fail-2", ctx_missing, mode="standard")
        assert err_res_2["status"] == "error"
        assert err_res_2["failure_lineage_incomplete"] is True
        assert err_res_2["failure_diagnostics"]["failure_lineage_incomplete"] is True
        assert len(ledger_calls) == 2
        assert ledger_calls[1]["geometry_hash"] == ""
        assert ledger_calls[1]["failure_lineage_incomplete"] is True

    def test_s3_cache_hit_artifact_instance_hash_matches_unified_formula(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASMAE_ENABLED", "true")
        runner = ASMAERunner({"disable_job_recovery": True})
        monkeypatch.setattr(
            runner._engine,
            "run",
            lambda inp: _make_fake_engine_output(
                plot_id=inp.plot_id,
                run_id=inp.run_id,
                geometry_hash=inp.geometry_hash,
                production_usable=True,
                with_rasters=True,
            ),
        )

        prod_perms = {
            "compute_allowed": True,
            "diagnostic_allowed": True,
            "advisory_allowed": True,
            "plot_state_publication_allowed": True,
            "production_authority_allowed": True,
            "visual_authority_allowed": True,
            "training_export_allowed": True,
            "permission_contract_version": "bc10.20r3",
            "authority_phase": "production",
            "rollout_state": "production",
        }
        monkeypatch.setattr(runner, "execution_permissions", lambda _pid: dict(prod_perms))

        ctx1 = _make_base_context(
            tenant_id="tenant-aih",
            farm_id="farm-aih",
            plot_id="plot-aih",
            geometry_hash="geom-aih-01",
            worldline_root=isolated_asmae_env["worldline_dir"],
            with_real_scene=True,
        )
        res1 = runner.execute("plot-aih", "run-aih-1", ctx1, mode="standard")
        assert res1["cache_status"] == "miss"

        expected_1 = compute_artifact_instance_hash(
            output_content_hash=res1["content_hash"],
            plot_id="plot-aih",
            run_id="run-aih-1",
            generated_at=res1["generated_at"],
            diagnostics=res1["diagnostics"],
            served_projection_hash=res1["served_projection_hash"],
        )
        assert res1["artifact_instance_hash"] == expected_1

        # Real cache hit with new run_id (engine.run must not be called on hit)
        monkeypatch.setattr(
            runner._engine,
            "run",
            lambda _inp: (_ for _ in ()).throw(AssertionError("cache hit expected")),
        )
        ctx2 = _make_base_context(
            tenant_id="tenant-aih",
            farm_id="farm-aih",
            plot_id="plot-aih",
            geometry_hash="geom-aih-01",
            worldline_root=isolated_asmae_env["worldline_dir"],
            with_real_scene=True,
        )
        res2 = runner.execute("plot-aih", "run-aih-2", ctx2, mode="standard")
        assert res2["cache_status"] == "hit"

        expected_2 = compute_artifact_instance_hash(
            output_content_hash=res2["content_hash"],
            plot_id="plot-aih",
            run_id="run-aih-2",
            generated_at=res2["original_generated_at"],
            diagnostics=res2["diagnostics"],
            served_projection_hash=res2["served_projection_hash"],
        )
        assert res2["artifact_instance_hash"] == expected_2
        assert res2["artifact_instance_hash"] != res1["artifact_instance_hash"]

        # Changing authority changes served_projection_hash and therefore artifact_instance_hash
        revoked_perms = dict(prod_perms, production_authority_allowed=False, rollout_state="revoked")
        revoked_served = runner._apply_execution_authority(res2, revoked_perms)
        assert revoked_served["served_projection_hash"] != res2["served_projection_hash"]
        revoked_aih = compute_artifact_instance_hash(
            output_content_hash=revoked_served["content_hash"],
            plot_id="plot-aih",
            run_id="run-aih-2",
            generated_at=revoked_served["original_generated_at"],
            diagnostics=revoked_served["diagnostics"],
            served_projection_hash=revoked_served["served_projection_hash"],
        )
        assert revoked_aih != res2["artifact_instance_hash"]

    def test_s3_telemetry_artifact_json_bytes_and_npz_bytes_read_actual_paths(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASMAE_ENABLED", "true")
        runner = ASMAERunner({"disable_job_recovery": True})
        monkeypatch.setattr(
            runner._engine,
            "run",
            lambda inp: _make_fake_engine_output(
                plot_id=inp.plot_id,
                run_id=inp.run_id,
                geometry_hash=inp.geometry_hash,
                production_usable=False,
                with_rasters=True,
            ),
        )

        ledger_records: List[Dict[str, Any]] = []
        orig_record = rollout_validation_ledger.record_asmae_run

        def spy_record(rec, ledger_path=None):
            ledger_records.append(dict(rec))
            return orig_record(rec, ledger_path=ledger_path)

        monkeypatch.setattr(rollout_validation_ledger, "record_asmae_run", spy_record)

        ctx = _make_base_context(
            tenant_id="tenant-tel",
            farm_id="farm-tel",
            plot_id="plot-tel",
            geometry_hash="geom-tel-01",
            worldline_root=isolated_asmae_env["worldline_dir"],
            with_real_scene=True,
        )
        res = runner.execute("plot-tel", "run-tel-1", ctx, mode="standard")
        assert res["cache_status"] == "miss"
        assert len(ledger_records) == 1

        rec = ledger_records[0]
        json_files = list(isolated_asmae_env["cache_dir"].glob("*.json"))
        npz_files = list(isolated_asmae_env["rasters_dir"].glob("*.npz"))
        assert len(json_files) == 1
        assert len(npz_files) == 1

        expected_json_bytes = json_files[0].stat().st_size
        expected_npz_bytes = npz_files[0].stat().st_size
        assert expected_json_bytes > 0
        assert expected_npz_bytes > 0
        assert rec["artifact_json_bytes"] == expected_json_bytes
        assert rec["artifact_npz_bytes"] == expected_npz_bytes
        assert rec["artifact_total_bytes"] == expected_json_bytes + expected_npz_bytes


# =============================================================================
# Scenario 4 (V45-N / ASMAE-SPATIAL-01, CG-P3-005)
# =============================================================================


class TestScenario4QuickVisualIsolationAndBitemporalCutoff:
    def test_s4_serve_quick_visual_rejects_cross_tenant_cross_farm_geometry_future_tk_and_incompatible_plan(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASMAE_ENABLED", "true")
        monkeypatch.setenv("ASMAE_DIAGNOSTIC_SHADOW_RUN_ENABLED", "true")
        monkeypatch.setenv("L10_ASMAE_SURFACES_ENABLED", "true")
        monkeypatch.setattr(background_jobs, "spawn_worker", lambda _p: True)

        runner = ASMAERunner({"disable_job_recovery": True})
        tenant_a = "tenant-s4-alpha"
        farm_a = "farm-s4-alpha"
        plot_id = "plot-s4-spatial"
        geom_g1 = "geom-s4-G1"
        geom_g2 = "geom-s4-G2"
        t_obs = "2026-08-10T00:00:00+00:00"
        k_pub = "2026-08-10T12:00:00+00:00"

        ctx_a = _make_base_context(
            tenant_id=tenant_a,
            farm_id=farm_a,
            plot_id=plot_id,
            geometry_hash=geom_g1,
            worldline_root=isolated_asmae_env["worldline_dir"],
            with_real_scene=True,
            valid_time=t_obs,
            knowledge_cutoff_time=k_pub,
        )
        prepared_a, plan_a = prepare_capability_execution_context(copy.deepcopy(ctx_a))
        plan_hash_a = plan_a.plan_hash()

        # Publish completed snapshot with non-empty raster_maps / surfaces
        snap_payload = {
            "status": "partial",
            "plot_id": plot_id,
            "run_id": "run-pub-s4",
            "tenant_id": tenant_a,
            "farm_id": farm_a,
            "geometry_hash": geom_g1,
            "valid_time": t_obs,
            "knowledge_cutoff_time": k_pub,
            "evidence_cutoff_at": k_pub,
            "spatial_evidence_cutoff": k_pub,
            "as_of": t_obs,
            "generated_at": k_pub,
            "content_hash": "content-s4-001",
            "production_usable": False,
            "diagnostic_only": True,
            "visual_allowed": True,
            "authority_level": "DIAGNOSTIC",
            "state_availability": "FULL_SPATIAL_1M",
            "posterior_available": True,
            "raster_maps": {"vigor": [[0.65, 0.72], [0.68, 0.70]]},
            "uncertainty_maps": {"vigor": [[0.04, 0.04], [0.05, 0.05]]},
            "layer10_surfaces": {"vigor_surface": [[0.65, 0.72], [0.68, 0.70]]},
            "diagnostics": {
                "current_spatial_assimilation": True,
                "spatial_raster_available": True,
                "state_availability": "FULL_SPATIAL_1M",
                "authority_level": "DIAGNOSTIC",
                "production_usable": False,
                "visual_allowed": True,
                "diagnostic_only": True,
                "posterior_available": True,
            },
            "plot_state_artifact": build_plot_state_artifact(
                plot_id=plot_id,
                run_id="run-pub-s4",
                as_of=t_obs,
                availability="FULL_SPATIAL_1M",
                authority="DIAGNOSTIC",
                posterior={"vigor": {"mean": 0.6875}},
                support_ledger={"vigor": {"state": "vigor", "support_status": "assimilated"}},
                production_usable=False,
                current_spatial_assimilation=True,
                geometry_hash=geom_g1,
                spatial_evidence_cutoff=k_pub,
            ),
            "asmae_evidence_state": {
                "state_availability": "FULL_SPATIAL_1M",
                "authority_level": "DIAGNOSTIC",
                "production_usable": False,
                "diagnostic_only": True,
                "posterior_available": True,
                "current_spatial_assimilation": True,
            },
        }
        snapshot_store.publish_latest_snapshot(
            snap_payload,
            context_hash="ctx-s4-a",
            geometry_hash=geom_g1,
            tenant_id=tenant_a,
            farm_id=farm_a,
            valid_time=t_obs,
            knowledge_cutoff_time=k_pub,
            worker_contract_version=JOB_RUNNER_CONTRACT_VERSION,
            mode="standard",
        )
        loaded_a = snapshot_store.load_latest_snapshot(
            plot_id,
            geometry_hash=geom_g1,
            tenant_id=tenant_a,
            farm_id=farm_a,
            valid_time=t_obs,
            knowledge_cutoff_time=k_pub,
        )
        assert loaded_a is not None
        snap_id_a = loaded_a["snapshot_id"]

        # Persist matching completed job record for capability_plan_hash_a
        ns_a = PlotNamespace(tenant_a, farm_a, plot_id)
        identity_a = build_job_identity(ns_a, prepared_a, {"disable_job_recovery": True})
        job_id_a = scientific_job_id(identity_a)
        background_jobs._atomic_json(
            isolated_asmae_env["jobs_dir"] / f"{job_id_a}.job.json",
            {
                "job_id": job_id_a,
                "plot_namespace": {"tenant_id": tenant_a, "farm_id": farm_a, "plot_id": plot_id},
                "tenant_id": tenant_a,
                "farm_id": farm_a,
                "plot_id": plot_id,
                "run_id": "run-pub-s4",
                "status": "completed",
                "final_snapshot_id": snap_id_a,
                "geometry_hash": geom_g1,
                "worker_contract_version": JOB_RUNNER_CONTRACT_VERSION,
                "scientific_identity": {
                    "geometry_hash": geom_g1,
                    "capability_plan_hash": plan_hash_a,
                },
                "created_at": k_pub,
                "updated_at": k_pub,
                "revision": 1,
            },
        )

        # Positive control: exact match serves completed_snapshot with non-empty raster_maps
        pos_ctx = copy.deepcopy(prepared_a)
        pos_inp = runner._build_input(plot_id, "qv-pos", pos_ctx, "quick_visual")
        pos_perms = runner.execution_permissions(plot_id)
        pos_res = runner._serve_quick_visual(pos_inp, pos_ctx, pos_perms)
        assert pos_res["quick_visual_source"] == "completed_snapshot"
        assert pos_res["raster_maps"]

        # 1) Cross-tenant rejection (even with expected_asmae_snapshot_id)
        ctx_cross_tenant = _make_base_context(
            tenant_id="tenant-s4-beta",
            farm_id=farm_a,
            plot_id=plot_id,
            geometry_hash=geom_g1,
            with_real_scene=True,
            valid_time=t_obs,
            knowledge_cutoff_time=k_pub,
        )
        ctx_cross_tenant["expected_asmae_snapshot_id"] = snap_id_a
        prep_ct, _ = prepare_capability_execution_context(ctx_cross_tenant)
        res_ct = runner._serve_quick_visual(
            runner._build_input(plot_id, "qv-ct", prep_ct, "quick_visual"),
            prep_ct,
            runner.execution_permissions(plot_id),
        )
        assert res_ct["quick_visual_source"] == "resilient_plot_state"
        assert res_ct["snapshot_status"] == "missing"
        assert res_ct["raster_maps"] == {}

        # 2) Cross-farm rejection
        ctx_cross_farm = _make_base_context(
            tenant_id=tenant_a,
            farm_id="farm-s4-beta",
            plot_id=plot_id,
            geometry_hash=geom_g1,
            with_real_scene=True,
            valid_time=t_obs,
            knowledge_cutoff_time=k_pub,
        )
        ctx_cross_farm["expected_asmae_snapshot_id"] = snap_id_a
        prep_cf, _ = prepare_capability_execution_context(ctx_cross_farm)
        res_cf = runner._serve_quick_visual(
            runner._build_input(plot_id, "qv-cf", prep_cf, "quick_visual"),
            prep_cf,
            runner.execution_permissions(plot_id),
        )
        assert res_cf["quick_visual_source"] == "resilient_plot_state"
        assert res_cf["snapshot_status"] == "missing"
        assert res_cf["raster_maps"] == {}

        # 3) G1/G2 geometry mismatch rejection (including defense-in-depth if loader leaks G1)
        ctx_g2 = _make_base_context(
            tenant_id=tenant_a,
            farm_id=farm_a,
            plot_id=plot_id,
            geometry_hash=geom_g2,
            with_real_scene=True,
            valid_time=t_obs,
            knowledge_cutoff_time=k_pub,
        )
        prep_g2, _ = prepare_capability_execution_context(ctx_g2)
        with patch.object(snapshot_store, "load_latest_snapshot", return_value=copy.deepcopy(loaded_a)):
            res_g2 = runner._serve_quick_visual(
                runner._build_input(plot_id, "qv-g2", prep_g2, "quick_visual"),
                prep_g2,
                runner.execution_permissions(plot_id),
            )
        assert res_g2["quick_visual_source"] == "resilient_plot_state"
        assert res_g2["snapshot_status"] == "missing"
        assert res_g2["raster_maps"] == {}

        # 4) Future-dated T/K snapshot rejection (even if loader returns future snapshot)
        k_earlier = "2026-08-10T06:00:00+00:00"  # before snapshot's evidence_cutoff_at (12:00Z)
        ctx_past_k = _make_base_context(
            tenant_id=tenant_a,
            farm_id=farm_a,
            plot_id=plot_id,
            geometry_hash=geom_g1,
            with_real_scene=True,
            valid_time=t_obs,
            knowledge_cutoff_time=k_earlier,
        )
        prep_past_k, _ = prepare_capability_execution_context(ctx_past_k)
        # First verify real snapshot_store rejects it cleanly
        res_past_k_real = runner._serve_quick_visual(
            runner._build_input(plot_id, "qv-k-real", prep_past_k, "quick_visual"),
            prep_past_k,
            runner.execution_permissions(plot_id),
        )
        assert res_past_k_real["quick_visual_source"] == "resilient_plot_state"
        assert res_past_k_real["snapshot_status"] == "missing"
        assert res_past_k_real["raster_maps"] == {}
        # Also verify _serve_quick_visual's own defense-in-depth cutoff guard rejects leaked future snapshot
        with patch.object(snapshot_store, "load_latest_snapshot", return_value=copy.deepcopy(loaded_a)):
            res_past_k_guard = runner._serve_quick_visual(
                runner._build_input(plot_id, "qv-k-guard", prep_past_k, "quick_visual"),
                prep_past_k,
                runner.execution_permissions(plot_id),
            )
        assert res_past_k_guard["quick_visual_source"] == "resilient_plot_state"
        assert res_past_k_guard["snapshot_status"] == "missing"
        assert res_past_k_guard["raster_maps"] == {}

        # Future-dated valid_time T mismatch
        t_earlier = "2026-08-09T00:00:00+00:00"
        ctx_past_t = _make_base_context(
            tenant_id=tenant_a,
            farm_id=farm_a,
            plot_id=plot_id,
            geometry_hash=geom_g1,
            with_real_scene=True,
            valid_time=t_earlier,
            knowledge_cutoff_time=k_pub,
        )
        prep_past_t, _ = prepare_capability_execution_context(ctx_past_t)
        res_past_t = runner._serve_quick_visual(
            runner._build_input(plot_id, "qv-t-mismatch", prep_past_t, "quick_visual"),
            prep_past_t,
            runner.execution_permissions(plot_id),
        )
        assert res_past_t["quick_visual_source"] == "resilient_plot_state"
        assert res_past_t["snapshot_status"] == "missing"
        assert res_past_t["raster_maps"] == {}

        # 5) Incompatible capability_plan_hash rejection
        ctx_diff_plan = _make_base_context(
            tenant_id=tenant_a,
            farm_id=farm_a,
            plot_id=plot_id,
            geometry_hash=geom_g1,
            with_real_scene=True,
            valid_time=t_obs,
            knowledge_cutoff_time=k_pub,
        )
        ctx_diff_plan["layer0_source_packages"]["asmae_sentinel2_real"][0]["acquisition_time"] = (
            "2026-08-11T10:15:00+00:00"
        )
        prep_diff_plan, plan_b = prepare_capability_execution_context(ctx_diff_plan)
        assert plan_b.plan_hash() != plan_hash_a
        res_diff_plan = runner._serve_quick_visual(
            runner._build_input(plot_id, "qv-plan-b", prep_diff_plan, "quick_visual"),
            prep_diff_plan,
            runner.execution_permissions(plot_id),
        )
        assert res_diff_plan["quick_visual_source"] == "resilient_plot_state"
        assert res_diff_plan["snapshot_status"] == "missing"
        assert res_diff_plan["raster_maps"] == {}


# =============================================================================
# Scenario 5 (V45-O / OP-P7-001)
# =============================================================================


class TestScenario5DataRefreshWorkerAndArchiveScheduler:
    def test_s5_scheduled_archive_worldline_service_delegates_due_plot_with_full_scope_without_attribute_error(
        self, tmp_path: Path
    ) -> None:
        wl_root = tmp_path / "plot_worldlines"
        sched_dir = tmp_path / "autonomous_scheduler"
        wl = CanonicalWorldlineService(root=wl_root)
        sched = AutonomousLifecycleScheduler(state_dir=sched_dir)

        tenant_id = "tenant-s5"
        farm_id = "farm-s5"
        plot_id = "plot-s5-due"
        geom_hash = "geom-s5-12345678"
        namespace = "ns-s5"

        wl.commit_event(
            plot_id=plot_id,
            event_type="CROP_POSTERIOR",
            geometry_hash=geom_hash,
            authority="DIAGNOSTIC_NO_STATE_UPDATE",
            effective_at="2026-08-01T00:00:00+00:00",
            observation_or_valid_time="2026-08-01T00:00:00+00:00",
            tenant_id=tenant_id,
            farm_id=farm_id,
            namespace=namespace,
            payload={
                "crop_posterior": {
                    "declared_crop_normalized": "wheat",
                    "crop_group_posterior": {"cereal": 0.92},
                    "content_hash": "crop-hash-s5",
                }
            },
        )
        wl.commit_event(
            plot_id=plot_id,
            event_type="CURRENT_POSTERIOR_VALIDATED",
            geometry_hash=geom_hash,
            authority="PRODUCTION_ASSIMILATED",
            effective_at="2026-08-10T00:00:00+00:00",
            observation_or_valid_time="2026-08-10T00:00:00+00:00",
            tenant_id=tenant_id,
            farm_id=farm_id,
            namespace=namespace,
            payload={"snapshot_id": "snap-s5-1"},
        )

        observed_calls: List[Dict[str, Any]] = []

        class RecordingLifecycle:
            def __init__(self, plot_rec: Dict[str, Any]):
                self.plot_rec = dict(plot_rec)

            def run_cycle(self, **kwargs):
                observed_calls.append({"plot_rec": self.plot_rec, "kwargs": dict(kwargs)})
                return {"status": "validated", "learning_proposal": None}

        svc = ScheduledArchiveWorldlineService(
            worldline=wl,
            scheduler=sched,
            lifecycle_factory=lambda rec: RecordingLifecycle(rec),
            run_cycle_kwargs_factory=lambda rec: {
                "crop_context": rec.get("metadata", {}).get("crop_context", {}),
                "scope_hash_echo": rec["scope_hash"],
            },
        )

        stats = svc.run_cycle(max_plots=4)
        assert stats["status"] == "completed"
        assert stats["due"] == 1
        assert stats["scheduled"] == 1
        assert stats["attempted"] == 1
        assert stats["validated"] == 1
        assert stats["rejected"] == 0
        assert stats["errors"] == []

        assert len(observed_calls) == 1
        call = observed_calls[0]
        expected_scope_hash = compute_plot_scope_hash(
            tenant_id, farm_id, plot_id, geom_hash, namespace
        )
        assert call["plot_rec"]["scope_hash"] == expected_scope_hash
        assert call["plot_rec"]["tenant_id"] == tenant_id
        assert call["plot_rec"]["farm_id"] == farm_id
        assert call["plot_rec"]["plot_id"] == plot_id
        assert call["plot_rec"]["geometry_hash"] == geom_hash
        assert call["plot_rec"]["namespace"] == namespace
        assert call["kwargs"]["tenant_id"] == tenant_id
        assert call["kwargs"]["farm_id"] == farm_id
        assert call["kwargs"]["plot_id"] == plot_id
        assert call["kwargs"]["geometry_hash"] == geom_hash
        assert call["kwargs"]["namespace"] == namespace
        assert call["kwargs"]["scope_hash_echo"] == expected_scope_hash

        sched_status = sched.get_status(
            plot_id=plot_id,
            tenant_id=tenant_id,
        )
        assert sched_status["registered_plots"][0]["scope_hash"] == expected_scope_hash
        assert sched_status["registered_plots"][0]["farm_id"] == farm_id
        assert sched_status["registered_plots"][0]["geometry_hash"] == geom_hash
        assert sched_status["registered_plots"][0]["namespace"] == namespace
        assert sched_status["registered_plots"][0]["last_status"] == "COMPLETED"
        assert sched_status["recent_cycles"][0]["status"] == "COMPLETED"
        assert sched_status["recent_cycles"][0]["fencing_generation"] >= 1

    def test_s5_data_refresh_worker_runs_due_archive_cycle_cleanly_without_attribute_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wl_root = tmp_path / "plot_worldlines"
        sched_dir = tmp_path / "autonomous_scheduler"
        wl = CanonicalWorldlineService(root=wl_root)
        sched = AutonomousLifecycleScheduler(state_dir=sched_dir)

        wl.commit_event(
            plot_id="plot-refresh-due",
            event_type="CURRENT_POSTERIOR_VALIDATED",
            geometry_hash="geom-refresh-01",
            authority="PRODUCTION_ASSIMILATED",
            effective_at="2026-08-12T00:00:00+00:00",
            observation_or_valid_time="2026-08-12T00:00:00+00:00",
            tenant_id="tenant-ref",
            farm_id="farm-ref",
            namespace="farm-ref",
            payload={"snapshot_id": "snap-ref-1"},
        )

        class ValidatingLifecycle:
            def run_cycle(self, **_kwargs):
                return {"status": "validated", "learning_proposal": None}

        svc = ScheduledArchiveWorldlineService(
            worldline=wl,
            scheduler=sched,
            lifecycle_factory=lambda _rec: ValidatingLifecycle(),
        )

        fake_broker = SimpleNamespace(
            storage=SimpleNamespace(
                is_mongodb_connected=lambda: False,
                _connect_mongodb=lambda: False,
                ttl_engine=SimpleNamespace(_access_log={}),
                _cleanup_expired_fs_cache=lambda: None,
            ),
            freshness=lambda _pid, _srcs=None: {},
        )

        worker = DataRefreshWorker(broker=fake_broker, archive_scheduler=svc)
        monkeypatch.setattr(worker, "_discover_active_plots", lambda: None)

        cycle_stats = worker.run_cycle()
        assert cycle_stats["errors"] == 0
        assert cycle_stats["asmae_archive"] is not None
        assert cycle_stats["asmae_archive"]["status"] == "completed"
        assert cycle_stats["asmae_archive"]["due"] == 1
        assert cycle_stats["asmae_archive"]["scheduled"] == 1
        assert cycle_stats["asmae_archive"]["attempted"] == 1
        assert cycle_stats["asmae_archive"]["validated"] == 1
        assert worker._last_asmae_archive_stats == cycle_stats["asmae_archive"]

        # Also exercise DataRefreshWorker default instantiation path (archive_scheduler=None)
        from services.agribrain.layer05_asmae.history import archive_scheduler_service

        monkeypatch.setattr(
            archive_scheduler_service,
            "ScheduledArchiveWorldlineService",
            lambda: ScheduledArchiveWorldlineService(
                worldline=CanonicalWorldlineService(root=wl_root),
                scheduler=AutonomousLifecycleScheduler(state_dir=tmp_path / "sched_default"),
                lifecycle_factory=lambda _rec: ValidatingLifecycle(),
            ),
        )
        default_worker = DataRefreshWorker(broker=fake_broker)
        monkeypatch.setattr(default_worker, "_discover_active_plots", lambda: None)
        default_stats = default_worker.run_cycle()
        assert default_stats["errors"] == 0
        assert default_stats["asmae_archive"]["status"] == "completed"
        assert default_stats["asmae_archive"]["validated"] == 1

    def test_s5_archive_metrics_store_scoped_plot_id_isolation_and_legacy_compat(
        self, tmp_path: Path
    ) -> None:
        metrics_root = tmp_path / "archive_metrics"
        store = ArchiveMetricsStore(metrics_root=metrics_root)

        sample_hist = {"archive_policy_version": "v90_7_1_archive_policy", "r2": 0.91}
        sample_retro = {"retrovalidation_policy_version": "v90_7_1_retrovalidation_policy", "r2": 0.91}
        sample_bma = {"archive_bma_policy_version": "v90_7_1_bma_policy", "status": "ok"}
        sample_base = {"baseline_policy_version": "v90_7_1_baseline_policy", "r2": 0.70}

        # 1. Save scoped metrics for an unrelated plot under scoped/{tenant}/{farm}/...
        store.save_all_metrics(
            "plot-other",
            "geom-iso-1",
            "run-iso-1",
            sample_hist,
            sample_retro,
            sample_bma,
            sample_base,
            tenant_id="tenant-iso",
            farm_id="farm-iso",
        )

        # Unscoped _get_plot_dir('scoped') / ('SCOPED') must NOT collide with scoped/ root
        scoped_root = (metrics_root / "scoped").resolve()
        unscoped_scoped_dir = Path(store._get_plot_dir("scoped")).resolve()
        unscoped_upper_dir = Path(store._get_plot_dir("SCOPED")).resolve()
        scoped_other_dir = Path(
            store._get_plot_dir("plot-other", tenant_id="tenant-iso", farm_id="farm-iso")
        ).resolve()

        assert unscoped_scoped_dir != scoped_root
        assert unscoped_upper_dir != scoped_root
        assert not unscoped_scoped_dir.is_relative_to(scoped_root)
        assert not scoped_other_dir.is_relative_to(unscoped_scoped_dir)

        # Unscoped lookup for plot_id='scoped' / 'SCOPED' must NEVER walk scoped/{tenant}/{farm}
        assert store.get_latest_metrics_info("scoped") is None
        assert store.get_latest_metrics_info("SCOPED") is None

        # 2. Save unscoped metrics with plot_id='scoped' AND scoped metrics with plot_id='scoped'
        unscoped_hist = {"archive_policy_version": "v90_7_1_archive_policy", "origin": "unscoped"}
        scoped_hist = {"archive_policy_version": "v90_7_1_archive_policy", "origin": "scoped"}
        store.save_all_metrics(
            "scoped",
            "geom-unscoped-s",
            "run-unscoped-s",
            unscoped_hist,
            sample_retro,
            sample_bma,
            sample_base,
        )
        assert store.get_latest_metrics_info("scoped", tenant_id="tenant-iso", farm_id="farm-iso") is None

        store.save_all_metrics(
            "scoped",
            "geom-scoped-s",
            "run-scoped-s",
            scoped_hist,
            sample_retro,
            sample_bma,
            sample_base,
            tenant_id="tenant-iso",
            farm_id="farm-iso",
        )

        got_unscoped = store.get_latest_metrics_info("scoped")
        assert got_unscoped is not None
        assert got_unscoped["plot_id"] == "scoped"
        assert got_unscoped["geometry_hash"] == "geom-unscoped-s"
        assert got_unscoped["archive_run_id"] == "run-unscoped-s"
        assert got_unscoped["data"]["historical_metrics"]["origin"] == "unscoped"
        assert "tenant_id" not in got_unscoped

        got_scoped = store.get_latest_metrics_info(
            "scoped", tenant_id="tenant-iso", farm_id="farm-iso"
        )
        assert got_scoped is not None
        assert got_scoped["geometry_hash"] == "geom-scoped-s"
        assert got_scoped["archive_run_id"] == "run-scoped-s"
        assert got_scoped["data"]["historical_metrics"]["origin"] == "scoped"
        assert got_scoped["tenant_id"] == "tenant-iso"
        assert got_scoped["farm_id"] == "farm-iso"

        # 3. Preserve backward compatibility for pre-existing legacy metrics_root/{plot_id} layout
        legacy_dir = metrics_root / "legacy-plot-1" / "geom-leg-1" / "run-leg-1"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        (legacy_dir / "historical_metrics.json").write_text(
            json.dumps({**sample_hist, "origin": "legacy"}), encoding="utf-8"
        )
        (legacy_dir / "retrovalidation_metrics.json").write_text(
            json.dumps(sample_retro), encoding="utf-8"
        )
        (legacy_dir / "archive_bma_metrics.json").write_text(
            json.dumps(sample_bma), encoding="utf-8"
        )
        (legacy_dir / "baseline_metrics.json").write_text(
            json.dumps(sample_base), encoding="utf-8"
        )

        assert Path(store._get_plot_dir("legacy-plot-1")).resolve() == (
            metrics_root / "legacy-plot-1"
        ).resolve()
        got_legacy = store.get_latest_metrics_info("legacy-plot-1")
        assert got_legacy is not None
        assert got_legacy["geometry_hash"] == "geom-leg-1"
        assert got_legacy["archive_run_id"] == "run-leg-1"
        assert got_legacy["data"]["historical_metrics"]["origin"] == "legacy"
        loaded_leg = store.load_metrics_file(
            "legacy-plot-1", "geom-leg-1", "run-leg-1", "historical_metrics.json"
        )
        assert loaded_leg is not None and loaded_leg["origin"] == "legacy"

    def test_s5_archive_scheduler_multi_geometry_scoped_heads_without_cross_geometry_leak(
        self, tmp_path: Path
    ) -> None:
        # 1. Direct unit checks for _resolve_geometry_fields(scope_meta, current, head)
        # Case A: scope_meta lacks geometry_version, current lacks geometry_version,
        # head carries another geometry's version and multi-geometry scoped_heads.
        head_multi = {
            "geometry_hash": "geom-b",
            "geometry_version": "geom-b",
            "scoped_heads": {
                "scope-a": {"scope_hash": "scope-a", "geometry_hash": "geom-a"},
                "scope-b": {
                    "scope_hash": "scope-b",
                    "geometry_hash": "geom-b",
                    "geometry_version": "geom-b",
                },
            },
        }
        gh_a, gv_a = _resolve_geometry_fields(
            {"scope_hash": "scope-a", "geometry_hash": "geom-a"},
            {"geometry_hash": "geom-a"},
            head_multi,
        )
        assert (gh_a, gv_a) == ("geom-a", "geom-a")

        # Case B: scope_meta lacks geometry_version, current supplies sha256:geom-a, head has geom-b
        gh_b, gv_b = _resolve_geometry_fields(
            {"scope_hash": "scope-a", "geometry_hash": "geom-a"},
            {"geometry_version": "sha256:geom-a"},
            head_multi,
        )
        assert (gh_b, gv_b) == ("geom-a", "sha256:geom-a")

        # Case C: scope_meta and current lack geometry, resolved from matching scoped_heads entry
        head_with_entry_geom = {
            "geometry_hash": "geom-b",
            "geometry_version": "geom-b",
            "scoped_heads": {
                "scope-a": {
                    "scope_hash": "scope-a",
                    "geometry_hash": "geom-a",
                    "geometry_version": "sha256:geom-a",
                },
                "scope-b": {
                    "scope_hash": "scope-b",
                    "geometry_hash": "geom-b",
                    "geometry_version": "geom-b",
                },
            },
        }
        gh_c, gv_c = _resolve_geometry_fields(
            {"scope_hash": "scope-a"},
            {},
            head_with_entry_geom,
        )
        assert (gh_c, gv_c) == ("geom-a", "sha256:geom-a")

        # Case D: internally contradictory single source still raises ValueError
        with pytest.raises(ValueError):
            _resolve_geometry_fields(
                {"geometry_hash": "geom-a", "geometry_version": "geom-b"},
                {},
                {},
            )

        # 2. End-to-end ScheduledArchiveWorldlineService with multi-geometry scoped_heads
        wl_root = tmp_path / "plot_worldlines"
        sched_dir = tmp_path / "autonomous_scheduler"
        wl = CanonicalWorldlineService(root=wl_root)
        sched = AutonomousLifecycleScheduler(state_dir=sched_dir)

        tenant_id = "tenant-mg"
        farm_id = "farm-mg"
        plot_id = "plot-mg"
        namespace = "ns-mg"
        geom_a = "geom-multi-a"
        geom_b = "geom-multi-b"

        ev_a = wl.commit_event(
            plot_id=plot_id,
            event_type="CURRENT_POSTERIOR_VALIDATED",
            geometry_hash=geom_a,
            authority="PRODUCTION_ASSIMILATED",
            effective_at="2026-08-10T00:00:00+00:00",
            observation_or_valid_time="2026-08-10T00:00:00+00:00",
            tenant_id=tenant_id,
            farm_id=farm_id,
            namespace=namespace,
            payload={"snapshot_id": "snap-mg-a"},
        )
        wl.commit_event(
            plot_id=plot_id,
            event_type="CURRENT_POSTERIOR_VALIDATED",
            geometry_hash=geom_b,
            authority="PRODUCTION_ASSIMILATED",
            effective_at="2026-08-11T00:00:00+00:00",
            observation_or_valid_time="2026-08-11T00:00:00+00:00",
            tenant_id=tenant_id,
            farm_id=farm_id,
            namespace=namespace,
            payload={"snapshot_id": "snap-mg-b"},
        )

        # Simulate multi-geometry head where scope A lacks geometry_version and
        # head top-level + current event carry geom-b / lack geometry_version.
        head_path = wl._head_path(plot_id, tenant_id, namespace)
        head_data = json.loads(head_path.read_text(encoding="utf-8"))
        head_data["geometry_hash"] = geom_b
        head_data["geometry_version"] = geom_b
        for s_meta in (head_data.get("scoped_heads") or {}).values():
            if s_meta.get("geometry_hash") == geom_a:
                s_meta.pop("geometry_version", None)
        head_path.write_text(json.dumps(head_data), encoding="utf-8")

        ev_a_path = wl._event_path(plot_id, ev_a["event_id"], tenant_id, namespace)
        ev_a_data = json.loads(ev_a_path.read_text(encoding="utf-8"))
        ev_a_data.pop("geometry_version", None)
        ev_a_path.write_text(json.dumps(ev_a_data), encoding="utf-8")

        seen_geoms: List[str] = []

        class RecordingLifecycle:
            def run_cycle(self, **kwargs):
                seen_geoms.append(str(kwargs.get("geometry_hash") or ""))
                return {"status": "validated", "learning_proposal": None}

        svc = ScheduledArchiveWorldlineService(
            worldline=wl,
            scheduler=sched,
            lifecycle_factory=lambda _rec: RecordingLifecycle(),
        )
        due = svc._due_plot_heads()
        assert len(due) == 2
        assert all(item["scope_error"] is None for item in due)
        due_by_geom = {item["geometry_hash"]: item for item in due}
        assert set(due_by_geom.keys()) == {geom_a, geom_b}
        assert due_by_geom[geom_a]["geometry_version"] == geom_a
        assert due_by_geom[geom_b]["geometry_version"] == geom_b

        stats = svc.run_cycle(max_plots=4)
        assert stats["errors"] == []
        assert stats["due"] == 2
        assert stats["scheduled"] == 2
        assert stats["validated"] == 2
        assert set(seen_geoms) == {geom_a, geom_b}


class TestV45Gate1FinalBackendAdversarialClosure:
    """Regression coverage for the 4 V45-Gate1-Final-Backend adversarial items."""

    def test_item1_orchestrator_v2_quick_visual_and_skip_reasons_and_layer10_scoped_metrics(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from layer0 import runner as short_l0_runner
        from layer0.data_gateway import broker as short_broker
        from layer0.providers import asmae_scene_fetcher as short_fetcher
        from services.agribrain.layer0.runner import Layer0Runner, Layer0RunnerOutput
        from services.agribrain.orchestrator_v2 import pre_asmae_layer2a as pre_l2a
        from services.agribrain.orchestrator_v2 import runner as orch_runner
        from services.agribrain.orchestrator_v2.intents import Intent
        from services.agribrain.orchestrator_v2.registry import LayerId
        from services.agribrain.orchestrator_v2.schema import OrchestratorInput
        from services.agribrain.layer05_asmae.history import archive_metrics_store
        from services.agribrain.layer10_sire import runner as l10_runner
        from services.agribrain.layer10_sire.schema import Layer10Input
        from services.agribrain.layer10_sire.surfaces import historical as l10_historical
        from services.agribrain.world_model import canonical_worldline as cw_mod

        monkeypatch.setenv("ASMAE_ENABLED", "true")
        monkeypatch.setenv("ASMAE_DIAGNOSTIC_SHADOW_RUN_ENABLED", "true")
        monkeypatch.setenv("L10_ASMAE_SURFACES_ENABLED", "true")
        monkeypatch.setattr(
            cw_mod,
            "CANONICAL_WORLDLINE_ROOT",
            isolated_asmae_env["worldline_dir"],
        )

        metrics_calls: List[Dict[str, Any]] = []

        def _spy_metrics_info(
            _self,
            plot_id: str,
            geometry_hash: Optional[str] = None,
            *,
            tenant_id: Optional[str] = None,
            farm_id: Optional[str] = None,
        ):
            metrics_calls.append(
                {
                    "plot_id": plot_id,
                    "geometry_hash": geometry_hash,
                    "tenant_id": tenant_id,
                    "farm_id": farm_id,
                }
            )
            return None

        monkeypatch.setattr(
            archive_metrics_store.ArchiveMetricsStore,
            "get_latest_metrics_info",
            _spy_metrics_info,
        )
        try:
            from layer05_asmae.history import archive_metrics_store as short_ams
        except ImportError:
            short_ams = None
        if short_ams is not None and short_ams is not archive_metrics_store:
            monkeypatch.setattr(
                short_ams.ArchiveMetricsStore,
                "get_latest_metrics_info",
                _spy_metrics_info,
            )

        monkeypatch.setattr(short_broker, "get", lambda *_a, **_kw: {})
        monkeypatch.setattr(
            "services.agribrain.layer0.data_gateway.broker.get",
            lambda *_a, **_kw: {},
        )
        for fetcher_mod in (short_fetcher,):
            monkeypatch.setattr(fetcher_mod, "fetch_asmae_s2_scene_stack", lambda *_a, **_kw: [])
            monkeypatch.setattr(fetcher_mod, "fetch_asmae_s1_scene_stack", lambda *_a, **_kw: [])
            monkeypatch.setattr(fetcher_mod, "fetch_experimental_composite_s2_stack", lambda *_a, **_kw: [])
            monkeypatch.setattr(fetcher_mod, "fetch_experimental_composite_s1_stack", lambda *_a, **_kw: [])
        monkeypatch.setattr(
            "services.agribrain.layer0.providers.asmae_scene_fetcher.fetch_asmae_s2_scene_stack",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            "services.agribrain.layer0.providers.asmae_scene_fetcher.fetch_asmae_s1_scene_stack",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            "services.agribrain.layer0.providers.asmae_scene_fetcher.fetch_experimental_composite_s2_stack",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            "services.agribrain.layer0.providers.asmae_scene_fetcher.fetch_experimental_composite_s1_stack",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            short_l0_runner.Layer0Runner,
            "run",
            lambda _self, inp: short_l0_runner.Layer0RunnerOutput(
                plot_id=inp.plot_id,
                geometry_hash=inp.geometry_hash,
                geometry_version=1,
                layer0_source_packages={},
                layer0_state_package=None,
            ),
        )
        monkeypatch.setattr(
            Layer0Runner,
            "run",
            lambda _self, inp: Layer0RunnerOutput(
                plot_id=inp.plot_id,
                geometry_hash=inp.geometry_hash,
                geometry_version=1,
                layer0_source_packages={},
                layer0_state_package=None,
            ),
        )

        crop_digest = hashlib.sha256(b"crop-post-item1").hexdigest()
        monkeypatch.setattr(
            "services.agribrain.layer2_veg_int.crop_posterior.infer_crop_posterior",
            lambda **_kwargs: {
                "content_hash": crop_digest,
                "lineage_id": "crop-lin-item1",
                "generated_at": "2026-08-10T00:00:00+00:00",
                "authority": "DIAGNOSTIC",
                "declared_crop_normalized": "wheat",
                "crop_group_posterior": {"cereal": 0.9},
            },
        )
        monkeypatch.setattr(
            pre_l2a,
            "build_pre_asmae_layer2a_input",
            lambda inp, *_a, **_kw: SimpleNamespace(inputs=inp),
        )
        monkeypatch.setattr(
            pre_l2a,
            "run_pre_asmae_layer2a",
            lambda bundle: SimpleNamespace(bundle=bundle, asmae_context={}),
        )

        captured_records: List[Dict[str, Any]] = []

        def fake_l1_run(
            inputs_arg, l0_out, raster_comp, asmae_out, asmae_run_rec, progress_cb=None
        ):
            captured_records.append(dict(asmae_run_rec or {}))
            ctx_pkg = SimpleNamespace(evidence_items=[])
            return SimpleNamespace(
                _context_package=ctx_pkg,
                static={},
                plot_timeseries=[],
                asmae_run_record=dict(asmae_run_rec or {}),
            )

        monkeypatch.setattr(
            orch_runner,
            "_safe_run",
            lambda lid, *args, progress_cb=None: orch_runner.LayerResult(
                layer_id=lid,
                status=orch_runner.LayerStatus.OK,
                output=fake_l1_run(*args, progress_cb=progress_cb),
            )
            if lid == LayerId.L1
            else orch_runner.LayerResult(layer_id=lid, status=orch_runner.LayerStatus.OK, output={}),
        )

        # Case A: quick_visual executes ASMAE and passes tenant_id/farm_id/geometry_hash
        monkeypatch.setattr(
            pre_l2a,
            "commit_crop_posterior_worldline",
            lambda *_a, **_kw: {"event_id": "crop-wl-qv-1"},
        )
        orch_inputs_qv = OrchestratorInput(
            plot_namespace=PlotNamespace("tenant-qv-i1", "farm-qv-i1", "plot-qv-i1"),
            geometry_hash="geom-qv-i1",
            date_range={"start": "2026-08-01", "end": "2026-08-10"},
            crop_config={"crop_type": "wheat"},
            operational_context={
                "asmae_mode": "quick_visual",
                "lat": 36.5,
                "lng": 2.65,
                "polygon_coords": [(2.65, 36.5), (2.66, 36.5), (2.66, 36.51)],
                "raster_composites": {"NDVI": {}},
            },
        )
        orch_runner.run_orchestrator(orch_inputs_qv, intent=Intent.DATA_QUERY)
        assert captured_records[-1]["mode"] == "quick_visual"
        assert captured_records[-1]["status"] in ("completed", "completed_degraded")
        assert any(
            c == {
                "plot_id": "plot-qv-i1",
                "geometry_hash": "geom-qv-i1",
                "tenant_id": "tenant-qv-i1",
                "farm_id": "farm-qv-i1",
            }
            for c in metrics_calls
        )

        # Case B: Missing crop worldline event preserves reason='missing_crop_worldline_event'
        monkeypatch.setattr(
            pre_l2a,
            "commit_crop_posterior_worldline",
            lambda *_a, **_kw: {},
        )
        captured_records.clear()
        orch_runner.run_orchestrator(orch_inputs_qv, intent=Intent.DATA_QUERY)
        assert captured_records[-1]["status"] == "skipped"
        assert captured_records[-1]["reason"] == "missing_crop_worldline_event"

        # Case C: Compute permission denied (ASMAE_ENABLED=false) when crop event is present
        monkeypatch.setattr(
            pre_l2a,
            "commit_crop_posterior_worldline",
            lambda *_a, **_kw: {"event_id": "crop-wl-qv-2"},
        )
        monkeypatch.setenv("ASMAE_ENABLED", "false")
        captured_records.clear()
        orch_runner.run_orchestrator(orch_inputs_qv, intent=Intent.DATA_QUERY)
        assert captured_records[-1]["status"] == "skipped"
        assert captured_records[-1]["reason"] == "asmae_disabled_by_policy"

        # Case D: layer10_sire/runner.py and layer10_sire/surfaces/historical.py forward scope
        metrics_calls.clear()
        l10_inp = Layer10Input(
            plot_namespace=PlotNamespace("tenant-l10-i1", "farm-l10-i1", "plot-l10-i1"),
            canonical_geometry_hash="geom-l10-i1",
            field_tensor=SimpleNamespace(
                geometry_hash="geom-l10-i1",
                raster_maps={"asmae_vigor": [[0.5]]},
                raster_metadata={},
                last_values={},
                time_index=["2026-08-10"],
            ),
            veg_int=SimpleNamespace(),
        )
        l10_runner.get_layer10_cache_key(l10_inp, {})
        assert any(
            c == {
                "plot_id": "plot-l10-i1",
                "geometry_hash": "geom-l10-i1",
                "tenant_id": "tenant-l10-i1",
                "farm_id": "farm-l10-i1",
            }
            for c in metrics_calls
        )

        metrics_calls.clear()
        monkeypatch.setattr(
            "rollout.rollout_policy.should_render_l10_asmae",
            lambda _pid: True,
        )
        l10_historical.generate_historical_surfaces(
            l10_inp,
            1,
            1,
            l1_data=SimpleNamespace(
                raster_maps={"asmae_vigor": [[0.5]]},
                raster_metadata={},
                last_values={},
            ),
        )
        assert any(
            c == {
                "plot_id": "plot-l10-i1",
                "geometry_hash": "geom-l10-i1",
                "tenant_id": "tenant-l10-i1",
                "farm_id": "farm-l10-i1",
            }
            for c in metrics_calls
        )

    def test_item2_resolve_publication_authority_preserves_contradictions_and_checks_numerical_first(
        self,
    ) -> None:
        # Unknown strings rejected
        with pytest.raises(ValueError, match="Unknown publication_authority"):
            plot_snapshot_store.resolve_publication_authority(
                publication_authority="INVALID_AUTH",
            )
        # CERTIFIED_NUMERICAL vs DIAGNOSTIC_ONLY/CONTAINED_PROPOSAL rejected
        with pytest.raises(ValueError, match="Contradictory publication_authority"):
            plot_snapshot_store.resolve_publication_authority(
                publication_authority="CERTIFIED_NUMERICAL",
                frontend_payload={"publication_authority": "CONTAINED_PROPOSAL"},
            )
        # Numerical posterior contradiction checked before DIAGNOSTIC_ONLY vs CONTAINED_PROPOSAL
        with pytest.raises(ValueError, match="contradicts certified numerical posterior"):
            plot_snapshot_store.resolve_publication_authority(
                publication_authority="CONTAINED_PROPOSAL",
                frontend_payload={"publication_authority": "DIAGNOSTIC_ONLY"},
                scientific_result={
                    "publication_authority": "DIAGNOSTIC_ONLY",
                    "asmae_numerical_digest": "sha256:bad_digest",
                },
            )

    def test_item3_archive_metrics_store_rejects_dot_segments_and_handles_shallow_root(
        self, tmp_path: Path
    ) -> None:
        shallow_root = Path(tmp_path.anchor) / "shallow_metrics_root_v45"
        store_shallow = ArchiveMetricsStore(metrics_root=shallow_root)
        assert Path(store_shallow.metrics_root) == shallow_root.resolve()
        assert isinstance(store_shallow.workspace_root, str) and store_shallow.workspace_root

        store = ArchiveMetricsStore(metrics_root=tmp_path / "metrics_item3")
        for bad_seg in (".", " . ", "..", "a..b", "a/b", "a\\b"):
            with pytest.raises(ValueError):
                store._validate_segment(bad_seg, "plot_id")
            with pytest.raises(ValueError):
                store.get_latest_metrics_info(bad_seg)
        assert store._validate_segment("historical_metrics.json", "filename") == "historical_metrics.json"

    def test_item4_scheduler_strict_validated_statuses_and_geometry_conflict(
        self, tmp_path: Path
    ) -> None:
        # 1. Conflicting non-empty geometry_hash/geometry_version between scope_meta & current
        with pytest.raises(ValueError):
            _resolve_geometry_fields(
                {"geometry_hash": "geom-scope-1"},
                {"geometry_hash": "geom-current-2"},
                {},
            )
        with pytest.raises(ValueError):
            _resolve_geometry_fields(
                {"geometry_version": "v1"},
                {"geometry_version": "v2"},
                {},
            )

        # 2. run_cycle() only increments validated+=1 for explicit validated/completed-validated statuses
        for idx, (status_ret, exp_val, exp_rej, exp_err_cnt, exp_cycle_status) in enumerate(
            [
                ("error", 0, 1, 1, "partial"),
                ("unknown_weird_status", 0, 1, 1, "partial"),
                ("", 0, 1, 1, "partial"),
                ("completed_validated", 1, 0, 0, "completed"),
                ("completed", 1, 0, 0, "completed"),
            ]
        ):
            sub_wl = CanonicalWorldlineService(root=tmp_path / f"wl_{idx}")
            sub_sched = AutonomousLifecycleScheduler(state_dir=tmp_path / f"sched_{idx}")
            sub_wl.commit_event(
                plot_id=f"plot-iso-{idx}",
                event_type="CURRENT_POSTERIOR_VALIDATED",
                geometry_hash=f"geom-iso-{idx}",
                authority="PRODUCTION_ASSIMILATED",
                effective_at="2026-08-10T00:00:00+00:00",
                observation_or_valid_time="2026-08-10T00:00:00+00:00",
                tenant_id=f"tenant-iso-{idx}",
                farm_id=f"farm-iso-{idx}",
                namespace=f"ns-iso-{idx}",
                payload={"snapshot_id": f"snap-iso-{idx}"},
            )

            class StatusLifecycle:
                def __init__(self, st: str):
                    self.st = st

                def run_cycle(self, **_kwargs):
                    return {"status": self.st, "learning_proposal": None}

            svc = ScheduledArchiveWorldlineService(
                worldline=sub_wl,
                scheduler=sub_sched,
                lifecycle_factory=lambda _rec, st=status_ret: StatusLifecycle(st),
            )
            stats = svc.run_cycle(max_plots=4)
            assert stats["validated"] == exp_val, f"status={status_ret!r}: {stats}"
            assert stats["rejected"] == exp_rej, f"status={status_ret!r}: {stats}"
            assert len(stats["errors"]) == exp_err_cnt, f"status={status_ret!r}: {stats}"
            assert stats["status"] == exp_cycle_status, f"status={status_ret!r}: {stats}"


class TestV45Gate1EdgeBackendClosure:
    """Targeted regression tests for V45-Gate1-Edge-Backend."""

    def test_edge1_archive_metrics_store_normalizes_sha256_geometry_and_rejects_invalid_windows_chars(
        self, tmp_path: Path
    ) -> None:
        store = ArchiveMetricsStore(metrics_root=tmp_path / "archive_metrics")
        hex_digest = "a1b2c3d4" * 8
        colon_geom = f"sha256:{hex_digest}"
        norm_geom = f"sha256_{hex_digest}"
        plot_id = "plot-edge1"
        run_id = "arch-run-edge1"
        hist = {"archive_policy_version": "v1", "scene_count": 5}
        retro = {"retrovalidation_policy_version": "v1", "r2": 0.91}
        bma = {"archive_bma_policy_version": "v1", "weights": {"opt": 1.0}}
        base = {"baseline_policy_version": "v1", "ndvi_mean": 0.52}

        # Write using sha256:<hex> (scoped)
        store.save_all_metrics(
            plot_id=plot_id,
            geometry_hash=colon_geom,
            archive_run_id=run_id,
            historical=hist,
            retrovalidation=retro,
            archive_bma=bma,
            baseline=base,
            tenant_id="tenant-e1",
            farm_id="farm-e1",
        )

        expected_dir = tmp_path / "archive_metrics" / "scoped" / "tenant-e1" / "farm-e1" / plot_id / norm_geom / run_id
        assert expected_dir.is_dir()
        assert ":" not in expected_dir.name

        # Read seamlessly with sha256:<hex>, sha256_<hex>, and None
        info_colon = store.get_latest_metrics_info(
            plot_id,
            geometry_hash=colon_geom,
            tenant_id="tenant-e1",
            farm_id="farm-e1",
        )
        info_norm = store.get_latest_metrics_info(
            plot_id,
            geometry_hash=norm_geom,
            tenant_id="tenant-e1",
            farm_id="farm-e1",
        )
        info_any = store.get_latest_metrics_info(
            plot_id,
            tenant_id="tenant-e1",
            farm_id="farm-e1",
        )
        assert info_colon is not None
        assert info_norm is not None
        assert info_any is not None
        assert info_colon["geometry_hash"] == norm_geom
        assert info_colon["archive_metrics_hash"] == info_norm["archive_metrics_hash"]
        assert info_colon["archive_metrics_hash"] == info_any["archive_metrics_hash"]
        assert info_colon["data"]["historical_metrics"] == hist

        # load_metrics_file supports both sha256:<hex> and sha256_<hex>
        loaded_colon = store.load_metrics_file(
            plot_id,
            colon_geom,
            run_id,
            "retrovalidation_metrics.json",
            tenant_id="tenant-e1",
            farm_id="farm-e1",
        )
        loaded_norm = store.load_metrics_file(
            plot_id,
            norm_geom,
            run_id,
            "retrovalidation_metrics.json",
            tenant_id="tenant-e1",
            farm_id="farm-e1",
        )
        assert loaded_colon == retro
        assert loaded_norm == retro

        # Reject raw ':' and invalid Windows filename chars in final segments
        for bad_geom in (
            "other:1234",
            "C:evil",
            "sha256:not-hex!",
            "sha256:",
            "sha256:abc:def",
            "geom<1>",
            "geom>1",
            'geom"1',
            "geom|1",
            "geom?1",
            "geom*1",
            "geom\x01",
        ):
            with pytest.raises(ValueError):
                store.save_all_metrics(
                    plot_id,
                    bad_geom,
                    run_id,
                    hist,
                    retro,
                    bma,
                    base,
                )
            with pytest.raises(ValueError):
                store.get_latest_metrics_info(plot_id, geometry_hash=bad_geom)
            with pytest.raises(ValueError):
                store.load_metrics_file(plot_id, bad_geom, run_id, "historical_metrics.json")

        for bad_seg in ("bad:plot", "bad<plot", "bad?plot", "bad*plot", "bad|plot", 'bad"plot'):
            with pytest.raises(ValueError):
                store.get_latest_metrics_info(bad_seg)
            with pytest.raises(ValueError):
                store.save_all_metrics(plot_id, norm_geom, bad_seg, hist, retro, bma, base)

    def test_edge2_resolve_publication_authority_rejects_certified_numerical_with_false_claim(
        self,
    ) -> None:
        with pytest.raises(ValueError, match="claims_numerical_authority=False"):
            plot_snapshot_store.resolve_publication_authority(
                publication_authority="CERTIFIED_NUMERICAL",
                scientific_result={"claims_numerical_authority": False},
            )

        with pytest.raises(ValueError, match="claims_numerical_authority=False"):
            plot_snapshot_store.resolve_publication_authority(
                publication_authority="CERTIFIED_NUMERICAL",
                frontend_payload={"claims_numerical_authority": False},
            )

        with pytest.raises(ValueError, match="claims_numerical_authority=False"):
            plot_snapshot_store.resolve_publication_authority(
                frontend_payload={
                    "publication_authority": "CERTIFIED_NUMERICAL",
                    "claims_numerical_authority": False,
                },
            )

        with pytest.raises(ValueError, match="claims_numerical_authority=False"):
            plot_snapshot_store.resolve_publication_authority(
                scientific_result={"publication_authority": "CERTIFIED_NUMERICAL"},
                frontend_payload={"claims_numerical_authority": False},
            )

        assert (
            plot_snapshot_store.resolve_publication_authority(
                publication_authority="CERTIFIED_NUMERICAL",
                scientific_result={"claims_numerical_authority": True},
            )
            == "CERTIFIED_NUMERICAL"
        )

    def test_edge3_orchestrator_v2_skipped_by_policy_preserves_asmae_mode(
        self, isolated_asmae_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from layer0 import runner as short_l0_runner
        from layer0.data_gateway import broker as short_broker
        from layer0.providers import asmae_scene_fetcher as short_fetcher
        from services.agribrain.layer0.runner import Layer0Runner, Layer0RunnerOutput
        from services.agribrain.orchestrator_v2 import pre_asmae_layer2a as pre_l2a
        from services.agribrain.orchestrator_v2 import runner as orch_runner
        from services.agribrain.orchestrator_v2.intents import Intent
        from services.agribrain.orchestrator_v2.registry import LayerId
        from services.agribrain.orchestrator_v2.schema import OrchestratorInput
        from services.agribrain.world_model import canonical_worldline as cw_mod

        monkeypatch.setenv("ASMAE_ENABLED", "false")
        monkeypatch.setenv("ASMAE_DIAGNOSTIC_SHADOW_RUN_ENABLED", "false")
        monkeypatch.setattr(
            cw_mod,
            "CANONICAL_WORLDLINE_ROOT",
            isolated_asmae_env["worldline_dir"],
        )
        monkeypatch.setattr(short_broker, "get", lambda *_a, **_kw: {})
        monkeypatch.setattr(
            "services.agribrain.layer0.data_gateway.broker.get",
            lambda *_a, **_kw: {},
        )
        for fetcher_mod in (short_fetcher,):
            monkeypatch.setattr(fetcher_mod, "fetch_asmae_s2_scene_stack", lambda *_a, **_kw: [])
            monkeypatch.setattr(fetcher_mod, "fetch_asmae_s1_scene_stack", lambda *_a, **_kw: [])
            monkeypatch.setattr(fetcher_mod, "fetch_experimental_composite_s2_stack", lambda *_a, **_kw: [])
            monkeypatch.setattr(fetcher_mod, "fetch_experimental_composite_s1_stack", lambda *_a, **_kw: [])
        monkeypatch.setattr(
            "services.agribrain.layer0.providers.asmae_scene_fetcher.fetch_asmae_s2_scene_stack",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            "services.agribrain.layer0.providers.asmae_scene_fetcher.fetch_asmae_s1_scene_stack",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            "services.agribrain.layer0.providers.asmae_scene_fetcher.fetch_experimental_composite_s2_stack",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            "services.agribrain.layer0.providers.asmae_scene_fetcher.fetch_experimental_composite_s1_stack",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            short_l0_runner.Layer0Runner,
            "run",
            lambda _self, inp: short_l0_runner.Layer0RunnerOutput(
                plot_id=inp.plot_id,
                geometry_hash=inp.geometry_hash,
                geometry_version=1,
                layer0_source_packages={},
                layer0_state_package=None,
            ),
        )
        monkeypatch.setattr(
            Layer0Runner,
            "run",
            lambda _self, inp: Layer0RunnerOutput(
                plot_id=inp.plot_id,
                geometry_hash=inp.geometry_hash,
                geometry_version=1,
                layer0_source_packages={},
                layer0_state_package=None,
            ),
        )
        crop_digest = hashlib.sha256(b"crop-post-edge3").hexdigest()
        phen_digest = hashlib.sha256(b"phen-post-edge3").hexdigest()
        monkeypatch.setattr(
            "services.agribrain.layer2_veg_int.crop_posterior.infer_crop_posterior",
            lambda **_kwargs: {
                "content_hash": crop_digest,
                "lineage_id": "crop-lin-edge3",
                "generated_at": "2026-08-10T00:00:00+00:00",
                "authority": "DIAGNOSTIC",
                "declared_crop_normalized": "wheat",
                "crop_group_posterior": {"cereal": 0.9},
            },
        )
        monkeypatch.setattr(
            pre_l2a,
            "commit_crop_posterior_worldline",
            lambda *_a, **_kw: {"event_id": "crop-wl-edge3"},
        )
        monkeypatch.setattr(
            pre_l2a,
            "build_pre_asmae_layer2a_input",
            lambda inp, *_a, **_kw: SimpleNamespace(inputs=inp),
        )
        monkeypatch.setattr(
            pre_l2a,
            "run_pre_asmae_layer2a",
            lambda bundle: SimpleNamespace(
                bundle=bundle,
                asmae_context={
                    "phenology_posterior": {
                        "content_hash": phen_digest,
                        "effective_at": "2026-08-10T00:00:00+00:00",
                        "authority": "DIAGNOSTIC",
                    }
                },
            ),
        )
        monkeypatch.setattr(
            pre_l2a,
            "commit_phenology_posterior_worldline",
            lambda *_a, **_kw: {"event_id": "phen-wl-edge3"},
        )

        captured_records: List[Dict[str, Any]] = []

        def fake_l1_run(
            inputs_arg, l0_out, raster_comp, asmae_out, asmae_run_rec, progress_cb=None
        ):
            captured_records.append(dict(asmae_run_rec or {}))
            ctx_pkg = SimpleNamespace(evidence_items=[])
            return SimpleNamespace(
                _context_package=ctx_pkg,
                static={},
                plot_timeseries=[],
                asmae_run_record=dict(asmae_run_rec or {}),
            )

        monkeypatch.setattr(
            orch_runner,
            "_safe_run",
            lambda lid, *args, progress_cb=None: orch_runner.LayerResult(
                layer_id=lid,
                status=orch_runner.LayerStatus.OK,
                output=fake_l1_run(*args, progress_cb=progress_cb),
            )
            if lid == LayerId.L1
            else orch_runner.LayerResult(layer_id=lid, status=orch_runner.LayerStatus.OK, output={}),
        )

        for requested_mode in ("standard", "quick_visual"):
            captured_records.clear()
            orch_inputs = OrchestratorInput(
                plot_namespace=PlotNamespace("tenant-edge3", "farm-edge3", "plot-edge3"),
                geometry_hash="geom-edge3",
                date_range={"start": "2026-08-01", "end": "2026-08-10"},
                crop_config={"crop_type": "wheat"},
                operational_context={
                    "asmae_mode": requested_mode,
                    "lat": 36.5,
                    "lng": 2.65,
                    "polygon_coords": [(2.65, 36.5), (2.66, 36.5), (2.66, 36.51)],
                    "raster_composites": {"NDVI": {}},
                },
            )
            orch_runner.run_orchestrator(orch_inputs, intent=Intent.DATA_QUERY)
            assert len(captured_records) >= 1
            assert captured_records[-1]["status"] == "skipped"
            assert captured_records[-1]["reason"] == "asmae_disabled_by_policy"
            assert captured_records[-1]["mode"] == requested_mode

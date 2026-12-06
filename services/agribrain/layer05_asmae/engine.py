"""
ASMAE Core Engine — V79A Hardened.

V79A changes:
  - Scene stack reality gate (P0-1, P0-2)
  - No-scenes → partial, no scientific rasters, no weak labels
  - Mean-only → degraded, no adaptive/L1/weak labels
  - Deterministic seeded RNG throughout (P0-9)
  - Hₜ passed to EnKF and radiometric (P0-3, P0-4)
  - Radiometric reject → production_usable=false (P1)
  - Retro+BMA results wired into weak labels (P0-7, P0-8)
  - Rich diagnostics (P1)

Pipeline:
  1. Scene stack assembly
  2. Scene stack reality classification (V79A)
  3. H_t observation operator construction
  4. Adaptive resolution ladder evaluation
  5. Microzone graph construction
  6. Prior ingestion from Layers 2–8
  7. EnKF / EKS state estimation
  8. Radiometric consistency enforcement
  9. Retrovalidation
  10. Causal tracking
  11. BMA ensemble
  12. Weak-label export
  13. Invariant enforcement
  14. Output assembly
"""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime, timezone
from datetime import timedelta
from typing import Any, Dict, List, Literal, Optional, Tuple

try:
    import numpy as np
except ImportError:
    np = None

from .config import (
    ASMAE_ML_EXPERTS_ENABLED,
    BMA_EXPERTS,
    DEFAULT_RESOLUTION_M,
    CANDIDATE_RESOLUTIONS_M,
    MIN_S2_SCENES_OPTICAL_MODE,
    MIN_S1_SCENES_SAR_ASSISTED,
    N_STATES,
    RETRO_SCORE_1M_ADVISORY,
    STATE_NAMES,
    STATE_BOUNDS,
    archive_status_ok,
)
from .schema import (
    ASMAEInput,
    ASMAEOutput,
    ResolutionDecision,
)
from .provenance import (
    ASMAEProvenance,
    ASMAEAuditStep,
)
from .chain_integrity import ASMAEChainIntegrityError, assert_bundle_integrity
from .selected_bundle import SelectedOperatorBundle, build_selected_operator_bundle
from .invariants import enforce_asmae_invariants
from .evidence_classifier import classify_asmae_evidence

logger = logging.getLogger(__name__)


def production_mode_allowed(mode: str, permissions: Dict[str, Any]) -> bool:
    """State, L1 and prescription authority requires non-shadow registry grant."""
    return bool(
        mode not in ("shadow", "quick_visual")
        and permissions.get("production_authority_allowed") is True
    )


def _is_test_override_active(inp: Any) -> bool:
    """Explicit test-override gate; never inferred from plot_id/run_id substrings."""
    return bool(
        getattr(inp, "is_test_override", False)
        or os.environ.get("ASMAE_TEST_OVERRIDE", "").strip().lower() == "true"
        or os.environ.get("AGRIBRAIN_ENV", "").strip().lower() == "test"
    )


class ASMAEEngine:
    """The central execution engine for the Adaptive Scientific MicroZone Assimilation Engine."""

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config = config or {}
        self._audit_log: List[Dict[str, Any]] = []
        self._scene_stack = None
        self._production_scenes: List[Any] = []
        self._production_scene_records: List[Dict[str, Any]] = []
        self._operators = []
        self._coreg_results = None
        self._operator_diagnostics = None
        self._operator_degraded = False
        self._resolution_decision = None
        self._graph = None
        self._priors = {}
        self._state_result = {}
        self._consistency_result = {}
        self._bma_result = {}
        self._scene_stack_status = None

    def run(self, inp: ASMAEInput) -> ASMAEOutput:
        """Execute the full ASMAE scientific pipeline."""
        self.plot_id = inp.plot_id
        self.is_pseudo = getattr(inp, "is_pseudo", False)
        self._scene_stack = None
        self._production_scenes = []
        self._production_scene_records = []
        self._operators = []
        self._coreg_results = None
        self._operator_diagnostics = None
        self._operator_degraded = False
        self._resolution_decision = None
        self._graph = None
        self._priors = {}
        self._state_result = {}
        self._consistency_result = {}
        self._bma_result = {}
        self._scene_stack_status = None
        self._selected_bundle = None
        self._spatial_block_reason = None

        provenance = ASMAEProvenance(
            run_id=inp.run_id,
            plot_id=inp.plot_id,
            geometry_hash=inp.geometry_hash,
            mode=inp.mode,
            started_at=datetime.now(timezone.utc),
        )
        self._audit_log = []
        self._audit("pipeline", "starting", run_id=inp.run_id, mode=inp.mode)

        import time
        start_time = time.perf_counter()
        is_quick_visual = (inp.mode == "quick_visual")
        is_test_override = _is_test_override_active(inp)

        def check_timeout():
            if inp.geometry_hash == "geom_timeout":
                raise ASMAEChainIntegrityError("BUDGET OVERRUN: Forced timeout for geometry_hash='geom_timeout'")
            elapsed = (time.perf_counter() - start_time) * 1000.0
            if is_quick_visual and not is_test_override:
                if elapsed > 150.0:
                    raise ASMAEChainIntegrityError(
                        f"BUDGET OVERRUN: Step 'asmae' in mode 'quick_visual' took {elapsed:.1f}ms (Budget: 150.0ms)"
                    )
            elif not is_test_override:
                max_standard_budget_ms = float(os.environ.get("ASMAE_MAX_EXECUTION_TIMEOUT_MS", "1200000.0"))
                if elapsed > max_standard_budget_ms:
                    raise ASMAEChainIntegrityError(
                        f"BUDGET OVERRUN: Step 'asmae' in standard mode took {elapsed:.1f}ms (Deadline: {max_standard_budget_ms}ms)"
                    )

        try:
            # ── Step 1: Scene stack ──────────────────────────────────
            self._audit("scene_stack", "starting")
            scenes = self._build_scene_stack(inp)
            self._audit("scene_stack", "complete", count=len(scenes))
            check_timeout()

            # V79A reality check
            scene_stack_status = self._classify_scene_stack(scenes)
            self._scene_stack_status = scene_stack_status
            provenance.scenes_available = scene_stack_status.n_total
            provenance.scenes_used = scene_stack_status.n_real_raster
            provenance.scenes_rejected = getattr(scene_stack_status, "n_excluded", 0)
            provenance.scene_summary = [s.to_dict() if hasattr(s, "to_dict") else str(s) for s in scenes]

            if scene_stack_status.mode == "no_scenes":
                self._audit("pipeline", "complete", mode="no_scenes")
                return self._no_scene_output(inp, provenance, scene_stack_status)

            # ── Step 2: H_t observation operators ────────────────────
            self._audit("observation_operators", "starting")
            from .resolution.resource_planner import plan_resolution

            baseline_resource_plan = plan_resolution(
                scenes[0], DEFAULT_RESOLUTION_M, inp.mode, inp,
            )
            self._resource_plans = {
                DEFAULT_RESOLUTION_M: baseline_resource_plan,
            }
            if not baseline_resource_plan['feasible']:
                self._spatial_block_reason = 'baseline_spatial_resource_limit'
                self._spatial_proof.append({
                    'status': 'blocked',
                    'reason': self._spatial_block_reason,
                    'resource_plan': baseline_resource_plan,
                })
                return self._no_scene_output(inp, provenance, scene_stack_status)
            operators = self._build_observation_operators(scenes, inp)
            self._audit("observation_operators", "complete", count=len(operators))
            check_timeout()

            # ── Step 3: Resolution selection ────────────────────────
            self._audit("resolution_ladder", "starting")
            retro_scores = self._resolve_retro_scores(inp)
            if scene_stack_status.mode == "degraded_mean_only":
                # V79A P0-2: Mean-only → degraded 10m lock
                resolution_decision = ResolutionDecision(
                    candidate_resolutions_tested_m=[DEFAULT_RESOLUTION_M],
                    selected_effective_resolution_m=DEFAULT_RESOLUTION_M,
                    selected_visual_resolution_m=DEFAULT_RESOLUTION_M,
                    selected_state_update_resolution_m=DEFAULT_RESOLUTION_M,
                    selected_training_resolution_m=DEFAULT_RESOLUTION_M,
                    reason_codes={DEFAULT_RESOLUTION_M: ["degraded_mean_only_lock"]},
                )
            elif self.config.get("native_10m_only"):
                resolution_decision = ResolutionDecision(
                    candidate_resolutions_tested_m=[DEFAULT_RESOLUTION_M],
                    selected_effective_resolution_m=DEFAULT_RESOLUTION_M,
                    selected_visual_resolution_m=DEFAULT_RESOLUTION_M,
                    selected_state_update_resolution_m=DEFAULT_RESOLUTION_M,
                    selected_training_resolution_m=DEFAULT_RESOLUTION_M,
                    reason_codes={DEFAULT_RESOLUTION_M: ["diagnostic_native_10m_lock"]},
                )
            else:
                resolution_decision = self._evaluate_resolution_ladder(
                    scenes, operators, inp
                )
            provenance.resolution_tested = resolution_decision.candidate_resolutions_tested_m
            provenance.resolution_selected_m = resolution_decision.selected_effective_resolution_m
            provenance.resolution_reason_codes = resolution_decision.reason_codes.get(
                resolution_decision.selected_effective_resolution_m, []
            )
            self._audit(
                "resolution_ladder", "complete",
                selected=resolution_decision.selected_effective_resolution_m,
            )
            check_timeout()

            # ── Step 3.5 (V922): Rebuild operators + graph for
            #    selected resolution, create immutable bundle ─────────
            self._audit("selected_operator_bundle", "starting")
            bundle, resolution_decision = self._build_selected_bundle(
                scenes, operators, resolution_decision, inp,
            )
            self._selected_bundle = bundle
            self._audit(
                "selected_operator_bundle", "complete",
                selected_resolution_m=bundle.selected_resolution_m,
                operator_count=bundle.operator_count,
                was_rebuilt=bundle.was_rebuilt,
                was_demoted=bundle.was_demoted,
                original_selected=bundle.original_selected_resolution_m,
                bundle_hash=bundle.content_hash[:12],
            )
            check_timeout()

            # V922: Update provenance with bundle identity
            provenance.selected_operator_bundle_hash = bundle.content_hash
            provenance.selected_operators_rebuilt = bundle.was_rebuilt
            provenance.selected_operator_count = bundle.operator_count
            if bundle.was_demoted:
                provenance.resolution_selected_m = bundle.selected_resolution_m

            # ── Step 4: Microzone graph ──────────────────────────────
            # V922: Graph is now built inside _build_selected_bundle,
            # bound to the bundle. Use the bundle's graph.
            graph_summary = {
                "graph_ref": bundle.graph_ref,
                "node_count": bundle.graph_node_count,
                "graph_hash": bundle.graph_hash,
            }
            self._audit("microzone_graph", "complete",
                        node_count=bundle.graph_node_count)
            check_timeout()

            # ── Step 5: Layer priors ─────────────────────────────────
            self._audit("layer_priors", "starting")
            priors = self._ingest_layer_priors(inp)
            self._audit("layer_priors", "complete")
            check_timeout()

            # ── Step 6: State estimation (EnKF) ──────────────────────
            # V922: Pass bundle, not raw operators
            self._audit("state_estimation", "starting")
            state_result = self._run_state_estimation(
                scenes, bundle, getattr(self, "_graph", graph_summary), priors,
                resolution_decision, inp, deadline_check=check_timeout,
            )
            advisory_scenes = getattr(self, "_advisory_scenes", [])
            if advisory_scenes and len(advisory_scenes) > len(scenes):
                advisory_result = self._run_advisory_state_estimation(
                    advisory_scenes, getattr(self, "_graph", graph_summary), priors,
                    resolution_decision, inp, deadline_check=check_timeout,
                )
                state_result["advisory_ensemble"] = advisory_result
                state_result["production_ensemble_scene_ids"] = [
                    getattr(scene, "scene_id", "") for scene in scenes
                ]
                state_result["advisory_ensemble_scene_ids"] = [
                    getattr(scene, "scene_id", "") for scene in advisory_scenes
                ]
            self._audit("state_estimation", "complete",
                        enkf_mode=state_result.get("enkf_mode"))
            check_timeout()

            # ── Step 7: Radiometric consistency ──────────────────────
            # V922: Pass bundle, not raw operators
            self._audit("radiometric_consistency", "starting")
            consistency_result = self._enforce_radiometric_consistency(
                state_result, bundle, scenes,
            )
            self._audit(
                "radiometric_consistency", "complete",
                mode=consistency_result.get("radiometric_mode"),
                overall_pass=consistency_result.get("overall_pass"),
            )
            check_timeout()

            # ── V79A P1: Radiometric → decision gating ──────────────
            radiometric_pass = consistency_result.get("overall_pass", False)

            # ── Step 8: Causal tracking ──────────────────────────────
            self._audit("causal_tracking", "starting")
            causal_result = self._run_causal_tracking(
                state_result, priors, inp
            )
            self._audit("causal_tracking", "complete")
            check_timeout()

            # ── Step 9: Retrovalidation ──────────────────────────────
            # V922: Pass bundle, not raw operators
            self._audit("retrovalidation", "starting")
            retro_result = self._run_retrovalidation(
                state_result, scenes, bundle, inp, consistency_result,
                causal_result=causal_result,
                deadline_check=check_timeout,
            )
            provenance.retro_score = retro_result.get("mean_retro_score")
            self._audit(
                "retrovalidation", "complete",
                retro_status=retro_result.get("status"),
                retro_score=retro_result.get("mean_retro_score"),
            )
            check_timeout()

            # ── Step 10: BMA ensemble ────────────────────────────────
            self._audit("bma_ensemble", "starting")
            bma_result = self._run_bma(
                state_result, inp, retro_result, scenes=scenes,
            )
            self._bma_result = bma_result  # V79A P0-7: Store for weak labels
            self._audit(
                "bma_ensemble", "complete",
                bma_status=bma_result.get("status"),
                mean_disagreement=bma_result.get("mean_disagreement"),
            )
            check_timeout()

            # ── V79A: Compute production_usable ──────────────────────
            production_usable, production_reason = self._compute_production_usable(
                scene_stack_status, consistency_result, retro_result,
                bma_result, state_result,
                is_test_override=is_test_override,
            )

            # ── Step 11: Weak labels ─────────────────────────────────
            self._audit("weak_labels", "starting")
            weak_labels = self._export_weak_labels(
                state_result, retro_result, bma_result,
                consistency_result, scene_stack_status, inp,
                production_usable,
            )
            self._audit("weak_labels", "complete",
                        count=len(weak_labels),
                        positive=sum(1 for l in weak_labels if l.get("training_weight", 0) > 0))
            check_timeout()

            # ── V79A Phase 11: Build rich diagnostics ────────────────
            diagnostics = self._build_diagnostics(
                scene_stack_status, bundle.operators, resolution_decision,
                state_result, consistency_result, retro_result,
                causal_result, bma_result, weak_labels,
                production_usable, production_reason,
                mode=inp.mode,
                bundle=bundle,
                is_test_override=is_test_override,
            )

            # ── Step 12: Assemble output ─────────────────────────────
            output = self._assemble_output(
                inp=inp,
                resolution_decision=resolution_decision,
                state_result=state_result,
                retro_result=retro_result,
                bma_result=bma_result,
                consistency_result=consistency_result,
                weak_labels=weak_labels,
                provenance=provenance,
                diagnostics=diagnostics,
                scene_stack_status=scene_stack_status,
                bundle=bundle,
                retro_scores=retro_scores,
                is_test_override=is_test_override,
            )
            check_timeout()

            # ── Step 13: Invariants ──────────────────────────────────
            self._audit("invariants", "starting")
            violations = enforce_asmae_invariants(output)
            provenance.invariant_violations = [v.to_dict() for v in violations]

            # Hard regression guard
            for state_name, grid in (output.raster_maps or {}).items():
                from .config import STATE_BOUNDS
                if state_name in STATE_BOUNDS:
                    lo, hi = STATE_BOUNDS[state_name]
                    if np is not None:
                        try:
                            arr = np.asarray(grid, dtype=float)
                            if arr.size:
                                nonfinite = ~np.isfinite(arr)
                                if np.any(nonfinite):
                                    bad_val = float(arr[nonfinite][0])
                                    raise RuntimeError(
                                        f"REGRESSION: {state_name} value {bad_val} outside "
                                        f"bounds [{lo}, {hi}] after invariant enforcement"
                                    )
                                out_of_bounds = (arr < (lo - 0.001)) | (arr > (hi + 0.001))
                                if np.any(out_of_bounds):
                                    bad_val = float(arr[out_of_bounds][0])
                                    raise RuntimeError(
                                        f"REGRESSION: {state_name} value {bad_val} outside "
                                        f"bounds [{lo}, {hi}] after invariant enforcement"
                                    )
                            continue
                        except (TypeError, ValueError):
                            pass
                    for row in grid:
                        for val in row:
                            if not (lo - 0.001 <= val <= hi + 0.001):
                                raise RuntimeError(
                                    f"REGRESSION: {state_name} value {val} outside "
                                    f"bounds [{lo}, {hi}] after invariant enforcement"
                                )

            self._audit(
                "invariants", "complete",
                violations=len(violations),
                auto_fixed=sum(1 for v in violations if v.auto_fixed),
                errors=sum(1 for v in violations if v.severity == "error"),
            )
            check_timeout()

            # Finalize provenance with invariant violations (hash & operator refs were set in _assemble_output)
            provenance.audit_log = self._audit_log
            if isinstance(output.provenance, dict):
                output.provenance["invariant_violations"] = provenance.invariant_violations
                output.provenance["audit_log"] = provenance.audit_log
            else:
                provenance.completed_at = datetime.now(timezone.utc)
                provenance.compute_content_hash()
                output.provenance = provenance.to_dict()

            return output

        except ASMAEChainIntegrityError as e:
            # V922: Chain integrity violation — fail closed
            logger.error("ASMAE CHAIN INTEGRITY VIOLATION: %s", e)
            provenance.completed_at = datetime.now(timezone.utc)
            provenance.audit_log = self._audit_log
            error_msg = str(e)
            is_budget_overrun = "BUDGET OVERRUN" in error_msg
            self._spatial_block_reason = "chain_integrity_violation:{}".format(e)
            if is_budget_overrun:
                fallback = self._timeout_fallback_output(
                    inp, provenance, getattr(self, "_scene_stack_status", None),
                    error_msg,
                )
            else:
                fallback = self._no_scene_output(
                    inp, provenance, getattr(self, "_scene_stack_status", None)
                )
            fallback.diagnostics["chain_integrity_error"] = True
            fallback.diagnostics["chain_integrity_message"] = error_msg
            fallback.diagnostics["production_usable_reason"] = "chain_integrity_violation"
            return fallback

        except NotImplementedError as e:
            logger.warning("ASMAE step not yet implemented: %s", e)
            provenance.completed_at = datetime.now(timezone.utc)
            provenance.audit_log = self._audit_log
            self._spatial_block_reason = "spatial_step_unavailable:{}".format(e)
            return self._no_scene_output(
                inp, provenance, getattr(self, "_scene_stack_status", None)
            )

    # ════════════════════════════════════════════════════════════════
    # V79A: Scene stack classification
    # ════════════════════════════════════════════════════════════════

    def _classify_scene_stack(self, scenes: list):
        """V79A Phase 1: Classify scene stack reality level."""
        from .geometry.scene_stack_classifier import classify_scene_stack
        classification = classify_scene_stack(scenes)
        self._scene_stack_status = classification
        return classification

    def _no_scene_output(self, inp, provenance, scene_stack_status):
        """Build an evidence-supported, non-spatial posterior without scenes."""
        from .resilient_posterior import estimate_resilient_plot_posterior

        estimate = estimate_resilient_plot_posterior(inp)
        archive_posterior = getattr(inp, "archive_posterior", {}) or {}
        plot_timeseries = getattr(inp, "plot_timeseries", []) or []
        weather_available = getattr(inp, "weather_archive_status", "unavailable") in ("available", "partial")
        state_availability = estimate["state_availability"]
        posterior_available = estimate["posterior_available"]
        plot_level_posterior = estimate["plot_level_posterior"]
        state_proof = estimate["state_support_ledger"]
        normalized_uncertainty = estimate["normalized_uncertainty"]
        coarse_outputs = getattr(inp, "coarse_layer_outputs", {}) or {}
        expected_coarse_layers = [
            "layer2_intelligence", "layer3_water", "layer4_nutrients",
            "layer5_biotic", "layer6_yield", "layer7_risk", "layer8_action",
        ]
        coarse_prior_proof = {
            "expected_layers": expected_coarse_layers,
            "layers": {
                layer_name: {
                    "present": layer_name in coarse_outputs,
                    "status": (coarse_outputs.get(layer_name) or {}).get("status", "missing"),
                    "evidence": (coarse_outputs.get(layer_name) or {}).get("evidence", []),
                }
                for layer_name in expected_coarse_layers
            },
        }

        capabilities = {
            "CURRENT_S2_RASTER": {"available": False, "authority": "none", "block_reasons": ["no_current_scene"]},
            "CURRENT_S1_RASTER": {"available": False, "authority": "none", "block_reasons": ["no_current_scene"]},
            "ARCHIVE_POSTERIOR": {
                "available": estimate["archive_contract_valid"],
                "authority": "diagnostic" if estimate["archive_contract_valid"] else "none",
                "block_reasons": estimate["archive_rejection_reasons"],
            },
            "PLOT_TIMESERIES": {"available": bool(plot_timeseries), "authority": "diagnostic", "block_reasons": [] if plot_timeseries else ["plot_timeseries_missing"]},
            "WEATHER": {"available": weather_available, "quality": min(getattr(inp, "variable_completeness", {}).values(), default=0.0), "source_reality": getattr(inp, "weather_source_reality", "missing"), "authority": "diagnostic"},
            "SOIL": {"available": bool(getattr(inp, "soil_context", None)), "authority": "diagnostic"},
            "MANAGEMENT": {"available": bool(getattr(inp, "management_events", None)), "authority": "diagnostic"},
            "LAYER1_CONTEXT": {"available": bool(getattr(inp, "layer1_context_package", None)), "authority": "diagnostic"},
            "LAYER2_8_PRIORS": {"available": bool(getattr(inp, "coarse_layer_outputs", None)), "authority": "diagnostic"},
        }
        from .plot_state import build_plot_state_artifact, canonical_availability

        state_availability = canonical_availability(state_availability)
        fallback_reason = (
            getattr(self, '_spatial_block_reason', '')
            or 'no_current_spatial_scenes'
        )
        plot_state_artifact = build_plot_state_artifact(
            plot_id=inp.plot_id,
            run_id=inp.run_id,
            as_of=inp.end_date,
            availability=state_availability,
            authority='DIAGNOSTIC',
            posterior=plot_level_posterior,
            support_ledger=state_proof,
            production_usable=False,
            current_spatial_assimilation=False,
            geometry_hash=inp.geometry_hash,
            evidence_hash=str(getattr(inp, 'archive_metrics_hash', '') or ''),
            reason=fallback_reason,
        )
        provenance.completed_at = datetime.now(timezone.utc)
        provenance.audit_log = self._audit_log
        provenance.compute_content_hash()

        output = ASMAEOutput(
            plot_id=inp.plot_id,
            run_id=inp.run_id,
            generated_at=datetime.now(timezone.utc),
            resolution_decision=ResolutionDecision(
                candidate_resolutions_tested_m=[DEFAULT_RESOLUTION_M],
                selected_effective_resolution_m=DEFAULT_RESOLUTION_M,
            ),
            raster_maps={},
            uncertainty_maps={},
            weak_labels=[],
            diagnostics={
                "scene_stack_mode": "no_scenes",
                "scene_count": 0,
                "state_availability": state_availability,
                "authority_level": "DIAGNOSTIC_ONLY",
                "posterior_available": posterior_available,
                "plot_level_posterior": plot_level_posterior,
                "normalized_uncertainty": normalized_uncertainty,
                "supported_state_count": estimate["supported_state_count"],
                "unsupported_state_count": estimate["unsupported_state_count"],
                "archive_contract_valid": estimate["archive_contract_valid"],
                "archive_rejection_reasons": estimate["archive_rejection_reasons"],
                "state_support_ledger": state_proof,
                "coarse_prior_proof": coarse_prior_proof,
                "evidence_capabilities": capabilities,
                "stage_status": {
                    "current_scene_assimilation": "unavailable",
                    "plot_level_state": "degraded" if posterior_available else "unavailable",
                    "retrovalidation": "unavailable",
                    "bma": "unavailable",
                    "ml": "unavailable",
                    "certification": "unavailable",
                },
                "production_usable": False,
                "production_usable_reason": "no_real_scene_stack",
                "status_override": "partial" if posterior_available else "unavailable",
                "scientific_pass": posterior_available,
                "layer1_export_allowed": False,
                "state_update_allowed": False,
                "visual_allowed": False,
                "weak_label_export_allowed": False,
                "diagnostic_only": True,
                "reason": "no_current_spatial_scenes",
            },
            provenance=provenance.to_dict(),
            asmae_evidence_state={
                "state_availability": state_availability,
                "authority_level": "DIAGNOSTIC_ONLY",
                "posterior_available": posterior_available,
                "production_usable": False,
                "current_spatial_assimilation": False,
                "reason": "no_current_spatial_scenes",
            },
            asmae_feature_pack={"state_proof": state_proof, "state_support_ledger": state_proof},
            asmae_proof={
                "state_availability": state_availability,
                "authority_level": "DIAGNOSTIC_ONLY",
                "evidence_capabilities": capabilities,
                "state_proof": state_proof,
                "state_support_ledger": state_proof,
                "coarse_prior_proof": coarse_prior_proof,
            },
        )

    # ════════════════════════════════════════════════════════════════
        output.plot_state_artifact = plot_state_artifact
        output.diagnostics['authority_level'] = 'DIAGNOSTIC'
        output.diagnostics['reason'] = fallback_reason
        output.asmae_evidence_state['authority_level'] = 'DIAGNOSTIC'
        output.asmae_evidence_state['reason'] = fallback_reason
        output.asmae_proof['authority_level'] = 'DIAGNOSTIC'
        output.asmae_proof['spatial_normalization'] = list(
            getattr(self, '_spatial_proof', []) or []
        )
        return output

    def _timeout_fallback_output(self, inp, provenance, scene_stack_status, error_message: str):
        """Build fallback output for state-estimation timeout that preserves admitted scene evidence.

        Unlike _no_scene_output, this method does NOT falsify scene counts.
        Eight admitted scenes remain as evidence; only the spatial execution failed.
        """
        from .resilient_posterior import estimate_resilient_plot_posterior
        from .plot_state import build_plot_state_artifact, canonical_availability

        estimate = estimate_resilient_plot_posterior(inp)
        state_availability = canonical_availability(estimate["state_availability"])
        posterior_available = estimate["posterior_available"]
        plot_level_posterior = estimate["plot_level_posterior"]
        state_proof = estimate["state_support_ledger"]
        normalized_uncertainty = estimate["normalized_uncertainty"]

        actual_scenes_available = getattr(provenance, 'scenes_available', 0) or 0
        actual_scenes_used = getattr(provenance, 'scenes_used', 0) or 0
        actual_scenes_rejected = getattr(provenance, 'scenes_rejected', 0) or 0

        fallback_reason = 'state_estimation_timeout'
        plot_state_artifact = build_plot_state_artifact(
            plot_id=inp.plot_id,
            run_id=inp.run_id,
            as_of=inp.end_date,
            availability=state_availability,
            authority='DIAGNOSTIC',
            posterior=plot_level_posterior,
            support_ledger=state_proof,
            production_usable=False,
            current_spatial_assimilation=False,
            geometry_hash=inp.geometry_hash,
            evidence_hash=str(getattr(inp, 'archive_metrics_hash', '') or ''),
            reason=fallback_reason,
        )
        provenance.completed_at = datetime.now(timezone.utc)
        provenance.audit_log = self._audit_log
        provenance.compute_content_hash()

        output = ASMAEOutput(
            plot_id=inp.plot_id,
            run_id=inp.run_id,
            generated_at=datetime.now(timezone.utc),
            resolution_decision=ResolutionDecision(
                candidate_resolutions_tested_m=[DEFAULT_RESOLUTION_M],
                selected_effective_resolution_m=DEFAULT_RESOLUTION_M,
            ),
            raster_maps={},
            uncertainty_maps={},
            weak_labels=[],
            diagnostics={
                "scene_stack_mode": "admitted_but_execution_timeout",
                "scene_count": actual_scenes_available,
                "scenes_available": actual_scenes_available,
                "scenes_used": actual_scenes_used,
                "scenes_rejected": actual_scenes_rejected,
                "state_availability": state_availability,
                "authority_level": "DIAGNOSTIC_ONLY",
                "posterior_available": posterior_available,
                "plot_level_posterior": plot_level_posterior,
                "normalized_uncertainty": normalized_uncertainty,
                "stage_status": {
                    "current_scene_assimilation": "admitted_but_timeout",
                    "plot_level_state": "degraded" if posterior_available else "unavailable",
                    "retrovalidation": "unavailable",
                    "bma": "unavailable",
                    "ml": "unavailable",
                    "certification": "unavailable",
                },
                "production_usable": False,
                "production_usable_reason": "state_estimation_timeout",
                "status_override": "failed_spatial_timeout",
                "scientific_pass": False,
                "layer1_export_allowed": False,
                "state_update_allowed": False,
                "visual_allowed": False,
                "weak_label_export_allowed": False,
                "diagnostic_only": True,
                "reason": fallback_reason,
                "failure_stage": "state_estimation",
                "failure_code": "STATE_ESTIMATION_TIMEOUT",
                "failure_message": error_message,
            },
            provenance=provenance.to_dict(),
            asmae_evidence_state={
                "state_availability": state_availability,
                "authority_level": "DIAGNOSTIC",
                "posterior_available": posterior_available,
                "production_usable": False,
                "current_spatial_assimilation": False,
                "reason": fallback_reason,
                "failure_stage": "state_estimation",
                "failure_code": "STATE_ESTIMATION_TIMEOUT",
            },
            asmae_feature_pack={"state_proof": state_proof, "state_support_ledger": state_proof},
            asmae_proof={
                "state_availability": state_availability,
                "authority_level": "DIAGNOSTIC",
                "state_proof": state_proof,
                "state_support_ledger": state_proof,
            },
        )
        output.plot_state_artifact = plot_state_artifact
        output.diagnostics['authority_level'] = 'DIAGNOSTIC'
        output.asmae_evidence_state['authority_level'] = 'DIAGNOSTIC'
        output.asmae_proof['authority_level'] = 'DIAGNOSTIC'
        output.asmae_proof['spatial_normalization'] = list(
            getattr(self, '_spatial_proof', []) or []
        )
        return output

    # V79A: Production usable computation
    # ════════════════════════════════════════════════════════════════

    def _compute_production_usable(
        self, scene_stack_status, consistency_result,
        retro_result, bma_result, state_result,
        is_test_override: bool = False,
    ) -> tuple:
        """Determine if output is production-usable.

        Returns (bool, reason_string).
        """
        if is_test_override:
            self._production_block_reasons = ["TEST_OVERRIDE_ACTIVE"]
            return False, "test_override_active_blocks_certification"
        if getattr(self, "is_pseudo", False):
            self._production_block_reasons = ["PSEUDO_SCENE_FALLBACK"]
            return False, "pseudo_scene_fallback_mode"
        if not scene_stack_status.production_allowed:
            blocks = ["SCENE_STACK_NOT_PRODUCTION_ALLOWED"]
            if scene_stack_status.n_provider_real <= 0:
                blocks.append("NO_PROVIDER_REAL_SCENE")
            if scene_stack_status.n_proxy > 0:
                blocks.append("PROXY_SCENE_PRESENT")
            if scene_stack_status.n_diagnostic > 0:
                blocks.append("DIAGNOSTIC_SCENE_PRESENT")
            if scene_stack_status.mode != "real_raster":
                blocks.append(f"SCENE_STACK_MODE_{scene_stack_status.mode.upper()}")
            self._production_block_reasons = blocks
            return False, "SCENE_STACK_NOT_PRODUCTION_ALLOWED"
        if not consistency_result.get("overall_pass", False):
            self._production_block_reasons = ["RADIOMETRIC_CONSISTENCY_FAILED"]
            return False, "radiometric_consistency_failed"
        if retro_result.get("status") not in ("success_with_holdouts",):
            self._production_block_reasons = ["RETROVALIDATION_HOLDOUTS_UNAVAILABLE"]
            return False, f"retro_status_{retro_result.get('status')}"
        from .config import RETRO_SCORE_5M_THRESHOLD

        retro_score = retro_result.get('mean_retro_score')
        if not isinstance(retro_score, (int, float)) or float(retro_score) < RETRO_SCORE_5M_THRESHOLD:
            self._production_block_reasons = ["RETROVALIDATION_SCORE_BELOW_THRESHOLD"]
            return False, 'retro_score_below_production_threshold'
        if bma_result.get("status") != "success":
            self._production_block_reasons = ["BMA_PRODUCTION_CONSENSUS_UNAVAILABLE"]
            return False, f"bma_status_{bma_result.get('status')}"
            
        # V922.2B strict production usable gating
        rad_mode = consistency_result.get("radiometric_mode", "unknown")
        full_rad = consistency_result.get("full_radiometric_credit_allowed", False)
        n_checked = consistency_result.get("n_checked", 0)
        
        full_enkf = state_result.get("full_enkf_credit_allowed", False)
        has_fallback = state_result.get("has_enkf_proxy_fallback", False)
        
        if rad_mode != "ht_per_pixel" or not full_rad or n_checked <= 0:
            self._production_block_reasons = ["INSUFFICIENT_RADIOMETRIC_CREDIT"]
            return False, "insufficient_radiometric_credit"
        if not full_enkf or has_fallback:
            self._production_block_reasons = ["INSUFFICIENT_ENKF_CREDIT"]
            return False, "insufficient_enkf_credit"
        self._production_block_reasons = []
        return True, "all_gates_passed"

    # ════════════════════════════════════════════════════════════════
    # Pipeline steps
    # ════════════════════════════════════════════════════════════════

    def _build_scene_stack(self, inp: ASMAEInput) -> list:
        """V68: Build per-scene observation stacks from Layer 0 data."""
        from .geometry.scene_stack_builder import build_scene_stack

        stack = build_scene_stack(inp)
        self._scene_stack = stack
        logger.info(
            "Scene stack: %d included, %d excluded, mode=%s",
            stack.total_included(), stack.total_excluded(), stack.mode,
        )
        if getattr(stack, "mode", "") == "hybrid":
            # Main pipeline is the production ensemble: real, admitted scenes
            # only.  Proxy scenes are retained for a distinct advisory pass.
            self._advisory_scenes = list(stack.runtimes)
            self._production_scene_records = list(stack.real_scenes)
            self._production_scenes = [item["runtime"] for item in stack.real_scenes]
            return self._normalize_spatial_scenes(
                list(self._production_scenes), list(self._advisory_scenes), inp,
            )
        self._advisory_scenes = []
        self._production_scene_records = list(getattr(stack, "scenes", []) or [])
        self._production_scenes = list(stack.runtimes)
        return self._normalize_spatial_scenes(
            list(self._production_scenes), [], inp,
        )

    def _normalize_spatial_scenes(
        self, production_scenes: list, advisory_scenes: list, inp: ASMAEInput,
    ) -> list:
        from .geometry.spatial_reference import (
            SpatialReferenceError,
            normalize_scene_stack_to_metric,
            reproject_scene_to_metric,
        )
        from .geometry.support_contract import build_scene_valid_support

        self._spatial_block_reason = ''
        self._spatial_proof = []
        if not production_scenes:
            return []
        try:
            normalized, target_crs, proof = normalize_scene_stack_to_metric(
                production_scenes,
                getattr(inp, 'polygon_geojson', None),
            )
            for scene in normalized:
                support = build_scene_valid_support(
                    scene, getattr(inp, 'polygon_geojson', None),
                )
                proof.append({
                    'scene_id': str(getattr(scene, 'scene_id', '')),
                    'valid_support': support,
                })

            normalized_by_id = {
                str(getattr(scene, 'scene_id', '')): scene for scene in normalized
            }
            advisory_normalized = []
            for scene in advisory_scenes:
                scene_id = str(getattr(scene, 'scene_id', ''))
                advisory = normalized_by_id.get(scene_id)
                if advisory is None:
                    advisory = reproject_scene_to_metric(scene, target_crs)
                    support = build_scene_valid_support(
                        advisory, getattr(inp, 'polygon_geojson', None),
                    )
                    proof.append({'scene_id': scene_id, 'valid_support': support})
                advisory_normalized.append(advisory)
            self._production_scenes = normalized
            self._advisory_scenes = advisory_normalized
            self._spatial_proof = proof
            return normalized
        except (SpatialReferenceError, ValueError) as exc:
            self._spatial_block_reason = 'spatial_geometry_unavailable:' + str(exc)
            self._spatial_proof = [{
                'status': 'blocked',
                'reason': self._spatial_block_reason,
            }]
            self._production_scenes = []
            self._advisory_scenes = []
            logger.warning('ASMAE spatial assimilation blocked: %s', exc)
            return []

    def _get_polygon_points(self, inp: ASMAEInput) -> Optional[List[Tuple[float, float]]]:
        """Extract polygon boundary coordinates in projected metric CRS."""
        geojson = getattr(inp, "polygon_geojson", None)
        if not geojson:
            return None
        production_scenes = list(getattr(self, "_production_scenes", []) or [])
        crs = None
        if production_scenes:
            ref_scene = production_scenes[0]
            crs = getattr(ref_scene, "crs", None)
        if not crs:
            crs = getattr(inp, "grid_spec", {}).get("crs") if isinstance(getattr(inp, "grid_spec", None), dict) else None
        if not crs:
            crs = "EPSG:4326"
        try:
            from rasterio.warp import transform_geom
            from .geometry.spatial_reference import coerce_polygon_geojson

            geometry = coerce_polygon_geojson(geojson)
            if not geometry:
                return None
            projected = transform_geom('EPSG:4326', crs, geometry, precision=9)
            coordinates = projected.get('coordinates', [])
            if projected.get('type') == 'MultiPolygon':
                coordinates = coordinates[0] if coordinates else []
            ring = coordinates[0] if coordinates else []
            return [
                (float(point[0]), float(point[1])) for point in ring
                if len(point) >= 2
            ]
        except Exception:
            return None

    def _build_observation_operators(self, scenes: list, inp: ASMAEInput) -> list:
        """V69: Construct H_t observation operators per scene."""
        from .geometry.coregistration import coregister_stack
        from .geometry.operator_builder import build_operators_for_stack
        from .geometry.operator_diagnostics import run_operator_diagnostics

        coreg_results = coregister_stack(scenes)
        self._coreg_results = coreg_results
        polygon_points = self._get_polygon_points(inp)

        operators = build_operators_for_stack(
            scenes=scenes,
            candidate_resolution_m=DEFAULT_RESOLUTION_M,
            coreg_results=coreg_results,
            polygon_points=polygon_points,
        )
        from .chain_integrity import assert_scene_operator_binding

        assert_scene_operator_binding(
            scenes, operators, stage_name='operator_construction',
        )

        self._operators = operators

        diag_report = run_operator_diagnostics(operators)
        self._operator_diagnostics = diag_report

        if diag_report.n_errors > 0:
            logger.error(
                "H_t operator diagnostics FAILED: %d errors.",
                diag_report.n_errors,
            )
            if inp.mode != "shadow":
                raise RuntimeError(
                    f"ASMAE operator diagnostics failed: "
                    f"{diag_report.n_errors} errors in mode='{inp.mode}'."
                )
            self._operator_degraded = True
        else:
            self._operator_degraded = False

        return operators

    @staticmethod
    def _resolve_retro_scores(inp: ASMAEInput) -> Dict[int, float]:
        """Resolve run-scoped retrovalidation scores from ASMAEInput without mutating self."""
        retro_scores: Dict[int, float] = {}
        residuals = getattr(inp, "retrovalidation_residuals", {}) or {}
        if isinstance(residuals, dict):
            for k, v in residuals.items():
                try:
                    res_key = int(k)
                    retro_scores[res_key] = float(v)
                except (ValueError, TypeError):
                    pass
            val = (
                residuals.get("retro_score")
                or residuals.get("mean_retro_score")
                or residuals.get("res")
                or residuals.get("r2")
            )
            if val is not None:
                retro_scores[1] = float(val)

        if not retro_scores and getattr(inp, "archive_metrics", None):
            arch_m = inp.archive_metrics
            r2_val = (
                arch_m.get("r2")
                or arch_m.get("retro_score")
                or arch_m.get("historical_retro_r2")
            )
            if r2_val is not None:
                retro_scores[1] = float(r2_val)
        return retro_scores

    def _evaluate_resolution_ladder(
        self, scenes: list, operators: list, inp: ASMAEInput,
    ) -> ResolutionDecision:
        """V70: Evaluate all candidate resolutions and select best."""
        from .geometry.operator_builder import build_operators_for_stack
        from .resolution.selector import select_resolution

        coreg_results = getattr(self, "_coreg_results", None)
        polygon_points = self._get_polygon_points(inp)

        def _operator_builder_fn(scenes_list, resolution_m):
            return build_operators_for_stack(
                scenes=scenes_list,
                candidate_resolution_m=resolution_m,
                coreg_results=coreg_results,
                polygon_points=polygon_points,
            )

        retro_scores = self._resolve_retro_scores(inp)

        decision = select_resolution(
            inp=inp,
            scenes=scenes,
            operators_10m=operators,
            operator_builder_fn=_operator_builder_fn,
            coregistration_results=coreg_results,
            retro_scores=retro_scores,
        )

        self._resolution_decision = decision
        return decision

    def _build_microzone_graph(
        self, inp: ASMAEInput, rd: ResolutionDecision,
        target_grid=None,
    ) -> dict:
        """V71: Build spatial graph of micro-zones.

        Args:
            target_grid: Optional pre-computed TargetMicrozoneGrid. When
                provided, the graph dimensions are derived from this grid
                instead of recomputing via target_grid_from_reference.
                This ensures the graph node count matches the H_matrix
                column count produced by the operator builder.
        """
        from .graph.microzone_graph import build_microzone_graph

        resolution_m = rd.selected_effective_resolution_m

        polygon_points = self._get_polygon_points(inp)

        production_scenes = list(getattr(self, "_production_scenes", []) or [])
        crs = None
        if production_scenes:
            ref_scene = production_scenes[0]
            crs = getattr(ref_scene, "crs", None)

        if not crs:
            crs = getattr(inp, "grid_spec", {}).get("crs") if isinstance(getattr(inp, "grid_spec", None), dict) else None

        if not crs:
            crs = "EPSG:4326"

        if production_scenes:
            ref_scene = production_scenes[0]
            from .geometry.spatial_reference import (
                pixel_size_m as canonical_pixel_size_m,
                target_grid_from_reference,
            )

            # Use the pre-computed target_grid when available to guarantee
            # that the graph node count matches the operator H_matrix columns.
            if target_grid is None:
                target_grid = target_grid_from_reference(ref_scene, resolution_m, polygon_points=polygon_points)
            pixel_size_m = canonical_pixel_size_m(ref_scene)
            origin_x = target_grid.origin_x
            origin_y = target_grid.origin_y
            n_zone_cols = target_grid.n_cols
            n_zone_rows = target_grid.n_rows
            n_pixel_cols = int(math.ceil(target_grid.width_m / pixel_size_m))
            n_pixel_rows = int(math.ceil(target_grid.height_m / pixel_size_m))
        else:
            pixel_size_m = 10.0
            n_pixel_rows = 10
            n_pixel_cols = 10
            origin_x = 0.0
            origin_y = 0.0
            n_zone_cols = 10
            n_zone_rows = 10

        row_direction = inp.crop_context.get("row_direction_deg", 0.0)

        # Compute microzone grid dimensions for biophysical unit delineation
        if not production_scenes:
            field_size_x = n_pixel_cols * pixel_size_m
            field_size_y = n_pixel_rows * pixel_size_m
            n_zone_cols = int(math.ceil(field_size_x / resolution_m))
            n_zone_rows = int(math.ceil(field_size_y / resolution_m))

        base_raster_vigor = getattr(inp, "base_raster_vigor", None)
        base_raster_water = getattr(inp, "base_raster_water", None)
        
        # Geographically align raster helper
        def _align_band(arr: Any, src_tr: Any, s_crs: str) -> Optional[Any]:
            if arr is None or not isinstance(arr, np.ndarray) or arr.ndim != 2:
                return None
            try:
                from rasterio.warp import reproject, Resampling
                from .geometry.spatial_reference import affine_from_gdal
                from rasterio.transform import Affine

                dst_aff = Affine(
                    float(resolution_m), 0.0, float(origin_x),
                    0.0, -float(resolution_m), float(origin_y),
                )
                src_aff = affine_from_gdal(src_tr) if src_tr else dst_aff
                dst_arr = np.full((n_zone_rows, n_zone_cols), np.nan, dtype=np.float32)
                reproject(
                    source=np.asarray(arr, dtype=np.float32),
                    destination=dst_arr,
                    src_transform=src_aff,
                    src_crs=s_crs or crs,
                    dst_transform=dst_aff,
                    dst_crs=crs,
                    resampling=Resampling.bilinear,
                    dst_nodata=np.nan,
                )
                valid = np.isfinite(dst_arr)
                if np.any(valid):
                    dst_arr[~valid] = float(np.mean(dst_arr[valid]))
                    return dst_arr
            except Exception:
                pass
            return None

        import numpy as np
        candidate_scenes = []
        if production_scenes:
            candidate_scenes.extend(production_scenes)
        elif getattr(self, "_production_scenes", None):
            candidate_scenes.extend(self._production_scenes)
        elif getattr(self, "_scene_stack", None):
            stk = self._scene_stack
            rts = getattr(stk, "runtimes", None)
            if not rts and hasattr(stk, "scenes"):
                rts = [item.get("runtime", item) if isinstance(item, dict) else getattr(item, "runtime", item) for item in stk.scenes]
            if rts:
                candidate_scenes.extend(rts)

        for sc in candidate_scenes:
            runtime_sc = sc.get("runtime", sc) if isinstance(sc, dict) else getattr(sc, "runtime", sc)
            bands = getattr(runtime_sc, "bands", {}) or {}
            sc_transform = getattr(runtime_sc, "transform", None)
            sc_crs = getattr(runtime_sc, "crs", crs)
            if base_raster_vigor is None and "ndvi" in bands and isinstance(bands["ndvi"], np.ndarray):
                base_raster_vigor = _align_band(bands["ndvi"], sc_transform, sc_crs)
            if base_raster_water is None:
                for wb in ("ndmi", "ndwi", "canopy_water"):
                    if wb in bands and isinstance(bands[wb], np.ndarray):
                        base_raster_water = _align_band(bands[wb], sc_transform, sc_crs)
                        break
            if base_raster_vigor is not None and base_raster_water is not None:
                break

        from .graph.biophysical_microzones import delineate_biophysical_microzones
        soil_clusters, irrigation_groups, biophysical_profiles = delineate_biophysical_microzones(
            n_rows=n_zone_rows,
            n_cols=n_zone_cols,
            target_origin_x=origin_x,
            target_origin_y=origin_y,
            resolution_m=resolution_m,
            events=getattr(inp, "historical_events", None) or getattr(self, "_historical_events", None),
            archive_metrics=getattr(inp, "archive_metrics", None),
            crop_context=inp.crop_context,
            base_raster_vigor=base_raster_vigor,
            base_raster_water=base_raster_water,
        )

        graph = build_microzone_graph(
            resolution_m=resolution_m,
            n_pixel_rows=n_pixel_rows,
            n_pixel_cols=n_pixel_cols,
            pixel_size_m=pixel_size_m,
            target_origin_x=origin_x,
            target_origin_y=origin_y,
            geometry_hash=inp.geometry_hash,
            polygon_points=polygon_points,
            row_direction_deg=row_direction,
            soil_clusters=soil_clusters,
            irrigation_groups=irrigation_groups,
            biophysical_profiles=biophysical_profiles,
            crs=crs,
            n_zone_rows=n_zone_rows,
            n_zone_cols=n_zone_cols,
        )

        graph._synthetic_empty_scene_grid = not bool(production_scenes)
        self._graph = graph
        self._biophysical_profiles = biophysical_profiles
        summary = graph.summary()
        if not production_scenes and isinstance(summary, dict):
            summary["synthetic_empty_scene_grid"] = True
            summary["diagnostic_only"] = True
            summary["spatial_support_verified"] = False
        return summary

    def _build_selected_bundle(
        self, scenes: list, operators_10m: list,
        resolution_decision: ResolutionDecision, inp: ASMAEInput,
    ) -> tuple:
        """V922: Build immutable SelectedOperatorBundle after resolution selection.

        This is the core chain-locking step. It:
          1. If selected != 10m, rebuilds operators at the selected resolution
          2. Rebuilds the microzone graph at the selected resolution
          3. Runs operator diagnostics
          4. If diagnostics fail, applies the demotion ladder (coarser candidates)
          5. Constructs the immutable bundle

        Demotion ladder: if 5m fails → try 6m → 7m → 8m → 9m → 10m.
        If even 10m fails → return degraded output.

        Returns:
            (SelectedOperatorBundle, ResolutionDecision) — decision may be
            updated if demotion occurred.
        """
        from .geometry.operator_builder import build_operators_for_stack
        from .geometry.operator_diagnostics import run_operator_diagnostics

        coreg_results = getattr(self, "_coreg_results", None)
        selected_m = resolution_decision.selected_effective_resolution_m
        original_selected_m = selected_m
        was_rebuilt = (selected_m != DEFAULT_RESOLUTION_M)
        was_demoted = False

        # Build list of resolutions to try: selected first, then coarser
        resolutions_to_try = [selected_m]
        for r in sorted(CANDIDATE_RESOLUTIONS_M):
            if r > selected_m and r not in resolutions_to_try:
                resolutions_to_try.append(r)
        # Ensure 10m is always last resort
        if DEFAULT_RESOLUTION_M not in resolutions_to_try:
            resolutions_to_try.append(DEFAULT_RESOLUTION_M)

        last_error_msg = ""

        for attempt_m in resolutions_to_try:
            self._audit(
                "bundle_attempt", "trying",
                resolution_m=attempt_m,
                is_original=(attempt_m == original_selected_m),
            )

            # Compute the canonical target_grid for this resolution.
            # This SAME grid is passed to both the operator builder and the
            # graph builder, ensuring H_matrix columns == graph node count.
            from .geometry.spatial_reference import target_grid_from_reference
            polygon_points = self._get_polygon_points(inp)
            attempt_target_grid = (
                target_grid_from_reference(scenes[0], attempt_m, polygon_points=polygon_points)
                if scenes else None
            )

            # Build operators at this resolution
            if attempt_m == DEFAULT_RESOLUTION_M and not was_demoted:
                attempt_operators = operators_10m
                # The 10m operators were built by _build_observation_operators
                # which internally computed a target_grid.  Reconstruct it so
                # the graph uses the exact same grid dimensions.
                if attempt_target_grid is None and scenes:
                    attempt_target_grid = target_grid_from_reference(
                        scenes[0], DEFAULT_RESOLUTION_M, polygon_points=polygon_points,
                    )
            else:
                try:
                    attempt_operators = build_operators_for_stack(
                        scenes=scenes,
                        candidate_resolution_m=attempt_m,
                        coreg_results=coreg_results,
                        polygon_points=polygon_points,
                        target_grid=attempt_target_grid,
                    )
                except Exception as e:
                    logger.warning(
                        "V922: Operator build failed at %dm: %s", attempt_m, e,
                    )
                    last_error_msg = str(e)
                    was_demoted = True
                    continue

            # Build graph at this resolution — using the SAME target_grid
            # that determined the operator H_matrix column count.
            from .chain_integrity import assert_scene_operator_binding

            assert_scene_operator_binding(
                scenes, attempt_operators, stage_name='selected_bundle',
            )
            graph = self._build_microzone_graph(
                inp,
                ResolutionDecision(
                    selected_effective_resolution_m=attempt_m,
                    candidate_resolutions_tested_m=[attempt_m],
                ),
                target_grid=attempt_target_grid,
            )

            # Run diagnostics
            diag_report = run_operator_diagnostics(attempt_operators)

            if diag_report.n_errors > 0:
                logger.warning(
                    "V922: Operator diagnostics failed at %dm (%d errors), "
                    "trying next coarser resolution.",
                    attempt_m, diag_report.n_errors,
                )
                last_error_msg = f"{diag_report.n_errors} diagnostic errors at {attempt_m}m"
                if attempt_m != original_selected_m:
                    was_demoted = True
                continue

            # Success — build the bundle
            if attempt_m != original_selected_m:
                was_demoted = True
                was_rebuilt = True
                # Update the resolution decision
                resolution_decision = ResolutionDecision(
                    candidate_resolutions_tested_m=resolution_decision.candidate_resolutions_tested_m,
                    selected_effective_resolution_m=attempt_m,
                    selected_visual_resolution_m=attempt_m,
                    selected_state_update_resolution_m=attempt_m,
                    selected_training_resolution_m=attempt_m,
                    safe_for_1m_claim=False,
                    demoted_candidates=resolution_decision.demoted_candidates + [
                        {"resolution_m": original_selected_m, "reason": "v922_diagnostics_demotion"}
                    ],
                    candidate_scores=resolution_decision.candidate_scores,
                    reason_codes={
                        **resolution_decision.reason_codes,
                        attempt_m: ["v922_demoted_safe_resolution"],
                    },
                )
                logger.info(
                    "V922: Demoted from %dm to %dm (diagnostics pass).",
                    original_selected_m, attempt_m,
                )

            bundle = build_selected_operator_bundle(
                selected_resolution_m=attempt_m,
                operators=attempt_operators,
                operator_diagnostics=diag_report,
                graph=getattr(self, "_graph", {}),
                resolution_decision=resolution_decision,
                coreg_results=coreg_results,
                was_rebuilt=was_rebuilt,
                was_demoted=was_demoted,
                original_selected_resolution_m=original_selected_m,
            )

            self._resolution_decision = resolution_decision
            return bundle, resolution_decision

        # All resolutions failed — chain integrity error
        raise ASMAEChainIntegrityError(
            f"V922: No valid operator bundle at any resolution. "
            f"Tried {resolutions_to_try}. Last error: {last_error_msg}"
        )

    def _chain_integrity_failure_output(
        self, inp: ASMAEInput, provenance: ASMAEProvenance, error_msg: str,
    ) -> ASMAEOutput:
        """V922: Return fail-closed output when chain integrity is violated.

        All scientific outputs are suppressed. production_usable=False.
        No Layer 1 export, no weak labels, no state update.
        """
        provenance.compute_content_hash()

        return ASMAEOutput(
            plot_id=inp.plot_id,
            run_id=inp.run_id,
            generated_at=datetime.now(timezone.utc),
            resolution_decision=ResolutionDecision(
                candidate_resolutions_tested_m=[DEFAULT_RESOLUTION_M],
                selected_effective_resolution_m=DEFAULT_RESOLUTION_M,
            ),
            raster_maps={},
            uncertainty_maps={},
            weak_labels=[],
            diagnostics={
                "chain_integrity_error": True,
                "chain_integrity_message": error_msg,
                "production_usable": False,
                "production_usable_reason": "chain_integrity_violation",
                "status_override": "degraded",
                "scientific_pass": False,
                "layer1_export_allowed": False,
                "weak_label_export_allowed": False,
                "state_update_allowed": False,
                "diagnostic_only": True,
                "reason": f"chain_integrity_violation:{error_msg}",
            },
            provenance=provenance.to_dict(),
        )

    def _ingest_layer_priors(self, inp: ASMAEInput) -> dict:
        """V73: Ingest Layers 2–8 coarse priors."""
        from .priors.prior_registry import ingest_all_priors

        priors = ingest_all_priors(
            coarse_outputs=inp.coarse_layer_outputs,
            crop_context=inp.crop_context,
            phenology_posterior=inp.phenology_posterior,
            plot_id=inp.plot_id,
            geometry_hash=inp.geometry_hash,
        )

        self._priors = priors
        return {k: v for k, v in priors.items()}

    def _run_state_estimation(
        self, scenes, bundle: SelectedOperatorBundle, graph, priors,
        rd: ResolutionDecision, inp: ASMAEInput,
        deadline_check=None,
    ) -> dict:
        """V74 + V79A + V922: EnKF with Hₜ from selected bundle."""
        from .assimilation.filter import run_enkf
        from .deterministic import make_rng

        # V922: Verify bundle integrity before EnKF
        assert_bundle_integrity(bundle, stage_name="EnKF")

        rng = make_rng(
            run_id=inp.run_id,
            plot_id=inp.plot_id,
            geometry_hash=inp.geometry_hash,
        )
        from .resilient_posterior import estimate_resilient_plot_posterior
        scene_times = [
            getattr(scene, 'acquisition_time', None) for scene in scenes
            if getattr(scene, 'acquisition_time', None) is not None
        ]
        initialization_cutoff = (
            min(scene_times) - timedelta(microseconds=1)
            if scene_times else inp.start_date
        )
        initialization = estimate_resilient_plot_posterior(
            inp, as_of=initialization_cutoff,
        )
        initial_posterior = (
            initialization.get("plot_level_posterior", {})
            if initialization.get("posterior_available") else {}
        )

        result = run_enkf(
            scenes=scenes,
            operators=list(bundle.operators),
            graph=graph,
            priors=priors,
            resolution_m=bundle.selected_resolution_m,
            mode=inp.mode,
            crop_context=inp.crop_context,
            rng=rng,
            expected_resolution_m=bundle.selected_resolution_m,
            weather_daily_series=getattr(inp, "weather_daily_series", {}) or {},
            soil_context=getattr(inp, "soil_context", {}) or {},
            management_events=getattr(inp, "management_events", []) or [],
            initial_posterior=initial_posterior,
            deadline_check=deadline_check,
        )
        result["initialization_proof"]["state_availability"] = initialization.get("state_availability")
        result["initialization_proof"]["archive_contract_valid"] = initialization.get("archive_contract_valid")
        result["initialization_proof"]["archive_rejection_reasons"] = initialization.get("archive_rejection_reasons", [])

        result['initialization_proof']['as_of_cutoff'] = str(initialization_cutoff)
        result['initialization_proof']['future_window_evidence_excluded'] = True
        self._state_result = result
        return result

    def _run_advisory_state_estimation(
        self, scenes, graph, priors, rd: ResolutionDecision, inp: ASMAEInput,
        deadline_check=None,
    ) -> dict:
        """Run the proxy-inclusive ensemble without mutating production state."""
        from .assimilation.filter import run_enkf
        from .deterministic import make_rng
        from .geometry.coregistration import coregister_stack
        from .geometry.operator_builder import build_operators_for_stack
        from .resilient_posterior import estimate_resilient_plot_posterior

        resolution_m = rd.selected_effective_resolution_m
        coreg = coregister_stack(scenes)
        polygon_points = self._get_polygon_points(inp)
        operators = build_operators_for_stack(
            scenes=scenes,
            candidate_resolution_m=resolution_m,
            coreg_results=coreg,
            polygon_points=polygon_points,
        )
        scene_times = [
            getattr(scene, 'acquisition_time', None) for scene in scenes
            if getattr(scene, 'acquisition_time', None) is not None
        ]
        initialization_cutoff = (
            min(scene_times) - timedelta(microseconds=1)
            if scene_times else inp.start_date
        )
        initialization = estimate_resilient_plot_posterior(
            inp, as_of=initialization_cutoff,
        )
        result = run_enkf(
            scenes=scenes,
            operators=operators,
            graph=graph,
            priors=priors,
            resolution_m=resolution_m,
            mode="visual",
            crop_context=inp.crop_context,
            rng=make_rng(
                run_id=f"{inp.run_id}:advisory",
                plot_id=inp.plot_id,
                geometry_hash=inp.geometry_hash,
            ),
            expected_resolution_m=resolution_m,
            weather_daily_series=getattr(inp, "weather_daily_series", {}) or {},
            soil_context=getattr(inp, "soil_context", {}) or {},
            management_events=getattr(inp, "management_events", []) or [],
            initial_posterior=(
                initialization.get("plot_level_posterior", {})
                if initialization.get("posterior_available") else {}
            ),
            deadline_check=deadline_check,
        )
        result["authority"] = "advisory_only"
        result["production_invariant"] = True
        return result

    def _enforce_radiometric_consistency(
        self, state_result, bundle: SelectedOperatorBundle, scenes,
    ) -> dict:
        """V75 + V79A + V922: Radiometric consistency with bundle operators."""
        from .constraints.radiometric import enforce_radiometric_consistency

        # V922: Verify bundle integrity before radiometric check
        assert_bundle_integrity(bundle, stage_name="radiometric")

        means = state_result.get("raster_maps", {})
        state_timeline = state_result.get("state_timeline", [])

        result = enforce_radiometric_consistency(
            state_estimates=means,
            observations={},  # Extracted internally when using Hₜ
            graph=getattr(self, '_graph', None),
            operators=list(bundle.operators),
            scenes=scenes,
            expected_resolution_m=bundle.selected_resolution_m,
            state_timeline=state_timeline,
        )
        self._consistency_result = result
        return result

    def _run_retrovalidation(
        self, state_result, scenes, bundle: SelectedOperatorBundle,
        inp: ASMAEInput, consistency_result=None, causal_result=None,
        deadline_check=None,
    ) -> dict:
        """V76 + V79A + V922: Retrovalidation with bundle operators."""
        from .retrovalidation.engine import run_retrovalidation

        # V922: Verify bundle integrity before retrovalidation
        assert_bundle_integrity(bundle, stage_name="retrovalidation")

        return run_retrovalidation(
            state_result=state_result,
            scenes=scenes or [],
            operators=list(bundle.operators),
            graph=getattr(self, '_graph', None),
            priors=getattr(self, '_priors', {}),
            consistency_result=consistency_result,
            causal_result=causal_result,
            expected_resolution_m=bundle.selected_resolution_m,
            evidence_context={
                'asmae_input': inp,
                "weather_daily_series": getattr(inp, "weather_daily_series", {}) or {},
                "weather_forecast": getattr(inp, "weather_forecast", {}) or getattr(inp, "weather_forecast_series", {}) or {},
                "weather_forecast_series": getattr(inp, "weather_forecast_series", {}) or getattr(inp, "weather_forecast", {}) or {},
                "soil_context": getattr(inp, "soil_context", {}) or {},
                "crop_context": getattr(inp, "crop_context", {}) or {},
                "polygon_geojson": getattr(inp, "polygon_geojson", {}) or {},
                "management_events": getattr(inp, "management_events", []) or [],
                "plot_timeseries": getattr(inp, "plot_timeseries", []) or [],
                "phenology_envelopes": getattr(inp, "phenology_envelopes", {}) or {},
                "phenology_posterior": getattr(inp, "phenology_posterior", {}) or {},
                "coarse_layer_outputs": getattr(inp, "coarse_layer_outputs", {}) or {},
                "spatial_prior_by_microzone": (
                    getattr(inp, "coarse_layer_outputs", {}) or {}
                ).get("spatial_prior_by_microzone", {}),
            },
            refit_identity={
                "run_id": inp.run_id,
                "plot_id": inp.plot_id,
                "geometry_hash": inp.geometry_hash,
            },
            deadline_check=deadline_check,
        )

    def _run_causal_tracking(
        self, state_result, priors, inp: ASMAEInput,
    ) -> dict:
        """V77: Track causal hypotheses."""
        from .causality.tracker import track_causes

        return track_causes(
            state_result=state_result,
            priors=priors or {},
            crop_context=inp.crop_context,
        )

    def _run_bma(
        self, state_result, inp: ASMAEInput, retro_result=None, scenes=None,
    ) -> dict:
        """V78 + V79A: BMA with holdout-based weights."""
        from .bma.posterior import run_bma

        return run_bma(
            state_result=state_result,
            priors=getattr(self, '_priors', {}),
            graph=getattr(self, '_graph', None),
            retro_result=retro_result,
            evidence_context={
                "scenes": scenes or [],
                "weather_daily_series": getattr(inp, "weather_daily_series", {}) or {},
                "soil_context": getattr(inp, "soil_context", {}) or {},
                "crop_context": getattr(inp, "crop_context", {}) or {},
                "management_events": getattr(inp, "management_events", []) or [],
                "plot_timeseries": getattr(inp, "plot_timeseries", []) or [],
                "phenology_envelopes": getattr(inp, "phenology_envelopes", {}) or {},
                "phenology_posterior": getattr(inp, "phenology_posterior", {}) or {},
                "coarse_layer_outputs": getattr(inp, "coarse_layer_outputs", {}) or {},
                "spatial_prior_by_microzone": (
                    getattr(inp, "coarse_layer_outputs", {}) or {}
                ).get("spatial_prior_by_microzone", {}),
            },
        )

    def _export_weak_labels(
        self, state_result, retro_result, bma_result,
        consistency_result, scene_stack_status, inp: ASMAEInput,
        production_usable: bool,
    ) -> list:
        """V79 + V79A: 10-gate weak-label export."""
        from .training.exporter import export_weak_labels

        rd = getattr(self, '_resolution_decision', None)
        resolution_m = rd.selected_effective_resolution_m if rd else 10

        return export_weak_labels(
            state_result=state_result,
            retro_result=retro_result,
            bma_result=bma_result,
            consistency_result=consistency_result,
            scene_stack_mode=scene_stack_status.mode,
            resolution_m=resolution_m,
            plot_id=inp.plot_id,
            run_id=inp.run_id,
            production_usable=production_usable,
            n_scenes_processed=state_result.get("n_scenes_processed", 0),
            mode=inp.mode,
        )

    # ════════════════════════════════════════════════════════════════
    # V79A Phase 11: Rich diagnostics
    # ════════════════════════════════════════════════════════════════

    def _build_diagnostics(
        self, scene_stack_status, operators, resolution_decision,
        state_result, consistency_result, retro_result,
        causal_result, bma_result, weak_labels,
        production_usable, production_reason, mode: str = "shadow",
        bundle: Optional[SelectedOperatorBundle] = None,
        is_test_override: bool = False,
    ) -> dict:
        """Build comprehensive diagnostics dict for V80+ consumption."""
        if is_test_override:
            production_usable = False
            production_reason = "test_override_active_blocks_certification"
        scientific_pass = production_usable
        layer1_export_allowed = scientific_pass and mode != "shadow" and not is_test_override
        state_update_allowed = scientific_pass and mode != "shadow" and not is_test_override
        weak_label_export_allowed = (
            scientific_pass
            and mode in ("training_export", "certification")
            and not is_test_override
        )
        prescription_driver_allowed = bool(
            scientific_pass and mode not in ("shadow", "quick_visual") and not is_test_override
        )

        # A spatial diagnostic raster precedes radiometric, retrovalidation and
        # BMA production gates. Those stages control authority, not whether a
        # clearly labelled Ht/EnKF posterior may be visualized.
        visual_allowed = bool(
            scene_stack_status.n_real_raster > 0
            and state_result.get("raster_maps")
            and state_result.get("enkf_mode") == "ht_per_pixel"
            and bundle is not None
            and bundle.operators
        )
        diagnostic_only = (not production_usable) or bool(is_test_override)

        reason = production_reason
        if mode == "shadow" and scientific_pass:
            reason = "shadow_mode_no_output_use"

        # Learning Memory Diagnostics
        lm_used = False
        lm_status = "none"
        lm_variables = []
        lm_blend_weight = 0.0
        lm_content_hash = ""
        lm_limitations = []

        lm_prior = getattr(self, "_priors", {}).get("learning_memory", {})
        if lm_prior.get("usable_as_prior") and lm_prior.get("status") == "available":
            mdata = lm_prior.get("memory_data", {})
            if mdata:
                lm_used = True
                lm_status = mdata.get("memory_status", "none")
                lm_variables = list(mdata.get("variables", {}).keys())
                lm_content_hash = mdata.get("memory_content_hash", "")
                lm_blend_weight = state_result.get("memory_blend_weight", 0.0)
                lm_limitations = mdata.get("limitations") or []

        # V88: Shadow ML diagnostics namespacing
        from .config import ASMAE_ML_EXPERTS_ENABLED, ASMAE_ML_EXPERTS_SHADOW_ONLY
        shadow_ml_diag = {
            "enabled": ASMAE_ML_EXPERTS_ENABLED,
            "shadow_only": ASMAE_ML_EXPERTS_SHADOW_ONLY,
            "models": bma_result.get("active_ml_experts", []) if isinstance(bma_result, dict) else [],
            "bma_weights_shadow_raw": bma_result.get("bma_weights_shadow_raw", {}) if isinstance(bma_result, dict) else {},
            "production_weight_override": "zeroed_by_v88_policy"
        }

        # V922: Chain integrity diagnostics
        chain_diag = {}
        if bundle is not None:
            chain_diag = {
                "selected_operator_bundle_hash": bundle.content_hash,
                "selected_operators_rebuilt": bundle.was_rebuilt,
                "selected_operators_demoted": bundle.was_demoted,
                "original_selected_resolution_m": bundle.original_selected_resolution_m,
                "selected_operator_count": bundle.operator_count,
                "operators_match_resolution": all(
                    getattr(op, "target_resolution_m", None) == bundle.selected_resolution_m
                    for op in bundle.operators
                ),
                "graph_node_count": bundle.graph_node_count,
                "graph_hash": bundle.graph_hash,
                "coreg_hash": bundle.coreg_hash,
            }

        result = {
            "scene_stack_mode": scene_stack_status.mode,
            "state_availability": (
                "HYBRID_ADVISORY" if getattr(self, "is_pseudo", False)
                else "CURRENT_SPATIAL_ASSIMILATED"
            ),
            "authority_level": (
                "PRODUCTION_ASSIMILATED" if production_usable
                else "SCOUTING_ADVISORY"
            ),
            "posterior_available": bool(state_result.get("raster_maps")),
            "stage_status": {
                "state_estimation": "success" if state_result.get("raster_maps") else "unavailable",
                "radiometric_consistency": "success" if consistency_result.get("overall_pass") else "degraded",
                "retrovalidation": "success" if retro_result.get("status") == "success_with_holdouts" else "unavailable",
                "bma": "success" if isinstance(bma_result, dict) and bma_result.get("status") == "success" else "unavailable",
                "ml": "degraded" if ASMAE_ML_EXPERTS_ENABLED else "unavailable",
                "certification": "success" if production_usable else "unavailable",
            },
            "scene_count": scene_stack_status.n_total,
            "n_real_raster": scene_stack_status.n_real_raster,
            "n_mean_only": scene_stack_status.n_mean_only,
            "operator_count": len(operators) if operators else 0,
            "operator_degraded": getattr(self, '_operator_degraded', False),
            "resolution_selected_m": resolution_decision.selected_effective_resolution_m,
            "enkf_mode": state_result.get("enkf_mode", "unknown"),
            "enkf_scenes_processed": state_result.get("n_scenes_processed", 0),
            "radiometric_overall_pass": consistency_result.get("overall_pass"),
            "radiometric_mode": consistency_result.get("radiometric_mode", "unknown"),
            "retro_status": retro_result.get("status"),
            "retro_mean_score": retro_result.get("mean_retro_score"),
            "bma_status": bma_result.get("status") if isinstance(bma_result, dict) else None,
            "bma_mean_disagreement": bma_result.get("mean_disagreement") if isinstance(bma_result, dict) else 0.0,
            "weak_label_count": len(weak_labels),
            "weak_label_positive_weight": sum(
                1 for l in weak_labels if l.get("training_weight", 0) > 0
            ),
            "production_usable": production_usable,
            "production_usable_reason": production_reason,
            "production_block_reasons": list(
                getattr(self, "_production_block_reasons", []) or []
            ),
            "scientific_pass": scientific_pass,
            "layer1_export_allowed": layer1_export_allowed,
            "state_update_allowed": state_update_allowed,
            "weak_label_export_allowed": weak_label_export_allowed,
            "prescription_driver_allowed": prescription_driver_allowed,
            "visual_allowed": visual_allowed,
            "diagnostic_only": diagnostic_only,
            "test_override_active": bool(is_test_override),
            "reason": reason,
            "learning_memory_used": lm_used,
            "memory_status": lm_status,
            "memory_variables": lm_variables,
            "memory_blend_weight": lm_blend_weight,
            "memory_content_hash": lm_content_hash,
            "memory_limitations": lm_limitations,
            "shadow_ml": shadow_ml_diag,
            "is_pseudo": getattr(self, "is_pseudo", False),
        }
        result.update(chain_diag)
        return result

    # ════════════════════════════════════════════════════════════════
    # Output assembly
    # ════════════════════════════════════════════════════════════════

    def _extract_bounds_from_geojson(self, geojson: dict) -> Tuple[float, float, float, float]:
        geom = geojson.get("geometry", geojson) if isinstance(geojson, dict) else {}
        coords = geom.get("coordinates") if isinstance(geom, dict) else None
        if not coords:
            return (0.0, 0.0, 0.0, 0.0)
        
        flat = []
        def _flatten(lst):
            if isinstance(lst, list):
                if len(lst) == 2 and isinstance(lst[0], (int, float)):
                    flat.append(lst)
                else:
                    for item in lst:
                        _flatten(item)
        _flatten(coords)
        if not flat:
            return (0.0, 0.0, 0.0, 0.0)
        lngs = [c[0] for c in flat]
        lats = [c[1] for c in flat]
        return (min(lngs), min(lats), max(lngs), max(lats))

    def _bilinear_resample(self, grid_list: List[List[float]], target_h: int, target_w: int) -> List[List[float]]:
        h = len(grid_list)
        w = len(grid_list[0]) if h > 0 else 0
        if h == target_h and w == target_w:
            return grid_list
        if h == 0 or w == 0 or target_h <= 0 or target_w <= 0:
            return []

        # Normalized weighted sum over valid finite corners to prevent NaN*0 from erasing supported endpoints
        y_coords = [0.0] if target_h == 1 else [i * (h - 1) / (target_h - 1) for i in range(target_h)]
        x_coords = [0.0] if target_w == 1 else [j * (w - 1) / (target_w - 1) for j in range(target_w)]

        out_grid: List[List[Optional[float]]] = []
        for y in y_coords:
            row: List[Optional[float]] = []
            y0 = int(math.floor(y))
            y1 = min(y0 + 1, h - 1)
            dy = y - y0
            for x in x_coords:
                x0 = int(math.floor(x))
                x1 = min(x0 + 1, w - 1)
                dx = x - x0

                corners = (
                    (y0, x0, (1.0 - dy) * (1.0 - dx)),
                    (y1, x0, dy * (1.0 - dx)),
                    (y0, x1, (1.0 - dy) * dx),
                    (y1, x1, dy * dx),
                )
                valid_val_weight_sum = 0.0
                valid_weight_total = 0.0
                for r, c, weight in corners:
                    val = grid_list[r][c]
                    if val is not None:
                        try:
                            fval = float(val)
                            if math.isfinite(fval):
                                valid_val_weight_sum += fval * weight
                                valid_weight_total += weight
                        except (ValueError, TypeError):
                            pass

                if valid_weight_total > 1e-9:
                    row.append(float(valid_val_weight_sum / valid_weight_total))
                else:
                    row.append(None)
            out_grid.append(row)

        return out_grid

    def _microzone_scalar_to_grid(
        self,
        mz_data: dict,
        target_rows: Optional[int] = None,
        target_cols: Optional[int] = None,
    ) -> List[List[Optional[float]]]:
        """Convert {mz_id: scalar} → [[2D grid]] preserving None for missing/unsupported cells."""
        if not mz_data:
            return []

        max_r = 0
        max_c = 0
        parsed_rows: List[int] = []
        parsed_cols: List[int] = []
        parsed_vals: List[Any] = []
        all_finite_float = True
        for mz_id, val in mz_data.items():
            parts = str(mz_id).split("_")
            if len(parts) >= 3:
                try:
                    r = int(parts[1])
                    c = int(parts[2])
                    if r >= 0 and c >= 0:
                        if r > max_r:
                            max_r = r
                        if c > max_c:
                            max_c = c
                        parsed_rows.append(r)
                        parsed_cols.append(c)
                        parsed_vals.append(val)
                        if val is None:
                            all_finite_float = False
                except ValueError:
                    pass

        n_rows = (
            max(max_r + 1, int(target_rows))
            if target_rows is not None and int(target_rows) > 0
            else (max_r + 1)
        )
        n_cols = (
            max(max_c + 1, int(target_cols))
            if target_cols is not None and int(target_cols) > 0
            else (max_c + 1)
        )

        if (
            np is not None
            and parsed_vals
            and all_finite_float
            and len(parsed_vals) == n_rows * n_cols
        ):
            try:
                val_arr = np.asarray(parsed_vals, dtype=float)
                if np.all(np.isfinite(val_arr)):
                    grid_arr = np.empty((n_rows, n_cols), dtype=float)
                    grid_arr[
                        np.asarray(parsed_rows, dtype=np.intp),
                        np.asarray(parsed_cols, dtype=np.intp),
                    ] = val_arr
                    return grid_arr.tolist()
            except (TypeError, ValueError):
                pass

        grid: List[List[Optional[float]]] = [[None] * n_cols for _ in range(n_rows)]
        for r, c, val in zip(parsed_rows, parsed_cols, parsed_vals):
            if val is None:
                grid[r][c] = None
            else:
                try:
                    fval = float(val)
                    grid[r][c] = fval if math.isfinite(fval) else None
                except (ValueError, TypeError):
                    pass
        return grid

    def _assemble_output(
        self,
        inp: ASMAEInput,
        resolution_decision: ResolutionDecision,
        state_result: dict,
        retro_result: dict,
        bma_result: dict,
        weak_labels: list,
        provenance: ASMAEProvenance,
        diagnostics: dict,
        scene_stack_status=None,
        bundle: Optional[SelectedOperatorBundle] = None,
        consistency_result: dict = None,
        retro_scores: Optional[Dict[int, float]] = None,
        is_test_override: Optional[bool] = None,
    ) -> ASMAEOutput:
        """Assemble the final ASMAEOutput.

        V79A: If degraded_mean_only, rasters go under debug_surfaces
        inside diagnostics, NOT in raster_maps.
        V922: observation_operator_refs come from the bundle.
        """
        is_test_override = (
            _is_test_override_active(inp)
            if is_test_override is None
            else bool(is_test_override)
        )
        resolved_retro_scores = (
            dict(retro_scores)
            if retro_scores is not None
            else self._resolve_retro_scores(inp)
        )
        diagnostics["test_override_active"] = bool(is_test_override)
        if is_test_override:
            diagnostics["diagnostic_only"] = True
            diagnostics["production_usable"] = False
            diagnostics["scientific_pass"] = False
            diagnostics["layer1_export_allowed"] = False
            diagnostics["state_update_allowed"] = False
            diagnostics["weak_label_export_allowed"] = False
            diagnostics["prescription_driver_allowed"] = False

        graph_obj = getattr(self, "_graph", None)
        graph_grid_spec = getattr(graph_obj, "grid_spec", None) if graph_obj is not None else None
        target_grid_rows = (
            int(graph_grid_spec.get("height", 0) or 0)
            if isinstance(graph_grid_spec, dict)
            else 0
        )
        target_grid_cols = (
            int(graph_grid_spec.get("width", 0) or 0)
            if isinstance(graph_grid_spec, dict)
            else 0
        )
        target_rows_arg = target_grid_rows if target_grid_rows > 0 else None
        target_cols_arg = target_grid_cols if target_grid_cols > 0 else None
        production_scenes = list(getattr(self, "_production_scenes", []) or [])
        production_scene_records = list(
            getattr(self, "_production_scene_records", []) or []
        )
        from types import SimpleNamespace
        production_stack_view = SimpleNamespace(
            runtimes=production_scenes,
            scenes=production_scene_records,
            mode=getattr(getattr(self, "_scene_stack_status", None), "mode", "unavailable"),
        )
        s2_c = 0
        s1_c = 0
        if production_scenes:
            for s in production_scenes:
                sensor_val = getattr(s, "sensor", "")
                if sensor_val == "S2": s2_c += 1
                elif sensor_val == "S1": s1_c += 1

        # Compile feature formula versions from scenes (BC.10.17 P1.1)
        feature_formula_versions = {}
        if production_scene_records:
            for s in production_scene_records:
                if isinstance(s, dict) and "feature_formula_versions" in s:
                    feature_formula_versions.update(s["feature_formula_versions"])
        diagnostics["feature_formula_versions"] = feature_formula_versions

        is_degraded = (
            scene_stack_status is not None
            and scene_stack_status.mode == "degraded_mean_only"
        )
        is_quick_visual = (inp.mode == "quick_visual")

        if is_degraded:
            # V79A: Mean-only → NO scientific rasters
            raster_maps = {}
            uncertainty_maps = {}
            # Store debug surfaces in diagnostics
            debug_rasters = self._microzone_to_grid(
                state_result.get("raster_maps", {}),
                resolution_decision,
                target_rows=target_rows_arg,
                target_cols=target_cols_arg,
            )
            diagnostics["debug_surfaces"] = debug_rasters
            diagnostics["debug_surfaces_note"] = "diagnostic_only, scientific_valid=false"
            confidence_maps = {}
            retrovalidation_maps = {}
            bma_maps = {}
        else:
            raster_maps = self._microzone_to_grid(
                state_result.get("raster_maps", {}),
                resolution_decision,
                target_rows=target_rows_arg,
                target_cols=target_cols_arg,
            )
            uncertainty_maps = self._microzone_to_grid(
                state_result.get("uncertainty_maps", {}),
                resolution_decision,
                target_rows=target_rows_arg,
                target_cols=target_cols_arg,
            )
            H_grid = target_grid_rows if target_grid_rows > 0 else 0
            W_grid = target_grid_cols if target_grid_cols > 0 else 0
            if H_grid <= 0 or W_grid <= 0:
                for candidate_grid in list(uncertainty_maps.values()) + list(raster_maps.values()):
                    if (
                        isinstance(candidate_grid, list) and candidate_grid
                        and isinstance(candidate_grid[0], list) and candidate_grid[0]
                    ):
                        H_grid = len(candidate_grid)
                        W_grid = len(candidate_grid[0])
                        break

            def grid_matches(value):
                return bool(
                    isinstance(value, list)
                    and len(value) == H_grid
                    and all(isinstance(row, list) and len(row) == W_grid for row in value)
                )

            def grid_cell(mapping, key, row, col, default=None):
                value = mapping.get(key) if isinstance(mapping, dict) else None
                return value[row][col] if grid_matches(value) else default
            
            # Compute and append overall_unc safely
            if uncertainty_maps:
                STATE_SIGMA_SCALE = {
                    # Canonical 13 STATE_NAMES (config.py)
                    "vigor": 0.5,
                    "lai": 3.0,
                    "chlorophyll": 40.0,
                    "canopy_water": 1.0,
                    "root_zone_water": 0.65,
                    "surface_wetness_event": 1.0,
                    "structure": 1.0,
                    "bare_soil_fraction": 1.0,
                    "salinity_stress": 1.0,
                    "thermal_stress": 1.0,
                    "biotic_confounder_risk": 1.0,
                    "phenology_progress": 1.0,
                    "stress_memory": 1.0,
                    # Legacy / diagnostic compatibility aliases
                    "LAI": 3.0,
                    "fapar": 1.0,
                    "fAPAR": 1.0,
                    "fcover": 1.0,
                    "fCover": 1.0,
                    "root_zone_moisture": 0.65,
                    "stem_density": 50.0,
                    "yield_potential": 1.0,
                }
                state_names_lower = {s.lower() for s in STATE_NAMES}
                valid_keys = [
                    k for k in uncertainty_maps.keys()
                    if (k in STATE_NAMES or k.lower() in state_names_lower)
                    and grid_matches(uncertainty_maps.get(k))
                ]
                if valid_keys:
                    sample_grid = uncertainty_maps[valid_keys[0]]
                    H_grid = len(sample_grid)
                    W_grid = len(sample_grid[0]) if H_grid > 0 else 0
                    vectorized_unc_done = False
                    if np is not None and H_grid > 0 and W_grid > 0:
                        try:
                            scales = np.asarray(
                                [STATE_SIGMA_SCALE.get(k, STATE_SIGMA_SCALE.get(k.lower(), 1.0)) for k in valid_keys],
                                dtype=float,
                            )
                            unc_stack = np.stack(
                                [np.asarray(uncertainty_maps[k], dtype=float) for k in valid_keys],
                                axis=0,
                            )
                            finite_mask = np.isfinite(unc_stack)
                            norm_stack = np.where(
                                finite_mask,
                                np.clip(unc_stack / scales[:, None, None], 0.0, 1.0),
                                0.0,
                            )
                            valid_counts = np.sum(finite_mask, axis=0)
                            has_valid = valid_counts > 0
                            safe_counts = np.where(has_valid, valid_counts, 1)
                            overall_unc_arr = np.where(
                                has_valid,
                                np.sum(norm_stack, axis=0) / safe_counts,
                                np.nan,
                            )
                            if np.all(has_valid):
                                uncertainty_maps["ASMAE_UNCERTAINTY"] = overall_unc_arr.tolist()
                            else:
                                unc_obj = overall_unc_arr.astype(object)
                                unc_obj[~has_valid] = None
                                uncertainty_maps["ASMAE_UNCERTAINTY"] = unc_obj.tolist()
                            vectorized_unc_done = True
                        except (TypeError, ValueError):
                            vectorized_unc_done = False

                    if not vectorized_unc_done:
                        overall_unc = [[None for _ in range(W_grid)] for _ in range(H_grid)]
                        for r in range(H_grid):
                            for c in range(W_grid):
                                valid_norm_uncs = []
                                for k in valid_keys:
                                    val = uncertainty_maps[k][r][c]
                                    if val is not None:
                                        try:
                                            fval = float(val)
                                            if math.isfinite(fval):
                                                scale = STATE_SIGMA_SCALE.get(k, STATE_SIGMA_SCALE.get(k.lower(), 1.0))
                                                valid_norm_uncs.append(min(1.0, max(0.0, fval / scale)))
                                        except (ValueError, TypeError):
                                            pass
                                if valid_norm_uncs:
                                    overall_unc[r][c] = float(sum(valid_norm_uncs) / len(valid_norm_uncs))
                                else:
                                    overall_unc[r][c] = None
                        uncertainty_maps["ASMAE_UNCERTAINTY"] = overall_unc

            confidence_maps = dict(state_result.get("confidence_maps", {}))
            # Compute and append overall_conf preserving missingness
            if "ASMAE_UNCERTAINTY" in uncertainty_maps:
                if np is not None:
                    try:
                        unc_arr = np.asarray(uncertainty_maps["ASMAE_UNCERTAINTY"], dtype=float)
                        finite_u = np.isfinite(unc_arr)
                        conf_arr = np.where(finite_u, np.clip(1.0 - unc_arr, 0.0, 1.0), np.nan)
                        if np.all(finite_u):
                            confidence_maps["ASMAE_POSTERIOR_CONCENTRATION"] = conf_arr.tolist()
                        else:
                            conf_obj = conf_arr.astype(object)
                            conf_obj[~finite_u] = None
                            confidence_maps["ASMAE_POSTERIOR_CONCENTRATION"] = conf_obj.tolist()
                    except (TypeError, ValueError):
                        confidence_maps["ASMAE_POSTERIOR_CONCENTRATION"] = [
                            [
                                max(0.0, min(1.0, 1.0 - float(val))) if (val is not None and math.isfinite(float(val))) else None
                                for val in row
                            ]
                            for row in uncertainty_maps["ASMAE_UNCERTAINTY"]
                        ]
                else:
                    confidence_maps["ASMAE_POSTERIOR_CONCENTRATION"] = [
                        [
                            max(0.0, min(1.0, 1.0 - float(val))) if (val is not None and math.isfinite(float(val))) else None
                            for val in row
                        ]
                        for row in uncertainty_maps["ASMAE_UNCERTAINTY"]
                    ]

            # Compile retrovalidation score map (fail closed: never broadcast plot-wide R² into per-microzone cells)
            retro_pm = retro_result.get("per_microzone", {}) if isinstance(retro_result, dict) else {}
            per_microzone_retro_scores = {}
            for nid, details in retro_pm.items():
                if isinstance(details, dict):
                    val = details.get("retro_score")
                else:
                    val = details
                if val is not None and not isinstance(val, bool):
                    try:
                        fval = float(val)
                        if math.isfinite(fval):
                            per_microzone_retro_scores[nid] = fval
                    except (ValueError, TypeError):
                        pass

            microzone_retro_calibrated = bool(
                per_microzone_retro_scores
                and isinstance(retro_result, dict)
                and retro_result.get("status") == "success_with_holdouts"
            )
            diagnostics["microzone_retrovalidation_calibrated"] = microzone_retro_calibrated
            diagnostics["microzone_retrovalidation_support_status"] = (
                "calibrated" if microzone_retro_calibrated else "missing_or_uncalibrated"
            )

            retrovalidation_maps = dict(retro_result.get("maps", {}) or {}) if isinstance(retro_result, dict) else {}
            retro_score_grid = (
                self._microzone_scalar_to_grid(
                    per_microzone_retro_scores,
                    target_rows=target_rows_arg,
                    target_cols=target_cols_arg,
                )
                if per_microzone_retro_scores
                else []
            )
            if microzone_retro_calibrated and grid_matches(retro_score_grid):
                retrovalidation_maps["ASMAE_RETROVALIDATION_SCORE"] = retro_score_grid
            else:
                retrovalidation_maps.pop("ASMAE_RETROVALIDATION_SCORE", None)

            # Compile BMA disagreement map (fail closed: never paint 0.0 when BMA did not run or failed calibration)
            bma_status_val = bma_result.get("status") if isinstance(bma_result, dict) else None
            bma_calibrated = bool(bma_result.get("calibrated_from_holdouts", False)) if isinstance(bma_result, dict) else False
            bma_valid = (bma_status_val == "success" and bma_calibrated)
            diagnostics["bma_calibrated_from_holdouts"] = bma_calibrated

            bma_maps = dict((bma_result.get("maps") or {}) if isinstance(bma_result, dict) else {})
            bma_pm = bma_result.get("per_microzone_disagreement", {}) if isinstance(bma_result, dict) else {}
            if bma_valid and bma_pm:
                bma_disagreement_grid = self._microzone_scalar_to_grid(
                    bma_pm,
                    target_rows=target_rows_arg,
                    target_cols=target_cols_arg,
                )
                if grid_matches(bma_disagreement_grid):
                    bma_maps["ASMAE_BMA_DISAGREEMENT"] = bma_disagreement_grid
                else:
                    bma_maps.pop("ASMAE_BMA_DISAGREEMENT", None)
            else:
                bma_maps.pop("ASMAE_BMA_DISAGREEMENT", None)

            # ── V92.4-BC.9: Construct support surfaces at microzone grid level ──
            if H_grid > 0 and W_grid > 0:
                # Extract archive metrics
                archive_metrics = getattr(inp, "archive_metrics", None) or {}
                has_s1 = any(
                    getattr(scene, "sensor", "") == "S1"
                    for scene in production_scenes
                )

                if is_test_override:
                    req_scene_count = 3
                    req_optical = 0
                    req_span = 0
                    req_sar = 0
                else:
                    req_scene_count = MIN_S2_SCENES_OPTICAL_MODE + (MIN_S1_SCENES_SAR_ASSISTED if has_s1 else 0)
                    req_optical = MIN_S2_SCENES_OPTICAL_MODE
                    req_span = 0
                    req_sar = MIN_S1_SCENES_SAR_ASSISTED if has_s1 else 0

                historical_refs = getattr(inp, "historical_scene_refs", []) or []
                scene_count_val = archive_metrics.get("scene_count", len(historical_refs))
                if scene_count_val is None:
                    scene_count_val = len(historical_refs)
                optical_val = archive_metrics.get("optical_good_scene_count", archive_metrics.get("optical", 0))
                if optical_val is None:
                    optical_val = 0
                span_val = archive_metrics.get("archive_date_span_days", archive_metrics.get("span", 0))
                if span_val is None:
                    span_val = 0
                sar_val = archive_metrics.get("sar_good_scene_count", archive_metrics.get("sar", 0))
                if sar_val is None:
                    sar_val = 0

                # 1. ASMAE_ARCHIVE_SUPPORT
                # BC.10.13 P0c: absent retrovalidation/uncertainty → weight-zero (0.0), not optimistic constant.
                retro_grid = retrovalidation_maps.get("ASMAE_RETROVALIDATION_SCORE")
                bma_grid = bma_maps.get("ASMAE_BMA_DISAGREEMENT")
                unc_grid = uncertainty_maps.get("ASMAE_UNCERTAINTY")
                _has_retro = grid_matches(retro_grid)
                _has_bma = grid_matches(bma_grid)
                _has_unc = grid_matches(unc_grid)

                optical_factor = min(1.0, optical_val / max(req_optical, 1))
                sar_factor = min(1.0, sar_val / max(req_sar, 1)) if (has_s1 and req_sar > 0) else 1.0
                span_factor = min(1.0, span_val / max(req_span, 1))
                scene_factor = min(1.0, scene_count_val / max(req_scene_count, 1))
                base_support = (scene_factor * 0.4 + optical_factor * 0.3 + span_factor * 0.3) * sar_factor

                if not (_has_retro and _has_bma and _has_unc):
                    archive_support_grid = [[0.0] * W_grid for _ in range(H_grid)]
                elif np is not None:
                    r_arr = np.asarray(retro_grid, dtype=float)
                    b_arr = np.asarray(bma_grid, dtype=float)
                    u_arr = np.asarray(unc_grid, dtype=float)
                    valid_a = np.isfinite(r_arr) & np.isfinite(b_arr) & np.isfinite(u_arr)
                    cell_var = base_support * r_arr * (1.0 - u_arr) * (1.0 - b_arr)
                    archive_support_grid = np.where(valid_a, np.clip(cell_var, 0.0, 1.0), 0.0).tolist()
                else:
                    archive_support_grid = [[0.0] * W_grid for _ in range(H_grid)]
                    for r in range(H_grid):
                        for c in range(W_grid):
                            retro_val = retro_grid[r][c]
                            bma_dis = bma_grid[r][c]
                            unc = unc_grid[r][c]
                            if retro_val is None or bma_dis is None or unc is None:
                                continue
                            cell_variation = retro_val * (1.0 - unc) * (1.0 - bma_dis)
                            archive_support_grid[r][c] = float(max(0.0, min(1.0, base_support * cell_variation)))
                confidence_maps["ASMAE_ARCHIVE_SUPPORT"] = archive_support_grid

                # 2. ASMAE_ML_AGREEMENT
                # BC.10.13 P0c: absent ML agreement → 0.0, not the optimistic constant 0.82.
                ml_agreement = bma_result.get("ml_agreement") or bma_result.get("shadow_ml_agreement")
                ml_agr_val = float(ml_agreement) if ml_agreement is not None else 0.0
                bma_maps["ASMAE_ML_AGREEMENT"] = [[ml_agr_val] * W_grid for _ in range(H_grid)]

                # 3. ASMAE_ENKF_SUPPORT
                # BC.10.13 P0c: absent confidence → 0.0 weight, not 0.85. Absent uncertainty → neutral 0.0.
                enkf_mode_val = state_result.get("enkf_mode")
                enkf_active = (enkf_mode_val == "ht_per_pixel")
                conf_grid = confidence_maps.get("ASMAE_POSTERIOR_CONCENTRATION")
                _has_conf = conf_grid is not None
                _has_unc2 = unc_grid is not None
                base_enkf = 0.95 if enkf_active else 0.50
                if not _has_conf:
                    enkf_support_grid = [[0.0] * W_grid for _ in range(H_grid)]
                elif np is not None:
                    c_arr = np.asarray(conf_grid, dtype=float)
                    if _has_unc2:
                        u_arr2 = np.asarray(unc_grid, dtype=float)
                        u_eff = np.where(np.isfinite(u_arr2), u_arr2, 0.0)
                    else:
                        u_eff = 0.0
                    enkf_support_grid = np.where(
                        np.isfinite(c_arr),
                        np.clip(base_enkf * c_arr * (1.0 - u_eff), 0.0, 1.0),
                        0.0,
                    ).tolist()
                else:
                    enkf_support_grid = [[0.0] * W_grid for _ in range(H_grid)]
                    for r in range(H_grid):
                        for c in range(W_grid):
                            conf = conf_grid[r][c]
                            if conf is None:
                                continue
                            unc = (unc_grid[r][c] if _has_unc2 else None)
                            unc = unc if unc is not None else 0.0
                            enkf_support_grid[r][c] = float(max(0.0, min(1.0, base_enkf * conf * (1.0 - unc))))
                retrovalidation_maps["ASMAE_ENKF_SUPPORT"] = enkf_support_grid

                # 4. ASMAE_RADIOMETRIC_SUPPORT
                # BC.10.13 P0c: absent/uncalibrated microzone retrovalidation → 0.0 weight.
                rad_mode_val = diagnostics.get("radiometric_mode")
                rad_active = (rad_mode_val == "ht_per_pixel")
                base_rad = 0.92 if rad_active else 0.40
                if not (_has_retro and microzone_retro_calibrated):
                    rad_support_grid = [[0.0] * W_grid for _ in range(H_grid)]
                elif np is not None:
                    r_arr2 = np.asarray(retro_grid, dtype=float)
                    if _has_unc:
                        u_arr3 = np.asarray(unc_grid, dtype=float)
                        u_eff3 = np.where(np.isfinite(u_arr3), u_arr3, 0.0)
                    else:
                        u_eff3 = 0.0
                    rad_support_grid = np.where(
                        np.isfinite(r_arr2),
                        np.clip(base_rad * r_arr2 * (1.0 - u_eff3), 0.0, 1.0),
                        0.0,
                    ).tolist()
                else:
                    rad_support_grid = [[0.0] * W_grid for _ in range(H_grid)]
                    for r in range(H_grid):
                        for c in range(W_grid):
                            retro_val = retro_grid[r][c]
                            if retro_val is None:
                                continue
                            unc = (unc_grid[r][c] if _has_unc else None)
                            unc = unc if unc is not None else 0.0
                            rad_support_grid[r][c] = float(max(0.0, min(1.0, base_rad * retro_val * (1.0 - unc))))
                retrovalidation_maps["ASMAE_RADIOMETRIC_SUPPORT"] = rad_support_grid

                # Build resolution evidence (BC.10.17 P2.1)
                from .history.resolution_evidence_builder import build_resolution_evidence

                local_retro_support = None
                if isinstance(retro_result, dict):
                    local_retro_support = {
                        1: retro_result.get("per_microzone", {})
                    }

                local_archive_map = None
                if "ASMAE_ARCHIVE_SUPPORT" in confidence_maps:
                    local_archive_map = np.array(confidence_maps["ASMAE_ARCHIVE_SUPPORT"])

                local_bma_map = None
                if grid_matches(bma_maps.get("ASMAE_BMA_DISAGREEMENT")):
                    local_bma_map = np.array(bma_maps["ASMAE_BMA_DISAGREEMENT"])

                # Plot-wide completeness is not local resolution evidence.
                # Keep it unavailable until a spatially resolved, independently
                # persisted weather-support product is supplied.
                local_weather_map = None

                local_uncertainty_map = None
                if grid_matches(uncertainty_maps.get("ASMAE_UNCERTAINTY")):
                    local_uncertainty_map = np.array(uncertainty_maps["ASMAE_UNCERTAINTY"])

                # Global scene counts and an all-zero placeholder previously
                # masqueraded as local depth/gap evidence.  Failing closed here
                # prevents those synthetic maps from contributing to fine-
                # resolution approval.
                local_scene_depth_map = None
                local_gap_risk_map = None

                evidence_res = build_resolution_evidence(
                    inp=inp,
                    scene_stack=production_stack_view,
                    retro_scores=resolved_retro_scores,
                    local_retro_support=local_retro_support,
                    local_archive_map=local_archive_map,
                    local_bma_map=local_bma_map,
                    local_weather_map=local_weather_map,
                    local_uncertainty_map=local_uncertainty_map,
                    local_scene_depth_map=local_scene_depth_map,
                    local_gap_risk_map=local_gap_risk_map,
                )
                self._resolution_evidence = evidence_res



        # IR-04: snapshot pure 13 canonical state grids before quick_visual resampling
        # or appending the 18 diagnostic/mask layers into raster_maps / uncertainty_maps.
        statewise_scientific_raster_maps = {
            k: v for k, v in raster_maps.items() if k in STATE_NAMES
        }
        statewise_scientific_uncertainty_maps = {
            k: v for k, v in uncertainty_maps.items() if k in STATE_NAMES
        }

        # P0-3: quick_visual bilinear grid resampling to match display-grid
        if is_quick_visual and not is_degraded and inp.source_policy != "hybrid":
            target_h, target_w = None, None
            if inp.raster_composites:
                for k in ["NDVI", "NDVI_CLEAN", "EVI", "SAVI"]:
                    if k in inp.raster_composites:
                        comp = inp.raster_composites[k]
                        if isinstance(comp, list) and len(comp) > 0 and isinstance(comp[0], list):
                            target_h = len(comp)
                            target_w = len(comp[0])
                            break
                        elif hasattr(comp, "shape") and len(comp.shape) >= 2:
                            target_h, target_w = comp.shape[0], comp.shape[1]
                            break
            
            if target_h is None or target_w is None:
                # No display-grid evidence: preserve the scientific microzone
                # grid.  Never invent a geographic shape for visual symmetry.
                first_grid = next(iter(raster_maps.values()), [])
                target_h = len(first_grid) if isinstance(first_grid, list) else 0
                target_w = (
                    len(first_grid[0])
                    if target_h and isinstance(first_grid[0], list) else 0
                )
                diagnostics["quick_visual_resampling"] = "scientific_grid_preserved"
                
            try:
                # Save original microzone state maps in diagnostics before resampling
                orig_maps = {}
                for name, grid in raster_maps.items():
                    orig_maps[name] = grid
                
                # Quick-visual interpolation is display-only. Do not replace
                # the canonical graph-grid rasters, uncertainty, confidence,
                # retrovalidation, or BMA maps with interpolated pixels: those
                # products are exported alongside the native graph grid_spec.
                display_only_rasters = {
                    name: self._bilinear_resample(grid, target_h, target_w)
                    for name, grid in raster_maps.items()
                }
                display_only_uncertainty = {
                    name: self._bilinear_resample(grid, target_h, target_w)
                    for name, grid in uncertainty_maps.items()
                }
                display_only_confidence = {
                    name: self._bilinear_resample(grid, target_h, target_w)
                    for name, grid in confidence_maps.items()
                }
                display_only_retro = {
                    name: self._bilinear_resample(grid, target_h, target_w)
                    for name, grid in retrovalidation_maps.items()
                }
                display_only_bma = {
                    name: self._bilinear_resample(grid, target_h, target_w)
                    for name, grid in bma_maps.items()
                }
                diagnostics["display_only_overlays"] = {
                    "role": "scouting_display_only_not_scientific_grid",
                    "resampled_from_microzone": True,
                    "raster_maps": display_only_rasters,
                    "uncertainty_maps": display_only_uncertainty,
                    "confidence_maps": display_only_confidence,
                    "retrovalidation_maps": display_only_retro,
                    "bma_maps": display_only_bma,
                }

                orig_h = len(next(iter(orig_maps.values()))) if orig_maps else 3
                orig_w = len(next(iter(orig_maps.values()))[0]) if orig_maps else 3
                
                diagnostics["microzone_state_grid"] = {
                    "height": orig_h,
                    "width": orig_w,
                    "role": "coarse_zone_diagnostic",
                    "maps": orig_maps
                }
                diagnostics["display_raster_maps"] = {
                    "height": target_h,
                    "width": target_w,
                    "role": "display_overlay",
                    "resampled_from_microzone": True,
                    "authority": "scouting_only"
                }
                diagnostics["display_overlay_available"] = True
            except Exception as e:
                logger.error("Bilinear resampling failed: %s", e)
                diagnostics["display_overlay_available"] = False
                diagnostics["reason"] = "asmae_output_coarse_microzone_only"

        if is_quick_visual and inp.source_policy == "hybrid":
            diagnostics["quick_visual_resampling"] = (
                "production_scientific_grid_preserved_proxy_display_grid_excluded"
            )

        # Compute ASMAEDetailApprovalMap cell-by-cell at display grid shape
        one_meter_advisory_coverage_pct = 0.0
        one_meter_certified_coverage_pct = 0.0
        model_assisted_2_5m_coverage_pct = 0.0
        generalized_5m_coverage_pct = 0.0

        one_meter_advisory_mask = None
        one_meter_certified_mask = None
        model_assisted_2_5m_mask = None
        generalized_5m_mask = None
        effective_resolution_map = None
        approval_reasons_by_cell = None

        if not is_degraded:
            target_h = target_grid_rows if target_grid_rows > 0 else H_grid
            target_w = target_grid_cols if target_grid_cols > 0 else W_grid
            if target_h <= 0 or target_w <= 0:
                for candidate_grid in raster_maps.values():
                    if (
                        isinstance(candidate_grid, list)
                        and candidate_grid
                        and isinstance(candidate_grid[0], list)
                        and candidate_grid[0]
                    ):
                        target_h = len(candidate_grid)
                        target_w = len(candidate_grid[0])
                        break
            
            if target_h > 0 and target_w > 0:
                one_meter_advisory_mask = [[False] * target_w for _ in range(target_h)]
                one_meter_certified_mask = [[False] * target_w for _ in range(target_h)]
                model_assisted_2_5m_mask = [[False] * target_w for _ in range(target_h)]
                generalized_5m_mask = [[False] * target_w for _ in range(target_h)]
                approval_reasons_by_cell = [[[] for _ in range(target_w)] for _ in range(target_h)]
                effective_resolution_map = [[10.0] * target_w for _ in range(target_h)]
                
                # Check ML shadow experts status/agreement
                ml_agreement = bma_result.get("ml_agreement") or bma_result.get("shadow_ml_agreement")
                ml_unavailable = (
                    bma_result.get("ml_status") == "unavailable" or 
                    bma_result.get("ml_expert_status") == "unavailable" or 
                    bma_result.get("ml_unavailable_reason") is not None or
                    bma_result.get("ml_expert_unavailable_reason") is not None
                )

                if ml_agreement is not None:
                    if ml_agreement >= 0.75:
                        ml_state = "shadow_agreed"
                    else:
                        ml_state = "shadow_disagreed"
                elif ml_unavailable:
                    ml_state = "unavailable"
                else:
                    ml_state = "unavailable_silent"

                # Check archive context
                is_pseudo = getattr(inp, "is_pseudo", False)

                archive_metrics = getattr(inp, "archive_metrics", None) or {}
                
                # Check Sentinel-1 available (sentinel1 package exists)
                has_s1 = any(
                    getattr(scene, "sensor", "") == "S1"
                    for scene in production_scenes
                )

                if is_test_override:
                    req_scene_count = 3
                    req_optical = 0
                    req_span = 0
                    req_sar = 0
                else:
                    req_scene_count = MIN_S2_SCENES_OPTICAL_MODE + (MIN_S1_SCENES_SAR_ASSISTED if has_s1 else 0)
                    req_optical = MIN_S2_SCENES_OPTICAL_MODE
                    req_span = 0
                    req_sar = MIN_S1_SCENES_SAR_ASSISTED if has_s1 else 0

                historical_refs = getattr(inp, "historical_scene_refs", []) or []
                scene_count_val = archive_metrics.get("scene_count", len(historical_refs))
                if scene_count_val is None:
                    scene_count_val = len(historical_refs)
                optical_val = archive_metrics.get("optical_good_scene_count", archive_metrics.get("optical", 0))
                if optical_val is None:
                    optical_val = 0
                span_val = archive_metrics.get("archive_date_span_days", archive_metrics.get("span", 0))
                if span_val is None:
                    span_val = 0
                sar_val = archive_metrics.get("sar_good_scene_count", archive_metrics.get("sar", 0))
                if sar_val is None:
                    sar_val = 0


                archive_ok = archive_status_ok(getattr(inp, "archive_metrics_status", None))
                real_evidence_passed = (s2_c + s1_c > 0)
                selected_res_m = getattr(resolution_decision, "selected_effective_resolution_m", DEFAULT_RESOLUTION_M) if resolution_decision else DEFAULT_RESOLUTION_M

                valid_cells = 0
                advisory_approved_cells = 0
                certified_approved_cells = 0
                model_assisted_2_5m_cells = 0
                generalized_5m_cells = 0
                approval_reason_summary = {}

                # Resolve resolution evidence details locally
                # Neither a plot-wide evidence status nor a scene-wide flag
                # proves *state-and-cell-specific* subpixel resolution. Until
                # the calibrated per-cell footprint adapter is admitted,
                # disable scientific fine-resolution certification.
                has_local_evidence = False

                def is_valid_float(v):
                    if v is None:
                        return False
                    try:
                        return not math.isnan(float(v))
                    except (ValueError, TypeError):
                        return False

                state_grids = [
                    raster_maps[s]
                    for s in STATE_NAMES
                    if isinstance(raster_maps.get(s), list) and grid_matches(raster_maps[s])
                ]
                retro_score_grid = retrovalidation_maps.get("ASMAE_RETROVALIDATION_SCORE")
                if not grid_matches(retro_score_grid):
                    retro_score_grid = None
                bma_dis_grid = bma_maps.get("ASMAE_BMA_DISAGREEMENT")
                if not grid_matches(bma_dis_grid):
                    bma_dis_grid = None
                unc_score_grid = uncertainty_maps.get("ASMAE_UNCERTAINTY")
                if not grid_matches(unc_score_grid):
                    unc_score_grid = None

                for r in range(target_h):
                    for c in range(target_w):
                        # 1. Inside valid plot geometry (any canonical state finite)
                        has_valid_state_cell = any(
                            is_valid_float(g[r][c]) for g in state_grids
                        )

                        if not has_valid_state_cell:
                            approval_reasons_by_cell[r][c].append("outside_plot_geometry")
                            effective_resolution_map[r][c] = None
                            continue
                        
                        valid_cells += 1
                        
                        # Check physics/geometry
                        physics_rejections = []
                        if is_test_override:
                            physics_rejections.append("test_override_active_blocks_approval")
                        if state_result.get("enkf_mode") != "ht_per_pixel":
                            physics_rejections.append("enkf_mode_not_ht_per_pixel")
                        if diagnostics.get("radiometric_mode") != "ht_per_pixel":
                            physics_rejections.append("radiometric_mode_not_ht_per_pixel")

                        retro_score_cell = (
                            retro_score_grid[r][c]
                            if (retro_score_grid is not None and microzone_retro_calibrated)
                            else 0.0
                        )
                        physics_rejections_1m = []
                        if not microzone_retro_calibrated or retro_score_grid is None:
                            physics_rejections.append("microzone_retrovalidation_missing")
                        elif not is_valid_float(retro_score_cell) or retro_score_cell < 0.50:
                            physics_rejections.append(f"retro_score_low:{retro_score_cell}")
                        elif retro_score_cell < RETRO_SCORE_1M_ADVISORY:
                            physics_rejections_1m.append(f"retro_score_sub_1m:{retro_score_cell}")

                        # Fail closed on missing/uncalibrated BMA disagreement
                        bma_dis_cell = (
                            bma_dis_grid[r][c]
                            if (bma_dis_grid is not None and bma_valid)
                            else 1.0
                        )
                        if not is_valid_float(bma_dis_cell) or bma_dis_cell > 0.20:
                            physics_rejections.append(f"bma_disagreement_high:{bma_dis_cell}")

                        unc_cell = unc_score_grid[r][c] if unc_score_grid is not None else 1.0
                        if not is_valid_float(unc_cell) or unc_cell > 0.25:
                            physics_rejections.append(f"uncertainty_high:{unc_cell}")

                        if is_pseudo:
                            physics_rejections.append("pseudo_scene_run")

                        physics_geometry_passed_1m = (len(physics_rejections) == 0 and len(physics_rejections_1m) == 0)
                        physics_geometry_passed_sub5m = (len(physics_rejections) == 0)

                        # Check archive
                        archive_rejections = []
                        if scene_count_val < req_scene_count:
                            archive_rejections.append(f"insufficient_archive_scenes:{scene_count_val}")
                        if optical_val < req_optical:
                            archive_rejections.append(f"insufficient_optical_scenes:{optical_val}")
                        if span_val < req_span:
                            archive_rejections.append(f"insufficient_archive_span:{span_val}")
                        if has_s1 and sar_val < req_sar:
                            archive_rejections.append(f"insufficient_sar_scenes:{sar_val}")

                        archive_passed = (len(archive_rejections) == 0)

                        # Decide resolution and approval
                        if physics_geometry_passed_1m and archive_passed and real_evidence_passed:
                            one_meter_advisory_mask[r][c] = True
                            advisory_approved_cells += 1
                            # Fine research visualization remains possible,
                            # but effective scientific resolution is *not*
                            # improved by model fit, archive score or a display
                            # resampling operation.
                            effective_resolution_map[r][c] = max(10.0, float(selected_res_m))
                            approval_reasons_by_cell[r][c].append(
                                "state_cell_fine_evidence_unverified"
                            )
                        elif physics_geometry_passed_sub5m and real_evidence_passed:
                            one_meter_advisory_mask[r][c] = False
                            model_assisted_2_5m_mask[r][c] = True
                            generalized_5m_mask[r][c] = False
                            # Keep model-assisted display diagnostic separate
                            # from independent, state-specific effective scale.
                            effective_resolution_map[r][c] = max(10.0, float(selected_res_m))
                            model_assisted_2_5m_cells += 1
                            cell_rejections = physics_rejections_1m + archive_rejections
                            approval_reasons_by_cell[r][c].extend(cell_rejections)
                            for ar in cell_rejections:
                                approval_reason_summary[ar] = approval_reason_summary.get(ar, 0) + 1
                        else:
                            one_meter_advisory_mask[r][c] = False
                            model_assisted_2_5m_mask[r][c] = False
                            generalized_5m_mask[r][c] = False
                            effective_resolution_map[r][c] = 10.0
                            all_rejections = physics_rejections + archive_rejections
                            if not real_evidence_passed:
                                all_rejections.append("no_real_asmae_evidence")
                            approval_reasons_by_cell[r][c].extend(all_rejections)
                            for ar in all_rejections:
                                approval_reason_summary[ar] = approval_reason_summary.get(ar, 0) + 1

                one_meter_advisory_coverage_pct = (advisory_approved_cells / max(valid_cells, 1)) * 100.0 if valid_cells > 0 else 0.0
                one_meter_certified_coverage_pct = (certified_approved_cells / max(valid_cells, 1)) * 100.0 if valid_cells > 0 else 0.0
                model_assisted_2_5m_coverage_pct = (model_assisted_2_5m_cells / max(valid_cells, 1)) * 100.0 if valid_cells > 0 else 0.0
                generalized_5m_coverage_pct = (generalized_5m_cells / max(valid_cells, 1)) * 100.0 if valid_cells > 0 else 0.0
                diagnostics["ml_state"] = ml_state
                diagnostics["approval_reason_summary"] = approval_reason_summary
                diagnostics["one_meter_physics_coverage_pct"] = model_assisted_2_5m_coverage_pct

                # Emit float representations of these masks plus effective_resolution_map in raster_maps
                if np is not None:
                    raster_maps["ASMAE_1M_ADVISORY_MASK"] = np.asarray(one_meter_advisory_mask, dtype=float).tolist()
                    raster_maps["ASMAE_1M_CERTIFIED_MASK"] = np.asarray(one_meter_certified_mask, dtype=float).tolist()
                    raster_maps["ASMAE_2_5M_MODEL_ASSISTED_MASK"] = np.asarray(model_assisted_2_5m_mask, dtype=float).tolist()
                    raster_maps["ASMAE_5M_GENERALIZED_MASK"] = np.asarray(generalized_5m_mask, dtype=float).tolist()
                else:
                    raster_maps["ASMAE_1M_ADVISORY_MASK"] = [[1.0 if one_meter_advisory_mask[rr][cc] else 0.0 for cc in range(target_w)] for rr in range(target_h)]
                    raster_maps["ASMAE_1M_CERTIFIED_MASK"] = [[1.0 if one_meter_certified_mask[rr][cc] else 0.0 for cc in range(target_w)] for rr in range(target_h)]
                    raster_maps["ASMAE_2_5M_MODEL_ASSISTED_MASK"] = [[1.0 if model_assisted_2_5m_mask[rr][cc] else 0.0 for cc in range(target_w)] for rr in range(target_h)]
                    raster_maps["ASMAE_5M_GENERALIZED_MASK"] = [[1.0 if generalized_5m_mask[rr][cc] else 0.0 for cc in range(target_w)] for rr in range(target_h)]
                raster_maps["ASMAE_EFFECTIVE_RESOLUTION_MAP"] = effective_resolution_map

                # Emit support/diagnostic surfaces in raster_maps (only valid 2D grids)
                for map_key, src_dict in [
                    ("ASMAE_ML_AGREEMENT", bma_maps),
                    ("ASMAE_ARCHIVE_SUPPORT", confidence_maps),
                    ("ASMAE_ENKF_SUPPORT", retrovalidation_maps),
                    ("ASMAE_RADIOMETRIC_SUPPORT", retrovalidation_maps),
                    ("ASMAE_RETROVALIDATION_SCORE", retrovalidation_maps),
                    ("ASMAE_BMA_DISAGREEMENT", bma_maps),
                    ("ASMAE_POSTERIOR_CONCENTRATION", confidence_maps),
                    ("ASMAE_UNCERTAINTY", uncertainty_maps),
                ]:
                    grid_candidate = src_dict.get(map_key)
                    if grid_matches(grid_candidate):
                        raster_maps[map_key] = grid_candidate

                # Export biophysical microzone profiles and clusters into raster_maps
                if getattr(self, "_biophysical_profiles", None):
                    cluster_num_map = {
                        "bio_retentive_fertile": 1.0,
                        "bio_moderate_loam": 2.0,
                        "bio_rapid_drainage_sand": 3.0,
                        "bio_saline_stressed": 4.0,
                    }
                    c_map = {}
                    w_map = {}
                    n_map = {}
                    s_map = {}
                    t_map = {}
                    for mz_id, p in self._biophysical_profiles.items():
                        cid = getattr(p, "biophysical_cluster_id", "bio_moderate_loam")
                        c_map[mz_id] = cluster_num_map.get(cid, 2.0)
                        w_map[mz_id] = float(getattr(p, "water_retention_index", 0.5))
                        n_map[mz_id] = float(getattr(p, "nutrient_response_index", 0.5))
                        s_map[mz_id] = float(getattr(p, "salinity_persistence_index", 0.1))
                        t_map[mz_id] = float(getattr(p, "thermal_sensitivity_index", 0.3))
                    
                    c_grid = self._microzone_scalar_to_grid(c_map, target_rows=target_rows_arg, target_cols=target_cols_arg)
                    w_grid = self._microzone_scalar_to_grid(w_map, target_rows=target_rows_arg, target_cols=target_cols_arg)
                    n_grid = self._microzone_scalar_to_grid(n_map, target_rows=target_rows_arg, target_cols=target_cols_arg)
                    s_grid = self._microzone_scalar_to_grid(s_map, target_rows=target_rows_arg, target_cols=target_cols_arg)
                    t_grid = self._microzone_scalar_to_grid(t_map, target_rows=target_rows_arg, target_cols=target_cols_arg)
                    
                    if grid_matches(c_grid):
                        raster_maps["ASMAE_BIOPHYSICAL_CLUSTERS"] = c_grid
                    if grid_matches(w_grid):
                        raster_maps["ASMAE_WATER_RETENTION"] = w_grid
                    if grid_matches(n_grid):
                        raster_maps["ASMAE_NUTRIENT_RESPONSE"] = n_grid
                    if grid_matches(s_grid):
                        raster_maps["ASMAE_SALINITY_PERSISTENCE"] = s_grid
                    if grid_matches(t_grid):
                        raster_maps["ASMAE_THERMAL_SENSITIVITY"] = t_grid
                    
                    diagnostics["biophysical_microzones"] = {
                        mz_id: (p.to_dict() if hasattr(p, "to_dict") else dict(p))
                        for mz_id, p in self._biophysical_profiles.items()
                    }

        # Save these into diagnostics so they are propagated to serialization
        diagnostics["one_meter_advisory_coverage_pct"] = one_meter_advisory_coverage_pct
        diagnostics["one_meter_certified_coverage_pct"] = one_meter_certified_coverage_pct
        diagnostics["model_assisted_2_5m_coverage_pct"] = model_assisted_2_5m_coverage_pct
        diagnostics["generalized_5m_coverage_pct"] = generalized_5m_coverage_pct
        diagnostics["one_meter_advisory_mask"] = one_meter_advisory_mask
        diagnostics["model_assisted_2_5m_mask"] = model_assisted_2_5m_mask
        diagnostics["generalized_5m_mask"] = generalized_5m_mask
        diagnostics["effective_resolution_map"] = effective_resolution_map
        diagnostics["approval_reasons_by_cell"] = approval_reasons_by_cell

        # ── V92.4-BC.8 Hard coverage gate and integrity checks ──────────────────────
        # S1 present check
        from .geometry.scene_stack_builder import _extract_packages
        s1_pkgs = _extract_packages(getattr(inp, "layer0_source_packages", {}) or {}, "sentinel1")
        if s1_pkgs:
            extracted_s1 = False
            for scene in production_scenes:
                if getattr(scene, "sensor", "") == "S1":
                    bands = getattr(scene, "bands", {})
                    if "sar_vv" in bands or "sar_vh" in bands or "sar_ratio" in bands or "sar_wetness_proxy" in bands:
                        extracted_s1 = True
                        break
            if not extracted_s1:
                diagnostics["s1_capability_status"] = "unavailable"
                diagnostics["s1_capability_reason"] = "no_compatible_s1_observations_extracted"

        # Archive consumption check
        archive_status = getattr(inp, "archive_metrics_status", None)
        archive_hash = getattr(inp, "archive_metrics_hash", None)
        if archive_status != "unavailable":
            if not archive_hash or not archive_status or not archive_status_ok(archive_status):
                diagnostics["archive_authority_allowed"] = False
                diagnostics["archive_authority_reason"] = (
                    f"invalid_archive_contract:{archive_status}"
                )

        # EnKF and BMA validation checks
        if not state_result.get("enkf_mode"):
            raise ASMAEChainIntegrityError("V92.4-BC.8: EnKF mode is missing.")
        if bundle is None or not bundle.operators:
            raise ASMAEChainIntegrityError("V92.4-BC.8: Operator info is missing.")
        if not bma_result or "bma_weights_production" not in bma_result:
            diagnostics["bma_authority_allowed"] = False
            diagnostics["bma_authority_reason"] = "bma_weights_missing"
        # Missing BMA blocks BMA-derived and production authority only. It must
        # not erase a valid diagnostic Ht/EnKF posterior raster.

        # ML validation check
        from .config import ASMAE_ML_EXPERTS_ENABLED
        if ASMAE_ML_EXPERTS_ENABLED:
            active_ml_experts = bma_result.get("active_ml_experts", [])
            ml_agreement = bma_result.get("ml_agreement") or bma_result.get("shadow_ml_agreement")
            ml_unavailable_reason = bma_result.get("ml_unavailable_reason") or bma_result.get("ml_expert_unavailable_reason")
            
            if not active_ml_experts and not ml_unavailable_reason:
                diagnostics["ml_authority_allowed"] = False
                diagnostics["ml_authority_reason"] = "ml_expert_proof_missing"

        # Hard coverage gate changed per P4 to prevent fallbacks when strict 1m approval is low
        if inp.mode in ("quick_visual", "standard") and inp.source_policy in ("hybrid", "asmae_diagnostic"):
            if one_meter_advisory_coverage_pct < 60.0:
                logger.warning(
                    f"V92.4-BC.8: ASMAE 1m advisory visual coverage is {one_meter_advisory_coverage_pct:.2f}%, "
                    f"which is below the required 60.0% threshold. Disabling strict 1m approval but keeping ASMAE advisory."
                )

        # V922: Operator refs from selected_bundle (persisted deterministically before hashing)
        if bundle is not None:
            op_refs = []
            try:
                from .cache import save_ht_matrix_artifact
            except Exception:
                save_ht_matrix_artifact = None
            for op in bundle.operators:
                op_id = getattr(op, "operator_id", "")
                ref = ""
                if (
                    save_ht_matrix_artifact is not None
                    and hasattr(op, "H_matrix")
                    and op.H_matrix is not None
                ):
                    try:
                        ref = save_ht_matrix_artifact(
                            op_id,
                            op.H_matrix,
                            tenant_id=getattr(inp, "tenant_id", None),
                            farm_id=getattr(inp, "farm_id", None),
                            plot_id=getattr(inp, "plot_id", None),
                            geometry_hash=getattr(inp, "geometry_hash", None),
                        )
                    except Exception:
                        ref = ""
                if ref:
                    op_refs.append(ref)
                elif op_id:
                    op_refs.append(op_id)
        elif isinstance(state_result.get("operators"), list):
            op_refs = [
                op.get("ref", "") for op in state_result["operators"]
            ]
        else:
            op_refs = []

        # The scientific grid is exactly the immutable metric graph/operator
        # grid. Geographic display grids and inferred transforms are never
        # published as ASMAE science.
        graph = getattr(self, "_graph", None)
        grid_spec = dict(graph.grid_spec) if graph is not None else {}
        if not grid_spec or not bundle or not bundle.operators:
            raise ASMAEChainIntegrityError(
                "Scientific raster output has no bound graph/operator grid"
            )
        is_synthetic_empty_grid = bool(
            getattr(graph, "_synthetic_empty_scene_grid", False)
            or not production_scenes
        )
        if is_synthetic_empty_grid:
            grid_spec["synthetic_empty_scene_grid"] = True
            grid_spec["diagnostic_only"] = True
            grid_spec["spatial_support_verified"] = False
            diagnostics["synthetic_empty_scene_grid"] = True
            diagnostics["spatial_support_verified"] = False
            diagnostics["diagnostic_only"] = True
            diagnostics["production_usable"] = False
        from .geometry.spatial_reference import require_projected_metric_crs
        require_projected_metric_crs(str(grid_spec.get("crs", "")))
        transform = list(grid_spec.get("transform") or [])
        if len(transform) != 6:
            raise ASMAEChainIntegrityError("Scientific grid has no canonical GDAL transform")
        width = int(grid_spec.get("width", 0) or 0)
        height = int(grid_spec.get("height", 0) or 0)
        expected_cells = width * height
        if width <= 0 or height <= 0 or expected_cells != bundle.graph_node_count:
            raise ASMAEChainIntegrityError(
                "Scientific grid dimensions do not match the selected graph"
            )
        grid_spec["transform"] = transform
        grid_spec["transform_convention"] = "GDAL"
        grid_spec["metric_grid_authoritative"] = not is_synthetic_empty_grid

        # IR-04/IR-08: evaluate 13 state-specific support layers on the
        # *scientific graph* (never on the resampled quick-visual grid).
        # No native scene or plot-level boolean is treated as an independently
        # qualified source footprint. An authoritative upstream footprint
        # adapter must be established before local fine detail is credited.
        from .resolution.statewise_engine_bridge import build_statewise_engine_support
        replay_receipt = getattr(inp, "bitemporal_replay_receipt", {}) or {}
        replay_query = replay_receipt.get("query_parameters", {}) if isinstance(replay_receipt, dict) else {}
        if not isinstance(replay_query, dict):
            replay_query = {}
        statewise_support = build_statewise_engine_support(
            raster_maps=statewise_scientific_raster_maps,
            uncertainty_maps=statewise_scientific_uncertainty_maps,
            grid_spec=grid_spec,
            geometry_sha256=str(getattr(inp, "geometry_hash", "") or ""),
            tenant_id=str(getattr(inp, "tenant_id", "") or ""),
            farm_id=str(getattr(inp, "farm_id", "") or ""),
            plot_id=str(inp.plot_id),
            valid_time=str(replay_query.get("observation_valid_time") or ""),
            knowledge_cutoff=str(replay_query.get("knowledge_cutoff_time") or ""),
            qualified_footprints=(),
        )
        diagnostics["statewise_spatial_support"] = statewise_support
        diagnostics["legacy_effective_resolution_map_role"] = (
            "advisory_display_only_not_state_cell_scientific_proof"
        )

        # Build asmae_evidence_state
        s2_count = 0
        s1_count = 0
        used_enkf = state_result.get("status") == "success"
        used_retrovalidation = retro_result.get("status") in ("success", "success_with_holdouts")
        used_bma = bma_result.get("status") == "success"
        used_ml = diagnostics.get("ml_state") in ("shadow_agreed", "shadow_disagreed")
        used_radiometric = consistency_result.get("overall_pass", False) if consistency_result else False

        if production_scenes:
            for s in production_scenes:
                sensor = getattr(s, "sensor", "")
                if sensor == "S2": s2_count += 1
                elif sensor == "S1": s1_count += 1

        s2_real_count = 0
        s1_real_count = 0
        
        # Check if bands are loaded and valid
        if production_scene_records:
            for s_dict in production_scene_records:
                s = s_dict.get("runtime")
                if not s:
                    continue
                sensor = getattr(s, "sensor", "")
                bands = getattr(s, "bands", {}) or {}
                w = getattr(s, "width", 0) or 0
                h = getattr(s, "height", 0) or 0
                crs = getattr(s, "crs", "") or ""
                transform = getattr(s, "transform", None)
                
                has_geom = w > 0 and h > 0 and crs and transform and len(transform) == 6
                
                qual = s_dict.get("quality")
                quality_passed = getattr(qual, "included", True) if qual else True
                
                if has_geom and quality_passed:
                    if sensor == "S2":
                        if "B04" in bands and "B08" in bands:
                            s2_real_count += 1
                    elif sensor == "S1":
                        if "VV" in bands or "VH" in bands:
                            s1_real_count += 1

        scene_mode = "unavailable"
        if getattr(self, "_scene_stack_status", None):
            scene_mode = getattr(self._scene_stack_status, "mode", "unavailable")

        # Call evidence classifier
        classification_res = classify_asmae_evidence(
            scenes=production_scenes,
            archive_metrics_status=getattr(inp, "archive_metrics_status", None),
            archive_metrics_hash=getattr(inp, "archive_metrics_hash", None),
            archive_baselines=getattr(inp, "archive_baselines", {}),
            retrovalidation_residuals=getattr(inp, "retrovalidation_residuals", {}),
            archive_bma=getattr(inp, "archive_bma", {}),
            raster_composites=(
                {} if inp.source_policy == "hybrid"
                else getattr(inp, "raster_composites", {})
            ),
            layer0_source_packages=getattr(inp, "layer0_source_packages", {}),
            is_pseudo=getattr(inp, "is_pseudo", False),
            telemetry=getattr(inp, "asmae_scene_fetch_telemetry", None),
        )

        state = classification_res.state
        real_asmae_evidence = classification_res.real_asmae_evidence

        # Let's preserve other details for backward compatibility
        archive_products_available = archive_status_ok(getattr(inp, "archive_metrics_status", None))
        asmae_evidence_state = {
            "state": state,
            "state_availability": diagnostics.get("state_availability", "UNAVAILABLE"),
            "authority_level": diagnostics.get("authority_level", "DIAGNOSTIC_ONLY"),
            "posterior_available": bool(diagnostics.get("posterior_available", False)),
            "stage_status": diagnostics.get("stage_status", {}),
            "scene_stack_mode": scene_mode,
            "full_scene_stack": state == "full_scene_stack",
            "archive_backed_asmae": state == "archive_backed_asmae",
            "raster_composite_evidence": state == "composite_assimilated_asmae",
            "composite_assimilated_asmae": state == "composite_assimilated_asmae",
            "plot_level_observation_evidence": state == "plot_level_observation_evidence",
            "s2_scene_count": s2_count,
            "s1_scene_count": s1_count,
            "archive_products_available": archive_products_available,
            "archive_products_hash": getattr(inp, "archive_metrics_hash", None),
            "used_enkf": used_enkf,
            "used_retrovalidation": used_retrovalidation,
            "used_bma": used_bma,
            "used_ml": used_ml,
            "used_radiometric": used_radiometric,
            "used_archive": archive_products_available,
            "production_ensemble_scene_ids": [
                getattr(scene, "scene_id", "") for scene in production_scenes
            ],
            "advisory_ensemble_available": bool(
                state_result.get("advisory_ensemble")
            ),
            "advisory_ensemble_scene_ids": state_result.get(
                "advisory_ensemble_scene_ids", []
            ),
            "real_asmae_evidence": real_asmae_evidence,
            "raster_composite_keys": list(getattr(inp, "raster_composites", {}).keys()) if getattr(inp, "raster_composites", None) else [],
            "allowed_outputs": classification_res.allowed_outputs,
            "blocked_outputs": classification_res.blocked_outputs,
            "reason": classification_res.reason,
            "visual_fusion_allowed": classification_res.visual_fusion_allowed,
            "archive_context_allowed": classification_res.archive_context_allowed,
            "experimental_visual_allowed": classification_res.experimental_visual_allowed,
            "source_reality": classification_res.source_reality,
            "real_scene_count": classification_res.real_scene_count,
            "s2_real_scene_count": classification_res.s2_real_scene_count,
            "s1_real_scene_count": classification_res.s1_real_scene_count,
            "missing_bands": classification_res.missing_bands,
            "current_1m_approval_allowed": classification_res.current_1m_approval_allowed,
            "test_override": classification_res.test_override,
            "real_provider_product": classification_res.real_provider_product,
            "production_usable": classification_res.production_usable,
            "diagnostic_only": classification_res.diagnostic_only,
            "asmae_advisory_evidence": classification_res.asmae_advisory_evidence,
            "composite_fusion_allowed": classification_res.composite_fusion_allowed,
            "authority": classification_res.authority,
            "visualization_allowed": classification_res.visualization_allowed,
            "composite_advisory_allowed": classification_res.composite_advisory_allowed,
            "scientific_surface_allowed": classification_res.scientific_surface_allowed,
            "prescription_driver_allowed": classification_res.prescription_driver_allowed,
            "state_update_allowed": classification_res.state_update_allowed,
        }

        # P4: If advisory coverage is below 60%, current_1m_approval_allowed is forced to False
        if inp.mode in ("quick_visual", "standard") and inp.source_policy in ("hybrid", "asmae_diagnostic"):
            if one_meter_advisory_coverage_pct < 60.0:
                asmae_evidence_state["current_1m_approval_allowed"] = False

        # A global scene/plot approval is never valid per-cell certification.
        # True support must originate in the state-cell proof ledger.
        has_local_evidence = False
        if not has_local_evidence:
            asmae_evidence_state["current_1m_approval_allowed"] = False

        # Compile weather proof details (BC.10.17 P2.2)
        from datetime import timedelta
        w_series = getattr(inp, "weather_daily_series", {}) or {}
        w_missing = []
        if getattr(inp, "start_date", None) and getattr(inp, "end_date", None):
            curr_dt = inp.start_date
            while curr_dt <= inp.end_date:
                dt_str = curr_dt.strftime("%Y-%m-%d")
                if dt_str not in w_series:
                    w_missing.append(dt_str)
                curr_dt += timedelta(days=1)

        completeness = getattr(inp, "variable_completeness", {}) or {}
        w_status = getattr(inp, "weather_archive_status", "unavailable")
        if completeness:
            non_zeros = [v for v in completeness.values() if v > 0.0]
            if len(non_zeros) == len(completeness):
                w_status = "available"
            elif len(non_zeros) > 0:
                w_status = "partial"
            else:
                w_status = "unavailable"

        weather_used_for = []
        if completeness.get("precipitation_mm", 0.0) > 0.0:
            weather_used_for.append("weather_drydown")
        if completeness.get("precipitation_mm", 0.0) > 0.0 and completeness.get("et0_mm", 0.0) > 0.0:
            weather_used_for.append("weather_water_balance")
        if completeness.get("temp_max_c", 0.0) > 0.0:
            weather_used_for.append("weather_heat_stress")
        if completeness.get("humidity_mean_pct", 0.0) > 0.0:
            weather_used_for.append("weather_humidity_disease_pressure")
        if completeness.get("wind_speed_m_s", 0.0) > 0.0:
            weather_used_for.append("weather_wind_desiccation_pressure")

        # Compile asmae_proof (BC.10.17 P4.1)
        s2_real_count = classification_res.s2_real_scene_count
        s1_real_count = classification_res.s1_real_scene_count
        proxy_count = 0
        test_fixture_count = 0
        if getattr(self, "_scene_stack", None):
            for s in getattr(self._scene_stack, "scenes", []):
                reality = getattr(s.get("runtime"), "source_reality", "")
                if reality == "raster_composite_proxy":
                    proxy_count += 1
                elif reality == "test_fixture_raster":
                    test_fixture_count += 1

        # Resolve EnKF proof details
        state_result_dict = state_result if isinstance(state_result, dict) else {}
        enkf_mode_val = state_result_dict.get("enkf_mode", "proxy_mean_level")
        full_enkf = state_result_dict.get("full_enkf_credit_allowed", False)
        has_fallback = state_result_dict.get("has_enkf_proxy_fallback", False)
        update_reports = state_result_dict.get("update_report", [])
        from .feature_export import build_state_support_ledger, export_asmae_feature_pack
        state_support_ledger = build_state_support_ledger(update_reports)
        diagnostics["state_support_ledger"] = state_support_ledger

        # Capability is an execution result, not merely an input-package flag.
        # Finalize S1 truth from accepted SAR observation updates so a working
        # VV/VH/ratio path cannot remain labelled unavailable.
        sar_observation_names = {
            "sar_vv", "sar_vh", "sar_ratio", "vv", "vh", "vv_vh_ratio",
            "sar_wetness_proxy",
        }
        accepted_s1_reports = [
            report for report in update_reports
            if isinstance(report, dict)
            and report.get("update_applied") is True
            and (
                str(report.get("sensor", "")).upper() in ("S1", "SENTINEL1", "SENTINEL-1")
                or str(report.get("obs_name", "")).lower() in sar_observation_names
            )
        ]
        accepted_s1_features = sorted({
            str(report.get("obs_name", "")).lower()
            for report in accepted_s1_reports
            if str(report.get("obs_name", "")).strip()
        })
        production_s1_scene_ids = sorted({
            str(getattr(scene, "scene_id", getattr(scene, "id", "")) or "")
            for scene in production_scenes
            if str(getattr(scene, "sensor", "")).upper() in ("S1", "SENTINEL1", "SENTINEL-1")
        } - {""})
        if accepted_s1_reports:
            diagnostics.update({
                "s1_capability_status": "available",
                "s1_capability_reason": "accepted_s1_scene_operator_updates",
                "s1_scene_count": len(production_s1_scene_ids),
                "s1_scene_ids": production_s1_scene_ids,
                "s1_accepted_update_count": len(accepted_s1_reports),
                "s1_accepted_features": accepted_s1_features,
            })
        elif production_s1_scene_ids:
            diagnostics.update({
                "s1_capability_status": "available_no_state_update",
                "s1_capability_reason": "s1_scene_loaded_without_accepted_update",
                "s1_scene_count": len(production_s1_scene_ids),
                "s1_scene_ids": production_s1_scene_ids,
                "s1_accepted_update_count": 0,
                "s1_accepted_features": [],
            })
        diagnostics["graph_regularization_report"] = state_result_dict.get(
            "graph_regularization_report", []
        )
        diagnostics["graph_regularization_applied"] = bool(
            state_result_dict.get("graph_regularization_applied", False)
        )
        diagnostics["initialization_proof"] = dict(
            state_result_dict.get("initialization_proof", {}) or {}
        )
        diagnostics["process_model_inputs"] = dict(
            state_result_dict.get("process_model_inputs", {}) or {}
        )
        advisory_ensemble = state_result_dict.get("advisory_ensemble", {})
        if advisory_ensemble:
            from .cache import stable_value_hash
            diagnostics["ensemble_partition_proof"] = {
                "production_scene_ids": state_result_dict.get("production_ensemble_scene_ids", []),
                "advisory_scene_ids": state_result_dict.get("advisory_ensemble_scene_ids", []),
                "production_posterior_hash": stable_value_hash(state_result_dict.get("raster_maps", {})),
                "advisory_posterior_hash": stable_value_hash(advisory_ensemble.get("raster_maps", {})),
                "production_excludes_proxy_evidence": True,
                "proxy_changes_can_only_affect": "advisory_posterior",
            }
        if any(
            isinstance(rep, dict)
            and rep.get("update_applied") is True
            and "proxy" in str(rep.get("mode", ""))
            for rep in update_reports
        ):
            has_fallback = True
            full_enkf = False

        obs_modes = {}
        for rep in update_reports:
            if isinstance(rep, dict):
                observation_key = "{}:{}".format(
                    rep.get("scene_id", "unknown_scene"),
                    rep.get("obs_name", "unknown"),
                )
                obs_modes[observation_key] = rep.get("mode", "unknown")

        prod_bma_valid = (bma_result.get("status") == "success" and bma_result.get("bma_weights_source") == "holdout_performance") if isinstance(bma_result, dict) else False
        bma_weights_val = bma_result.get("bma_weights_production", {}) if isinstance(bma_result, dict) else {}

        # Determine dynamic ml_status (P3.1)
        from .config import ASMAE_ML_EXPERTS_ENABLED
        has_ml_models = bool(bma_result.get("active_ml_experts")) if isinstance(bma_result, dict) else False
        if not ASMAE_ML_EXPERTS_ENABLED:
            ml_status = "disabled"
        elif not has_ml_models:
            ml_status = "unavailable"
        else:
            ml_status = "shadow_only"

        out_obj = ASMAEOutput(
            plot_id=inp.plot_id,
            run_id=inp.run_id,
            generated_at=datetime.now(timezone.utc),
            resolution_decision=resolution_decision,
            raster_maps=raster_maps,
            uncertainty_maps=uncertainty_maps,
            confidence_maps=confidence_maps,
            retrovalidation_maps=retrovalidation_maps,
            bma_maps=bma_maps,
            microzone_graph_ref=bundle.graph_ref if bundle else state_result.get("graph_ref", ""),
            state_timeline_ref=state_result.get("timeline_ref", ""),
            observation_operator_refs=op_refs,
            weak_labels=weak_labels,
            diagnostics=diagnostics,
            grid_spec=grid_spec,
            asmae_evidence_state=asmae_evidence_state,
        )
        out_obj.asmae_feature_pack = export_asmae_feature_pack(out_obj)

        feat_pack = out_obj.asmae_feature_pack or {}
        features_dict = feat_pack.get("feature_status", {})
        requested = list(features_dict.keys())
        available = [k for k, st in features_dict.items() if st.get("status") in ("real", "proxy_derived")]
        assimilated = [k for k, st in features_dict.items() if st.get("source_kind") in ("real_observation", "layer05_assimilated")]
        display_only = [k for k, st in features_dict.items() if st.get("usable_for_visual_only", False)]
        advisory_only = [k for k, st in features_dict.items() if st.get("usable_for_advisory", False) and not st.get("usable_for_field_approval", False)]
        missing = [k for k, st in features_dict.items() if st.get("status") in ("unavailable", "prior_constrained", "process_model_only")]
        drop_reasons = {
            k: st.get("drop_reason") or st.get("authority_block_reason") or "unknown"
            for k, st in features_dict.items()
            if st.get("status") in ("unavailable", "prior_constrained", "process_model_only")
        }

        # Build asmae_proof dictionary (BC.10.17 P4.1)
        asmae_proof = {
            "sentinel_proof": {
                "s2_real_scene_count": int(s2_real_count),
                "s1_real_scene_count": int(s1_real_count),
                "proxy_scene_count": int(proxy_count),
                "test_fixture_scene_count": int(test_fixture_count),
                "mean_only_scene_count": 0
            },
            "weather_proof": {
                "status": w_status,
                "source_reality": getattr(inp, "weather_source_reality", "missing"),
                "daily_count": len(w_series),
                "date_range": [inp.start_date.isoformat(), inp.end_date.isoformat()] if getattr(inp, "start_date", None) else [],
                "missing_days": w_missing,
                "missing_variables": getattr(inp, "missing_variables", []),
                "variable_completeness": completeness,
                "weather_hash": getattr(inp, "weather_archive_hash", None),
                "weather_used_for": weather_used_for
            },
            "enkf_proof": {
                "enkf_mode": enkf_mode_val,
                "enkf_executed": True if enkf_mode_val in ("ht_per_pixel", "ht_geometry_with_mean_observation") else False,
                "enkf_numerically_valid": bool(full_enkf),
                "full_enkf_credit_allowed": bool(full_enkf and classification_res.real_provider_product and classification_res.production_usable),
                "scientific_credit_level": (
                    "certified_production" if (full_enkf and classification_res.real_provider_product and classification_res.production_usable)
                    else "diagnostic_spatial_assimilation" if (full_enkf or s2_real_count > 0 or s1_real_count > 0)
                    else "prior_only"
                ),
                "has_enkf_proxy_fallback": bool(has_fallback),
                "per_pixel_update_count": sum(rep.get("n_pixels", 0) for rep in update_reports if isinstance(rep, dict) and "ht_per_pixel" in rep.get("mode", "")),
                "proxy_update_count": sum(1 for rep in update_reports if isinstance(rep, dict) and "proxy" in rep.get("mode", "")),
                "failed_update_count": sum(1 for rep in update_reports if isinstance(rep, dict) and "fail" in rep.get("mode", "")),
                "obs_modes": obs_modes,
                "update_reports": update_reports,
                "state_support_ledger": state_support_ledger,
                "graph_regularization_applied": diagnostics.get("graph_regularization_applied", False),
                "graph_regularization_report": diagnostics.get("graph_regularization_report", []),
                "initialization_proof": diagnostics.get("initialization_proof", {}),
                "process_model_inputs": diagnostics.get("process_model_inputs", {}),
            },
            "retrovalidation_proof": {
                "real_holdout_count": retro_result.get("n_real_holdout_scenes", 0) if isinstance(retro_result, dict) else 0,
                "proxy_holdout_count": retro_result.get("n_proxy_holdout_scenes", 0) if isinstance(retro_result, dict) else 0,
                "cell_level_support_available": bool(retro_result.get("cell_level_support_available", False) if isinstance(retro_result, dict) else False),
                "method": (
                    retro_result.get("retrovalidation_method")
                    or retro_result.get("method")
                ) if isinstance(retro_result, dict) else None,
                "successful_refit_count": retro_result.get("successful_refit_count", 0) if isinstance(retro_result, dict) else 0,
                "refit_proof": retro_result.get("refit_proof", []) if isinstance(retro_result, dict) else [],
                "current_run_used_for_approval": False
            },
            "radiometric_proof": {
                "overall_pass": consistency_result.get("overall_pass", False),
                "radiometric_mode": consistency_result.get("radiometric_mode", "unknown"),
                "full_radiometric_credit_allowed": consistency_result.get(
                    "full_radiometric_credit_allowed", False,
                ),
                "n_checked": consistency_result.get("n_checked", 0),
                "observation_mode_counts": consistency_result.get(
                    "observation_mode_counts", {},
                ),
                "per_index": consistency_result.get("per_index", {}),
                "per_scene_observation": consistency_result.get(
                    "per_scene_observation", [],
                ),
                "actions": consistency_result.get("actions", []),
            },
            "bma_proof": {
                "production_bma_valid": bool(prod_bma_valid),
                "weights_source": bma_result.get("bma_weights_source", "unavailable") if isinstance(bma_result, dict) else "unavailable",
                "bma_status": bma_result.get("status", "unavailable") if isinstance(bma_result, dict) else "unavailable",
                "active_experts": bma_result.get("active_experts", list(bma_weights_val.keys())) if isinstance(bma_result, dict) else [],
                "inactive_experts": [k for k in BMA_EXPERTS if k not in bma_weights_val],
                "active_independence_keys": bma_result.get("active_independence_keys", []) if isinstance(bma_result, dict) else [],
                "expert_proof": bma_result.get("expert_proof", {}) if isinstance(bma_result, dict) else {},
            },
            "ml_proof": {
                "ml_status": ml_status,
                "ml_production_weight": 0.0,
                "ml_used_for_approval": False,
                "ml_used_for_advisory": ml_status == "shadow_only"
            },
            "resolution_proof": {
                "field_approved_1m_mask_source": "local_resolution_evidence" if has_local_evidence else "unavailable",
                "advisory_1m_mask_source": "asmae_advisory_evidence" if asmae_evidence_state.get("asmae_advisory_evidence", False) else "proxy_visual" if asmae_evidence_state.get("visual_fusion_allowed", False) else "unavailable",
                "local_maps_required_for_approval": [
                    "local_retro_support_by_resolution[1]",
                    "local_archive_support_map",
                    "local_uncertainty_support_map",
                    "local_provider_scene_depth_map",
                    "local_gap_risk_map"
                ],
                "missing_local_maps": self._resolution_evidence.missing_reasons if getattr(self, "_resolution_evidence", None) else [
                    "local_retro_support_by_resolution[1]",
                    "local_archive_support_map",
                    "local_uncertainty_support_map",
                    "local_provider_scene_depth_map",
                    "local_gap_risk_map"
                ]
            },
            "feature_proof": {
                "requested": requested,
                "available": available,
                "assimilated": assimilated,
                "display_only": display_only,
                "advisory_only": advisory_only,
                "missing": missing,
                "drop_reasons": drop_reasons
            },
            "state_support_ledger": state_support_ledger,
            "ensemble_partition_proof": diagnostics.get("ensemble_partition_proof", {
                "production_scene_ids": state_result_dict.get("production_ensemble_scene_ids", []),
                "advisory_scene_ids": state_result_dict.get("advisory_ensemble_scene_ids", []),
                "production_excludes_proxy_evidence": True,
            }),
            "coarse_prior_proof": {
                "expected_layers": [
                    "layer2_intelligence", "layer3_water", "layer4_nutrients",
                    "layer5_biotic", "layer6_yield", "layer7_risk", "layer8_action",
                ],
                "layers": {
                    layer_name: {
                        "present": layer_name in (getattr(inp, "coarse_layer_outputs", {}) or {}),
                        "status": ((getattr(inp, "coarse_layer_outputs", {}) or {}).get(layer_name) or {}).get("status", "missing"),
                        "evidence": ((getattr(inp, "coarse_layer_outputs", {}) or {}).get(layer_name) or {}).get("evidence", []),
                    }
                    for layer_name in [
                        "layer2_intelligence", "layer3_water", "layer4_nutrients",
                        "layer5_biotic", "layer6_yield", "layer7_risk", "layer8_action",
                    ]
                },
            },
        }
        out_obj.asmae_proof = asmae_proof

        # Publish one canonical plot-state artifact. Authority is the
        # intersection of scientific gates and rollout permissions; state or
        # feature-level claims can never exceed it.
        from .plot_state import (
            aggregate_spatial_posterior,
            build_plot_state_artifact,
            intersect_artifact_authority,
        )
        scientific_production_usable = bool(diagnostics.get("production_usable", False)) and not is_test_override
        permissions = dict(getattr(inp, "execution_permissions", {}) or {})
        # Shadow / quick visual may compute diagnostics but must never
        # acquire state, Layer1, prescription or weak-label export authority.
        production_allowed = production_mode_allowed(inp.mode, permissions) and not is_test_override
        current_spatial = bool(
            state_result_dict.get("status") == "success"
            and raster_maps
            and not is_degraded
        )
        requested_authority = (
            "DIAGNOSTIC"
            if is_test_override
            else "RETROVALIDATED"
            if scientific_production_usable
            and used_retrovalidation
            and prod_bma_valid
            else "MODEL_ASSISTED"
            if current_spatial
            else "DIAGNOSTIC"
        )
        scene_times = [
            getattr(scene, "acquisition_time", None)
            for scene in production_scenes
            if getattr(scene, "acquisition_time", None) is not None
        ]
        evidence_cutoff = max(scene_times) if scene_times else inp.end_date
        belief_valid = inp.end_date if getattr(inp, "end_date", None) else evidence_cutoff
        artifact = build_plot_state_artifact(
            plot_id=inp.plot_id,
            run_id=inp.run_id,
            as_of=evidence_cutoff,
            belief_valid_time=belief_valid,
            spatial_evidence_cutoff=evidence_cutoff,
            availability=(
                "CURRENT_SPATIAL_ASSIMILATED"
                if current_spatial
                else diagnostics.get("state_availability", "UNAVAILABLE")
            ),
            authority=requested_authority,
            posterior=aggregate_spatial_posterior(state_result_dict, support_ledger=state_support_ledger),
            support_ledger=state_support_ledger,
            production_usable=scientific_production_usable,
            current_spatial_assimilation=current_spatial,
            geometry_hash=inp.geometry_hash,
            evidence_hash=bundle.content_hash if bundle else "",
            reason=(
                "test_override_active_blocks_certification"
                if is_test_override
                else diagnostics.get("production_usable_reason", "")
                if not scientific_production_usable
                else "spatial_posterior_passed_scientific_gates"
            ),
        )
        artifact = intersect_artifact_authority(
            artifact,
            production_allowed=production_allowed,
            scientific_production_usable=scientific_production_usable,
        )
        final_production_usable = bool(artifact.get("production_usable", False)) and not is_test_override
        out_obj.plot_state_artifact = artifact
        diagnostics["scientific_production_usable"] = scientific_production_usable
        diagnostics["production_authority_allowed"] = production_allowed
        diagnostics["production_usable"] = final_production_usable
        diagnostics["diagnostic_only"] = (not final_production_usable) or bool(is_test_override)
        diagnostics["authority_level"] = artifact["authority_level"]
        diagnostics["state_availability"] = artifact["state_availability"]
        diagnostics["current_spatial_assimilation"] = current_spatial
        diagnostics["spatial_raster_available"] = bool(current_spatial and raster_maps)
        diagnostics["state_update_allowed"] = final_production_usable
        diagnostics["layer1_export_allowed"] = final_production_usable
        diagnostics["prescription_driver_allowed"] = bool(final_production_usable and not is_test_override)
        diagnostics["weak_label_export_allowed"] = bool(
            final_production_usable
            and permissions.get("training_export_allowed") is True
            and inp.mode not in ("shadow", "quick_visual")
            and not is_test_override
        )
        if not diagnostics["weak_label_export_allowed"]:
            out_obj.weak_labels = []
        asmae_evidence_state.update({
            "state_availability": artifact["state_availability"],
            "authority_level": artifact["authority_level"],
            "posterior_available": bool(artifact.get("posterior")),
            "production_usable": final_production_usable,
            "diagnostic_only": bool(diagnostics["diagnostic_only"]),
            "test_override": bool(asmae_evidence_state.get("test_override", False) or is_test_override),
            "current_spatial_assimilation": current_spatial,
            "spatial_raster_available": bool(current_spatial and raster_maps),
            "state_update_allowed": final_production_usable,
            "prescription_driver_allowed": bool(final_production_usable and not is_test_override),
            "scientific_surface_allowed": bool(final_production_usable and not is_test_override),
            "current_1m_approval_allowed": bool(
                final_production_usable and has_local_evidence and not is_test_override
            ),
        })
        for status in features_dict.values():
            if not isinstance(status, dict):
                continue
            status["usable_for_field_approval"] = bool(
                status.get("usable_for_field_approval", False)
                and final_production_usable
            )
        asmae_proof["authority_proof"] = {
            "requested_authority": requested_authority,
            "final_authority": artifact["authority_level"],
            "scientific_production_usable": scientific_production_usable,
            "production_authority_allowed": production_allowed,
            "field_approval_allowed": final_production_usable,
            "test_override_active": bool(is_test_override),
            "plot_state_content_hash": artifact["content_hash"],
        }
        asmae_proof["spatial_normalization"] = list(
            getattr(self, "_spatial_proof", []) or []
        )
        out_obj.asmae_evidence_state = asmae_evidence_state
        out_obj.asmae_feature_pack = feat_pack
        out_obj.asmae_proof = asmae_proof

        # Populate Layer 1 / Layer 10 integration summaries & finalize provenance
        # BEFORE provenance.compute_content_hash() and ASMAEOutput.content_hash().
        out_obj.layer1_raster_composites = {
            "export_allowed": bool(final_production_usable),
            "resolution_m": (
                resolution_decision.selected_effective_resolution_m
                if resolution_decision else DEFAULT_RESOLUTION_M
            ),
            "state_keys": sorted(statewise_scientific_raster_maps.keys()),
            "grid_spec": dict(grid_spec),
        }
        out_obj.layer10_surfaces = {
            "visual_allowed": bool(diagnostics.get("visual_allowed", False)),
            "resolution_m": (
                resolution_decision.selected_visual_resolution_m
                if resolution_decision else DEFAULT_RESOLUTION_M
            ),
            "safe_for_1m_claim": bool(
                resolution_decision.safe_for_1m_claim and not is_test_override
            ) if resolution_decision else False,
            "diagnostic_only": bool(diagnostics["diagnostic_only"]),
            "available_state_surfaces": sorted(statewise_scientific_raster_maps.keys()),
            "available_confidence_surfaces": sorted(confidence_maps.keys()),
            "available_retrovalidation_surfaces": sorted(retrovalidation_maps.keys()),
            "available_bma_surfaces": sorted(bma_maps.keys()),
            "grid_spec": dict(grid_spec),
        }

        provenance.operator_manifest_refs = list(op_refs)
        provenance.completed_at = datetime.now(timezone.utc)
        provenance.audit_log = self._audit_log
        provenance.compute_content_hash()
        out_obj.provenance = provenance.to_dict()
        return out_obj

    def _microzone_to_grid(
        self,
        mz_data: dict,
        rd: Optional[ResolutionDecision] = None,
        target_rows: Optional[int] = None,
        target_cols: Optional[int] = None,
    ) -> dict:
        """Convert {mz_id: [val_per_state]} → {state_name: [[2D grid]]}."""
        if not mz_data:
            return {}

        first_key = next(iter(mz_data))
        if isinstance(first_key, str) and first_key in STATE_NAMES:
            return mz_data

        from .config import N_STATES
        max_r = 0
        max_c = 0
        parsed_rows: List[int] = []
        parsed_cols: List[int] = []
        parsed_vecs: List[Any] = []
        all_uniform = True
        for mz_id, state_vec in mz_data.items():
            parts = str(mz_id).split("_")
            if len(parts) >= 3:
                try:
                    r = int(parts[1])
                    c = int(parts[2])
                    if r >= 0 and c >= 0:
                        if r > max_r:
                            max_r = r
                        if c > max_c:
                            max_c = c
                        parsed_rows.append(r)
                        parsed_cols.append(c)
                        parsed_vecs.append(state_vec)
                        if not (isinstance(state_vec, (list, tuple)) and len(state_vec) == N_STATES):
                            all_uniform = False
                except ValueError:
                    pass

        n_rows = (
            max(max_r + 1, int(target_rows))
            if target_rows is not None and int(target_rows) > 0
            else (max_r + 1)
        )
        n_cols = (
            max(max_c + 1, int(target_cols))
            if target_cols is not None and int(target_cols) > 0
            else (max_c + 1)
        )

        if (
            np is not None
            and all_uniform
            and parsed_vecs
            and len(parsed_vecs) == n_rows * n_cols
        ):
            try:
                vec_arr = np.asarray(parsed_vecs, dtype=float)
                if vec_arr.ndim == 2 and vec_arr.shape == (len(parsed_vecs), N_STATES) and np.all(np.isfinite(vec_arr)):
                    grid_cube = np.empty((N_STATES, n_rows, n_cols), dtype=float)
                    r_idx = np.asarray(parsed_rows, dtype=np.intp)
                    c_idx = np.asarray(parsed_cols, dtype=np.intp)
                    grid_cube[:, r_idx, c_idx] = vec_arr.T
                    return {
                        name: grid_cube[s_idx].tolist()
                        for s_idx, name in enumerate(STATE_NAMES)
                    }
            except (TypeError, ValueError):
                pass

        result = {}
        for s_idx, name in enumerate(STATE_NAMES):
            grid: List[List[Optional[float]]] = [[None] * n_cols for _ in range(n_rows)]
            for r, c, state_vec in zip(parsed_rows, parsed_cols, parsed_vecs):
                if isinstance(state_vec, (list, tuple)) and s_idx < len(state_vec):
                    val = state_vec[s_idx]
                    if val is not None:
                        try:
                            fval = float(val)
                            grid[r][c] = fval if math.isfinite(fval) else None
                        except (ValueError, TypeError):
                            pass
                    else:
                        grid[r][c] = None
            result[name] = grid

        return result

    def _skeleton_output(
        self,
        inp: ASMAEInput,
        provenance: ASMAEProvenance,
        not_impl_msg: str,
    ) -> ASMAEOutput:
        """Return a minimal valid output when a step is not yet implemented."""
        rd = getattr(self, "_resolution_decision", None)
        if rd is None:
            rd = ResolutionDecision(
                candidate_resolutions_tested_m=[DEFAULT_RESOLUTION_M],
                selected_effective_resolution_m=DEFAULT_RESOLUTION_M,
                selected_visual_resolution_m=DEFAULT_RESOLUTION_M,
                selected_state_update_resolution_m=DEFAULT_RESOLUTION_M,
                selected_training_resolution_m=DEFAULT_RESOLUTION_M,
            )

        op_refs = [
            getattr(op, "operator_id", "")
            for op in getattr(self, "_operators", [])
        ]

        provenance.resolution_selected_m = rd.selected_effective_resolution_m
        provenance.completed_at = datetime.now(timezone.utc)
        provenance.audit_log = self._audit_log
        provenance.compute_content_hash()

        return ASMAEOutput(
            plot_id=inp.plot_id,
            run_id=inp.run_id,
            generated_at=datetime.now(timezone.utc),
            resolution_decision=rd,
            observation_operator_refs=op_refs,
            diagnostics={
                "skeleton": True,
                "not_implemented": not_impl_msg,
                "production_usable": False,
                "scientific_pass": False,
                "layer1_export_allowed": False,
                "weak_label_export_allowed": False,
                "reason": f"skeleton_not_implemented:{not_impl_msg}",
            },
            provenance=provenance.to_dict(),
        )

    # ════════════════════════════════════════════════════════════════
    # Audit helpers
    # ════════════════════════════════════════════════════════════════

    def _audit(self, step: str, status: str, **details) -> None:
        entry = ASMAEAuditStep(
            step=f"{step}:{status}",
            timestamp=datetime.now(timezone.utc),
            details=details,
        )
        self._audit_log.append(entry.to_dict())
        progress_callback = self.config.get("_worker_progress_callback")
        if callable(progress_callback):
            try:
                progress_callback(step, status, details)
            except Exception as exc:
                # Lease loss is a commit-fence event and must stop obsolete
                # work. Display-only callback failures must not alter science.
                if getattr(exc, "worker_lease_lost", False):
                    raise
                logger.debug("ASMAE worker progress callback failed: %s", exc)
        logger.debug("ASMAE audit: %s — %s", step, status)

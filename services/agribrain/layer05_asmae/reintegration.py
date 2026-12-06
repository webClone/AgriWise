"""Completion-triggered ASMAE -> L1/L2/L10 snapshot reintegration."""

from __future__ import annotations

import math
import os
import sys
from typing import Any, Callable, Dict, Mapping, Optional

_AGRIBRAIN_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _AGRIBRAIN_ROOT not in sys.path:
    sys.path.insert(0, _AGRIBRAIN_ROOT)


REINTEGRATION_CONTRACT_VERSION = "asmae_orchestrator_reintegration_v2_terminal_publication"


def _mapping(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "__dict__"):
        return {
            str(key): item for key, item in vars(value).items()
            if not str(key).startswith("_")
        }
    return {}


def _complete_uncertainty_for_states(states: Any, sigmas: Any) -> bool:
    """Numerical authority requires complete uncertainty from the same posterior.

    Missing sigma, partial keys, non-finite values, or a covariance object
    mislabeled as standard deviations cannot be promoted into a numerical
    record. Zero is allowed only when explicitly supplied, never invented.
    """
    from services.agribrain.layer05_asmae.plot_snapshot_store import validate_complete_numerical_record
    return validate_complete_numerical_record({"states": states, "sigmas": sigmas})[0]


def _canonical_worldline_namespace(
    context: Mapping[str, Any], plot_namespace: Any
) -> str:
    """Resolve the one namespace used by the ASMAE and snapshot events.

    Canonical worldlines are scoped by ``tenant / farm / plot``.  A legacy
    ``"default"`` namespace here makes an otherwise valid ASMAE event look
    missing during reintegration because the parent lives under the farm
    namespace.  Fail closed if a durable manifest tries to bind a different
    namespace instead of silently creating a second worldline.
    """
    farm_id = str(getattr(plot_namespace, "farm_id", "") or "").strip()
    declared = str(context.get("worldline_namespace") or farm_id).strip()
    if not farm_id:
        raise ValueError("reintegration farm namespace is unavailable")
    if declared != farm_id:
        raise ValueError("reintegration worldline namespace mismatch")
    return farm_id


def _asmae_from_artifact(artifact: Any) -> Dict[str, Any]:
    layer = getattr(artifact, "layer_1", None)
    output = getattr(layer, "output", None)
    raw = getattr(output, "asmae_output", None)
    if raw is None:
        package = getattr(output, "_context_package", None)
        raw = getattr(package, "asmae_output", None)
    return _mapping(raw)


def _mark_completed_publication(frontend: Dict[str, Any], job_id: str) -> None:
    """Ensure an immutable completed snapshot cannot retain queued/running UI state."""
    def mark_supersession_complete(value: Any) -> None:
        if not isinstance(value, dict):
            return
        value["active_spatial_job_id"] = job_id
        value["active_spatial_job_status"] = "completed"
        value["supersession_reason"] = "completed_snapshot_current"

    display = frontend.get("source_policy_display_state")
    if isinstance(display, dict):
        plot_state = display.get("asmaePlotState")
        if isinstance(plot_state, dict):
            plot_state["activeSpatialJobId"] = job_id
            plot_state["activeSpatialJobStatus"] = "completed"
            plot_state["activeSpatialJobStage"] = "complete"
            plot_state["activeSpatialJobProgressPct"] = 100
            mark_supersession_complete(plot_state.get("spatialSupersession"))
            plot_state.pop("spatialRefreshFailure", None)
    for key in ("asmae_evidence_state", "core_asmae_evidence_state", "spatial_supersession"):
        state = frontend.get(key)
        if isinstance(state, dict):
            state["active_spatial_job_id"] = job_id
            state["active_spatial_job_status"] = "completed"
            state["active_spatial_job_stage"] = "complete"
            state["active_spatial_job_progress_pct"] = 100
            mark_supersession_complete(state.get("spatial_supersession"))


def _published_run_lineage(frontend: Mapping[str, Any]) -> Dict[str, Any]:
    """Read the exact run lineage frozen into a frontend publication."""
    payload = _mapping(frontend)
    audit = _mapping(payload.get("audit"))
    raw_layers = audit.get("lineage_map")
    if not isinstance(raw_layers, Mapping):
        raw_layers = payload.get("layer_run_ids")
    if not isinstance(raw_layers, Mapping):
        raw_layers = {}
    return {
        "orchestrator_run_id": str(
            audit.get("orchestrator_run_id")
            or payload.get("orchestrator_run_id")
            or payload.get("agribrain_run_id")
            or payload.get("run_id")
            or ""
        ),
        "orchestrator_artifact_hash": str(
            audit.get("artifact_hash")
            or payload.get("orchestrator_artifact_hash")
            or ""
        ),
        "layer_run_ids": {
            str(key): str(value)
            for key, value in raw_layers.items()
            if value is not None
        },
    }


def _commit_canonical_snapshot_event(
    *,
    result: Mapping[str, Any],
    plot_namespace: Any,
    geometry_hash: str,
    worldline_namespace: str,
    head: Mapping[str, Any],
    job_id: str,
    manifest_hash: str,
    parent_event_id: str = "",
    run_lineage: Optional[Mapping[str, Any]] = None,
    fencing_guard: Optional[Callable[[], Any]] = None,
    fencing_generation: Optional[int] = None,
    require_complete_scope: bool = False,
) -> Dict[str, Any]:
    """Commit the final worldline edge from immutable publication metadata."""
    from services.agribrain.common.plot_namespace import _coerce_namespace
    from services.agribrain.world_model.canonical_worldline import CanonicalWorldlineService

    ns = _coerce_namespace(plot_namespace, strict=require_complete_scope)
    plot_state = _mapping(result.get("plot_state_artifact"))
    evidence_state = _mapping(result.get("asmae_evidence_state"))
    worldline_time = str(
        plot_state.get("as_of")
        or result.get("as_of")
        or result.get("observation_or_valid_time")
        or evidence_state.get("as_of")
        or result.get("published_at")
        or ""
    ).strip()
    authority_ref = str(
        plot_state.get("authority_level")
        or evidence_state.get("authority_level")
        or result.get("authority_level")
        or ""
    ).strip()
    if result.get("production_usable") is not True:
        authority_ref = "DIAGNOSTIC_NO_STATE_UPDATE"
    if not worldline_time:
        raise ValueError("canonical snapshot worldline time is unavailable")
    if not authority_ref:
        raise ValueError("canonical snapshot authority is unavailable")

    lineage = _mapping(run_lineage)
    parent = str(
        parent_event_id or result.get("worldline_event_id") or ""
    ).strip()
    return CanonicalWorldlineService().commit_event(
        plot_id=ns.plot_id,
        event_type="CANONICAL_PLOT_SNAPSHOT",
        geometry_hash=str(geometry_hash or ""),
        authority=authority_ref,
        effective_at=worldline_time,
        observation_or_valid_time=worldline_time,
        tenant_id=ns.tenant_id,
        farm_id=ns.farm_id,
        namespace=worldline_namespace,
        parent_event_ids=[parent] if parent else [],
        fencing_guard=fencing_guard,
        fencing_generation=fencing_generation,
        require_complete_scope=require_complete_scope,
        payload={
            "snapshot_id": result.get("snapshot_id"),
            "snapshot_ref": head.get("node_ref") or head.get("snapshot_ref"),
            "asmae_content_hash": result.get("content_hash"),
            "crop_posterior_lineage": result.get("crop_posterior_lineage"),
            "crop_worldline_event_id": result.get(
                "crop_worldline_event_id"
            ),
            "phenology_worldline_event_id": result.get(
                "phenology_worldline_event_id"
            ),
            "job_id": job_id,
            "manifest_hash": manifest_hash,
            "publication_receipt_ref": head.get("publication_receipt_ref"),
            "publication_receipt_hash": head.get("publication_receipt_hash"),
            "orchestrator_run_id": lineage.get("orchestrator_run_id"),
            "orchestrator_artifact_hash": lineage.get(
                "orchestrator_artifact_hash"
            ),
            "layer_run_ids": dict(lineage.get("layer_run_ids") or {}),
        },
    )


def _is_reusable_publication(
    head: Mapping[str, Any],
    *,
    snapshot_id: str,
    job_id: str,
    manifest_hash: str,
) -> bool:
    """Return true only for this job's fully validated immutable publication."""
    if (
        head.get("snapshot_kind") != "asmae"
        or head.get("snapshot_id") != snapshot_id
        or str(head.get("job_id") or head.get("publication_job_id") or "")
        != str(job_id)
        or str(
            head.get("manifest_hash")
            or head.get("publication_manifest_hash")
            or ""
        )
        != str(manifest_hash)
    ):
        return False
    validation = _mapping(head.get("validation"))
    if not all(
        validation.get(key) is True
        for key in (
            "nodeValid",
            "publicationValid",
            "receiptValid",
            "inventoryValid",
            "bindingValid",
            "lineageValid",
            "schemaValid",
            "contractValid",
            "publicationStatusValid",
        )
    ):
        return False
    fe = _mapping(head.get("frontend_payload"))
    mode_state = _mapping(fe.get("mode_display_state"))
    canopy = _mapping(mode_state.get("canopy"))
    if canopy.get("displayLevel") == "unavailable" or canopy.get("grid_spec_status") == "grid_does_not_intersect_plot":
        return False
    return True


def rebuild_canonical_plot_snapshot(
    *,
    asmae_result: Mapping[str, Any],
    context: Mapping[str, Any],
    job_id: str,
    manifest_hash: str,
    parent_event_id: str = "",
    force: bool = False,
    fencing_guard: Optional[Callable[[], Any]] = None,
    fencing_generation: Optional[int] = None,
    plot_namespace: Optional[Any] = None,
    require_complete_scope: bool = False,
) -> Dict[str, Any]:
    """Re-run downstream layers around one completed ASMAE snapshot.

    The full spatial ASMAE engine is not run again: the reintegration input is
    forced to ``quick_visual`` and consumes the just-published immutable
    snapshot.  Acquisition/L1/L2/L10 are rebuilt so the map and status panels
    share one identity rather than waiting for the next user request.
    """
    result = dict(asmae_result or {})
    if "result" in result and isinstance(result["result"], dict):
        inner = dict(result["result"])
        for k, v in result.items():
            if k != "result" and k not in inner:
                inner[k] = v
        result = inner

    # Scientific completion is bound to the crop/phenology evidence heads that
    # were frozen into the durable job.  Carry those identities through every
    # publication artifact; downstream reintegration must never silently swap
    # them for content-equivalent events created by a later orchestrator run.
    result.setdefault(
        "crop_worldline_event_id",
        context.get("crop_worldline_event_id"),
    )
    result.setdefault(
        "phenology_worldline_event_id",
        context.get("phenology_worldline_event_id"),
    )
    snapshot_id = str(result.get("snapshot_id", "") or "")
    if not snapshot_id:
        raise ValueError("completed ASMAE result has no snapshot_id")
    reintegration = _mapping(context.get("orchestrator_reintegration"))
    if reintegration.get("contract_version") != REINTEGRATION_CONTRACT_VERSION:
        raise ValueError("orchestrator reintegration contract is unavailable")
    raw_input = _mapping(reintegration.get("input"))
    required = {
        "plot_id",
        "geometry_hash",
        "date_range",
        "crop_config",
        "operational_context",
        "policy_snapshot",
    }
    missing = sorted(required - set(raw_input))
    if missing:
        raise ValueError(
            "orchestrator reintegration input is incomplete: "
            + ",".join(missing)
        )
    if str(raw_input.get("plot_id")) != str(result.get("plot_id")):
        raise ValueError("reintegration plot identity mismatch")
    resolved_geometry_hash = str(raw_input.get("geometry_hash") or "").strip()
    if resolved_geometry_hash != str(context.get("geometry_hash") or "").strip():
        raise ValueError("reintegration geometry identity mismatch")

    from services.agribrain.common.plot_namespace import (
        DomainScopeKey,
        PlotNamespace,
        _coerce_namespace,
        is_placeholder_identifier,
        resolve_and_validate_fencing_generation,
        validate_strict_scope_identifier,
    )
    raw_namespace = raw_input.get("plot_namespace")
    resolved_plot_namespace = _coerce_namespace(
        raw_namespace if isinstance(raw_namespace, (PlotNamespace, Mapping)) else str(raw_input.get("plot_id") or ""),
        tenant_id=str(raw_input.get("tenant_id") or context.get("tenant_id") or ""),
        farm_id=str(raw_input.get("farm_id") or context.get("farm_id") or ""),
        strict=require_complete_scope,
    )
    durable_namespace = _coerce_namespace(
        context.get("plot_namespace")
        if isinstance(context.get("plot_namespace"), (PlotNamespace, Mapping))
        else str(context.get("plot_id") or result.get("plot_id") or ""),
        tenant_id=str(context.get("tenant_id") or ""),
        farm_id=str(context.get("farm_id") or ""),
        strict=require_complete_scope,
    )
    if resolved_plot_namespace != durable_namespace:
        raise ValueError("reintegration durable namespace mismatch")
    if plot_namespace is not None:
        supplied_namespace = _coerce_namespace(plot_namespace, strict=require_complete_scope)
        if supplied_namespace != resolved_plot_namespace:
            raise ValueError("reintegration supplied plot_namespace mismatch")
    if resolved_plot_namespace.plot_id != str(result.get("plot_id") or ""):
        raise ValueError("reintegration result namespace mismatch")
    plot_namespace = resolved_plot_namespace
    worldline_namespace = _canonical_worldline_namespace(
        context, plot_namespace
    )

    if require_complete_scope:
        geom_low = resolved_geometry_hash.lower()
        geom_unprefixed = geom_low[7:] if geom_low.startswith("sha256:") else geom_low
        if (
            is_placeholder_identifier(resolved_geometry_hash)
            or geom_low in {"default", "default_geom", "f750290c", "g1", "e1"}
            or geom_unprefixed in {"default", "default_geom", "f750290c", "g1", "e1"}
        ):
            raise ValueError(
                f"invalid_or_placeholder_scope_geometry_hash:{resolved_geometry_hash!r}"
            )
        validate_strict_scope_identifier(
            resolved_geometry_hash, field_name="geometry_hash"
        )
        DomainScopeKey(
            tenant_id=plot_namespace.tenant_id,
            farm_id=plot_namespace.farm_id,
            plot_id=plot_namespace.plot_id,
            geometry_hash=resolved_geometry_hash,
            namespace=worldline_namespace,
        )

    from .plot_snapshot_store import _publication_scope_hash
    expected_scope_hash = _publication_scope_hash(
        plot_namespace,
        resolved_geometry_hash,
        worldline_namespace=worldline_namespace,
    )

    eff_fencing_guard = (
        fencing_guard if fencing_guard is not None else context.get("fencing_guard")
    )
    eff_fencing_generation = (
        fencing_generation
        if fencing_generation is not None
        else context.get("fencing_generation")
    )
    if eff_fencing_guard is not None or eff_fencing_generation is not None:
        resolve_and_validate_fencing_generation(
            fencing_guard=eff_fencing_guard,
            fencing_generation=eff_fencing_generation,
            require_generation=False,
            expected_scope_hash=expected_scope_hash,
        )

    # A worker may crash after atomically publishing node/publication/receipt
    # but before committing the final worldline edge or terminal job record.
    # Reuse that exact validated publication on retry. Re-running downstream
    # layers would create new run IDs and collide with the immutable job-bound
    # frontend publication even though the scientific snapshot is identical.
    from .plot_snapshot_store import load_latest_plot_snapshot

    existing_head = load_latest_plot_snapshot(
        plot_namespace, str(raw_input.get("geometry_hash") or "")
    )
    if not force and existing_head and _is_reusable_publication(
        existing_head,
        snapshot_id=snapshot_id,
        job_id=job_id,
        manifest_hash=manifest_hash,
    ):
        lineage = _published_run_lineage(
            _mapping(existing_head.get("frontend_payload"))
        )
        event = _commit_canonical_snapshot_event(
            result=result,
            plot_namespace=plot_namespace,
            geometry_hash=str(raw_input.get("geometry_hash") or ""),
            worldline_namespace=worldline_namespace,
            head=existing_head,
            job_id=job_id,
            manifest_hash=manifest_hash,
            parent_event_id=parent_event_id,
            run_lineage=lineage,
            fencing_guard=eff_fencing_guard,
            fencing_generation=eff_fencing_generation,
            require_complete_scope=require_complete_scope,
        )
        return {
            "status": "completed",
            "snapshot_id": snapshot_id,
            "snapshot_ref": existing_head.get("node_ref")
            or existing_head.get("snapshot_ref"),
            "publication_receipt_ref": existing_head.get(
                "publication_receipt_ref"
            ),
            "publication_receipt_hash": existing_head.get(
                "publication_receipt_hash"
            ),
            "worldline_event_id": event.get("event_id"),
            "orchestrator_run_id": lineage.get("orchestrator_run_id"),
            "layer_run_ids": dict(lineage.get("layer_run_ids") or {}),
            "publication_reused": True,
            "crop_worldline_event_id": result.get(
                "crop_worldline_event_id"
            ),
            "phenology_worldline_event_id": result.get(
                "phenology_worldline_event_id"
            ),
        }

    try:
        from orchestrator_v2.intents import Intent
        from orchestrator_v2.runner import run_orchestrator
        from orchestrator_v2.schema import OrchestratorInput
    except ModuleNotFoundError:
        from services.agribrain.orchestrator_v2.intents import Intent
        from services.agribrain.orchestrator_v2.runner import run_orchestrator
        from services.agribrain.orchestrator_v2.schema import OrchestratorInput

    operational = _mapping(raw_input.get("operational_context"))
    operational.update(
        {
            "asmae_mode": "quick_visual",
            "force_asmae_refresh": False,
            "asmae_worker_reintegration": True,
            "disable_crop_refinement_reschedule": True,
            "expected_asmae_snapshot_id": snapshot_id,
            "asmae_replay_crop_posterior": dict(
                context.get("crop_posterior") or {}
            ),
            "asmae_replay_crop_posterior_lineage": str(
                context.get("crop_posterior_lineage") or ""
            ),
            "asmae_replay_crop_lineage_id": str(
                context.get("crop_lineage_id") or ""
            ),
            "asmae_replay_crop_worldline_event_id": str(
                context.get("crop_worldline_event_id") or ""
            ),
            "asmae_replay_phenology_posterior": dict(
                context.get("phenology_posterior") or {}
            ),
            "asmae_replay_phenology_posterior_hash": str(
                context.get("phenology_posterior_hash") or ""
            ),
            "asmae_replay_phenology_worldline_event_id": str(
                context.get("phenology_worldline_event_id") or ""
            ),
            "asmae_replay_crop_evidence_ledger": dict(
                context.get("crop_evidence_ledger") or {}
            ),
            "asmae_replay_crop_evidence_ledger_hash": str(
                context.get("crop_evidence_ledger_hash") or ""
            ),
            "asmae_replay_crop_influence_manifest": dict(
                context.get("crop_influence_manifest") or {}
            ),
            "asmae_replay_crop_influence_manifest_hash": str(
                context.get("crop_influence_manifest_hash") or ""
            ),
            "asmae_replay_pre_asmae_layer2a_context": {
                key: context.get(key)
                for key in (
                    "pre_asmae_layer2a_status",
                    "pre_asmae_layer2a_reason",
                    "pre_asmae_layer2a_input_receipt",
                    "pre_asmae_layer2a_input_receipt_hash",
                    "phenology_posterior",
                    "phenology_posterior_hash",
                    "crop_season_evidence_receipt",
                    "crop_season_evidence_receipt_hash",
                    "crop_active_acquisition_plan",
                    "crop_active_acquisition_plan_hash",
                    "layer2a_run_id",
                )
                if context.get(key) is not None
            },
            # Rebuild the policy the user actually queued with the scientific
            # job. The captured orchestrator input may predate the source
            # policy switch (for example, an initial satellite fallback).
            # When ASMAE completes, publication promotes to asmae_diagnostic
            # unless the user explicitly requested hybrid.
            "source_policy": (
                "hybrid"
                if str(context.get("source_policy") or operational.get("source_policy") or "").lower() == "hybrid"
                else "asmae_diagnostic"
            ),
        }
    )
    # The completed worker must be re-integrated against the exact admitted
    # temporal evidence it executed.  A fresh gateway request may be unavailable
    # or may have advanced in time; neither is allowed to erase or replace the
    # frozen weather forcings behind this snapshot.
    replay_timeseries = [
        dict(row) for row in (context.get("plot_timeseries") or [])
        if isinstance(row, Mapping)
    ]
    if replay_timeseries:
        operational["asmae_replay_plot_timeseries"] = replay_timeseries
        operational["asmae_replay_capability_plan_hash"] = str(
            context.get("capability_plan_hash") or ""
        )
    field_geometry = _mapping(
        raw_input.get("field_geometry") or context.get("field_geometry")
    )
    raw_poly = raw_input.get("polygon_geojson") or context.get("polygon_geojson")
    if isinstance(raw_poly, dict):
        polygon_geojson = dict(raw_poly)
    elif isinstance(raw_poly, (list, tuple)):
        polygon_geojson = list(raw_poly)
    else:
        polygon_geojson = None

    if not polygon_geojson and not field_geometry:
        try:
            from app.mongo_client import get_db
            from bson import ObjectId
            db = get_db()
            pid = str(raw_input.get("plot_id") or result.get("plot_id") or "")
            if pid:
                plot_rec = db["Plot"].find_one({"_id": ObjectId(pid)})
                if plot_rec and plot_rec.get("geoJson"):
                    polygon_geojson = dict(plot_rec["geoJson"])
                    field_geometry = polygon_geojson
        except Exception:
            pass
    geom_target = polygon_geojson or field_geometry
    if geom_target:
        cand = geom_target
        if isinstance(cand, dict):
            if cand.get("type") == "Feature":
                cand = cand.get("geometry") or {}
            if cand.get("type") in ("Polygon", "MultiPolygon") and cand.get("coordinates"):
                cand = cand.get("coordinates")
        while isinstance(cand, (list, tuple)) and cand and isinstance(cand[0], (list, tuple)) and len(cand[0]) > 0 and isinstance(cand[0][0], (list, tuple)):
            cand = cand[0]
        if isinstance(cand, (list, tuple)) and len(cand) >= 3:
            try:
                ring = [(float(pt[0]), float(pt[1])) for pt in cand]
                operational["polygon_coords"] = ring
                operational["lng"] = sum(p[0] for p in ring) / len(ring)
                operational["lat"] = sum(p[1] for p in ring) / len(ring)
            except Exception:
                pass
    if context.get("raster_composites"):
        operational["raster_composites"] = context["raster_composites"]
    if (
        result.get("visual_allowed") is True
        and bool(result.get("raster_maps"))
        and not field_geometry
        and not polygon_geojson
    ):
        raise ValueError(
            "reintegration frozen field geometry is unavailable"
        )
    orchestrator_input = OrchestratorInput(
        plot_namespace=plot_namespace,
        geometry_hash=str(raw_input.get("geometry_hash") or ""),
        date_range=_mapping(raw_input.get("date_range")),
        crop_config=_mapping(raw_input.get("crop_config")),
        operational_context=operational,
        policy_snapshot=_mapping(raw_input.get("policy_snapshot")),
        field_geometry=field_geometry or None,
        polygon_geojson=polygon_geojson or None,
        evidence_set_hash=str(raw_input.get("evidence_set_hash") or "") or None,
        worldline_head_hash=str(raw_input.get("worldline_head_hash") or "") or None,
        scene_manifest_hash=str(raw_input.get("scene_manifest_hash") or "") or None,
        crop_cycle_context=raw_input.get("crop_cycle_context"),
    )
    artifact = run_orchestrator(
        orchestrator_input,
        intent=Intent.UNKNOWN,
        skip_l9=True,
    )
    if not getattr(artifact, "layer_1", None):
        raise ValueError("downstream reintegration produced no Layer 1")
    if not getattr(artifact, "layer_2", None):
        raise ValueError("downstream reintegration produced no Layer 2")
    if not getattr(artifact, "layer_10", None):
        raise ValueError("downstream reintegration produced no Layer 10")
    embedded_asmae = _asmae_from_artifact(artifact)
    embedded_snapshot_id = str(
        embedded_asmae.get("snapshot_id")
        or embedded_asmae.get("intelligence_snapshot_id")
        or ""
    )
    if embedded_snapshot_id != snapshot_id:
        raise ValueError(
            "downstream layers did not consume the completed ASMAE snapshot"
        )
    layer2_output = getattr(artifact.layer_2, "output", None)
    layer2_provenance = _mapping(
        getattr(layer2_output, "provenance", None)
    )
    expected_crop_lineage = str(
        result.get("crop_posterior_lineage")
        or context.get("crop_posterior_lineage")
        or ""
    )
    if not result.get("crop_posterior_lineage") and expected_crop_lineage:
        result["crop_posterior_lineage"] = expected_crop_lineage
    if not result.get("crop_worldline_event_id") and context.get("crop_worldline_event_id"):
        result["crop_worldline_event_id"] = context.get("crop_worldline_event_id")
    if not result.get("phenology_worldline_event_id") and context.get("phenology_worldline_event_id"):
        result["phenology_worldline_event_id"] = context.get("phenology_worldline_event_id")

    if (
        not expected_crop_lineage
        or str(layer2_provenance.get("crop_posterior_lineage") or "")
        != expected_crop_lineage
    ):
        raise ValueError(
            "downstream Layer 2 did not preserve frozen crop lineage"
        )

    from orchestrator_v2.run_entrypoint import (
        _attach_snapshot_identity,
        _serialize_l10_output,
    )
    from orchestrator_v2.run_schema import artifact_to_run

    layer10_output = getattr(artifact.layer_10, "output", None)
    layer10_payload = (
        _serialize_l10_output(layer10_output) if layer10_output else {}
    )
    frontend = artifact_to_run(
        artifact,
        surfaces=list(layer10_payload.get("surfaces") or []),
        layer10_detail=layer10_payload,
    )
    canonical_layer10_payload = frontend.pop("layer10", {})
    # Preserve the complete render-authority contract that the surface route
    # exposes, including state/spatial availability as distinct dimensions.
    # Only overlay the authorization-aware copy returned by artifact_to_run;
    # the raw component payload may contain shadow action-shaped content.
    for key, value in canonical_layer10_payload.items():
        if key not in {"surfaces"}:
            frontend[key] = value
    frontend = _attach_snapshot_identity(
        frontend, orchestrator_input, artifact
    )
    if frontend.get("intelligence_snapshot_id") != snapshot_id:
        raise ValueError("frontend snapshot identity was not propagated")

    # Gate IR-01 / IR-04: only a complete posterior with its actual
    # uncertainty may produce numerical authority. Never synthesize sigma=0
    # or borrow uncertainty from an unrelated representation/source.
    supplied = (
        result.get("asmae_posterior_numerical_record")
        or (embedded_asmae.get("asmae_posterior_numerical_record") if isinstance(embedded_asmae, dict) else None)
        or (context.get("asmae_posterior_numerical_record") if isinstance(context, dict) else None)
    )
    supplied_digest = (
        result.get("asmae_numerical_digest")
        or (embedded_asmae.get("asmae_numerical_digest") if isinstance(embedded_asmae, dict) else None)
    )
    num_rec = None
    vec_hash = None
    pairs = []
    if isinstance(supplied, dict):
        pairs.append((supplied.get("states"), supplied.get("sigmas"), supplied.get("numerical_vector_hash")))
    elif supplied is None:
        pairs.extend((
            (result.get("state_means") or result.get("states"),
             result.get("sigmas"), None),
            ((embedded_asmae.get("state_means") or embedded_asmae.get("states"))
             if isinstance(embedded_asmae, dict) else None,
             embedded_asmae.get("sigmas")
             if isinstance(embedded_asmae, dict) else None, None),
        ))
    for state_means, sigmas, asserted_hash in pairs:
        if not _complete_uncertainty_for_states(state_means, sigmas):
            continue
        try:
            try:
                from services.agribrain.layer1_fusion.truth_bridge import compute_asmae_vector_numerical_hash
            except ImportError:
                from layer1_fusion.truth_bridge import compute_asmae_vector_numerical_hash
            computed_hash = compute_asmae_vector_numerical_hash(state_means, sigmas)
        except (ValueError, TypeError, OverflowError):
            continue
        # A supplied hash disagreement is evidence of corruption, not a reason
        # to silently compute a replacement authoritative record.
        if (asserted_hash and asserted_hash != computed_hash) or (
            supplied_digest and supplied_digest != computed_hash
        ):
            break
        vec_hash = computed_hash
        num_rec = {
            "states": state_means,
            "sigmas": sigmas,
            "numerical_vector_hash": computed_hash,
        }
        break

    if num_rec is not None:
        result["asmae_posterior_numerical_record"] = num_rec
        result["asmae_numerical_digest"] = vec_hash
        result["claims_numerical_authority"] = True
        frontend["asmae_posterior_numerical_record"] = num_rec
        frontend["claims_numerical_authority"] = True
        if not isinstance(frontend.get("asmae_proof"), dict):
            frontend["asmae_proof"] = {}
        frontend["asmae_proof"]["numerical_vector_hash"] = vec_hash
        frontend["asmae_proof"].setdefault("proof_id", f"proof-{snapshot_id}")
        frontend["asmae_proof"].setdefault("status", "valid")
    else:
        # Preserve diagnostic means if present, but do not claim numerical
        # authority or serialize a fake exact posterior uncertainty vector.
        result.pop("asmae_posterior_numerical_record", None)
        result.pop("asmae_numerical_digest", None)
        result["claims_numerical_authority"] = False
        frontend.pop("asmae_posterior_numerical_record", None)
        frontend["claims_numerical_authority"] = False
        proof = frontend.get("asmae_proof")
        if isinstance(proof, dict):
            proof.pop("numerical_vector_hash", None)

    frontend["worker_reintegration"] = {
        "contract_version": REINTEGRATION_CONTRACT_VERSION,
        "job_id": job_id,
        "manifest_hash": manifest_hash,
        "status": "completed",
    }
    scientific_lineage = {
        "crop_posterior_lineage": expected_crop_lineage,
        "crop_worldline_event_id": result.get(
            "crop_worldline_event_id"
        ),
        "phenology_worldline_event_id": result.get(
            "phenology_worldline_event_id"
        ),
        "replay_mode": "exact_frozen_worldline_events",
    }
    if vec_hash:
        scientific_lineage["asmae_posterior_vector_hash"] = vec_hash
    frontend["scientific_evidence_lineage"] = scientific_lineage
    if isinstance(frontend.get("surfaces"), list):
        seen_sids = set()
        deduped_surfs = []
        for s in frontend["surfaces"]:
            sid = str(s.get("surface_id") or "").strip() if isinstance(s, dict) else str(getattr(s, "surface_id", "") or "").strip()
            if sid and sid not in seen_sids:
                deduped_surfs.append(s)
                seen_sids.add(sid)
        frontend["surfaces"] = deduped_surfs

    _mark_completed_publication(frontend, job_id)

    from .job_manifest import JOB_RUNNER_CONTRACT_VERSION
    from .plot_snapshot_store import publish_canonical_plot_snapshot

    head = publish_canonical_plot_snapshot(
        namespace=plot_namespace,
        plot_id=plot_namespace.plot_id,
        tenant_id=plot_namespace.tenant_id,
        farm_id=plot_namespace.farm_id,
        geometry_hash=orchestrator_input.geometry_hash,
        snapshot_id=snapshot_id,
        asmae_result=result,
        frontend_payload=frontend,
        job_id=job_id,
        manifest_hash=manifest_hash,
        execution_identity={
            "worker_contract_version": JOB_RUNNER_CONTRACT_VERSION,
            "capability_contract_version": str(
                context.get("evidence_capability_contract_version") or ""
            ),
            "capability_plan_hash": str(context.get("capability_plan_hash") or ""),
            "crop_cycle_id": (
                (orchestrator_input.crop_config.get("crop_cycle_id") if isinstance(getattr(orchestrator_input, "crop_config", None), dict) else None)
                or (orchestrator_input.operational_context.get("crop_cycle_id") if isinstance(getattr(orchestrator_input, "operational_context", None), dict) else None)
                or getattr(orchestrator_input, "crop_cycle_id", None)
            ),
        },
        allow_overwrite=False,
        worldline_namespace=worldline_namespace,
        fencing_guard=eff_fencing_guard,
        fencing_generation=eff_fencing_generation,
        require_complete_scope=require_complete_scope,
    )
    run_lineage = {
        "orchestrator_run_id": artifact.meta.orchestrator_run_id,
        "orchestrator_artifact_hash": artifact.meta.artifact_hash,
        "layer_run_ids": dict(artifact.lineage_map or {}),
        "crop_worldline_event_id": result.get("crop_worldline_event_id"),
        "phenology_worldline_event_id": result.get(
            "phenology_worldline_event_id"
        ),
    }
    event = _commit_canonical_snapshot_event(
        result=result,
        plot_namespace=plot_namespace,
        geometry_hash=orchestrator_input.geometry_hash,
        worldline_namespace=worldline_namespace,
        head=head,
        job_id=job_id,
        manifest_hash=manifest_hash,
        parent_event_id=parent_event_id,
        run_lineage=run_lineage,
        fencing_guard=eff_fencing_guard,
        fencing_generation=eff_fencing_generation,
        require_complete_scope=require_complete_scope,
    )
    return {
        "status": "completed",
        "snapshot_id": snapshot_id,
        "snapshot_ref": head.get("node_ref"),
        "publication_receipt_ref": head.get("publication_receipt_ref"),
        "publication_receipt_hash": head.get("publication_receipt_hash"),
        "worldline_event_id": event.get("event_id"),
        "orchestrator_run_id": artifact.meta.orchestrator_run_id,
        "layer_run_ids": dict(artifact.lineage_map or {}),
        "crop_worldline_event_id": result.get(
            "crop_worldline_event_id"
        ),
        "phenology_worldline_event_id": result.get(
            "phenology_worldline_event_id"
        ),
    }

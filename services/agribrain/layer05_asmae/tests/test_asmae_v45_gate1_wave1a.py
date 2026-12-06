"""V45-Gate1-Wave1A Comprehensive Unit & Adversarial Qualification Tests.

Covers:
  (a) CanonicalWorldlineService cross-geometry isolation (geomA gen=10 does not
      block geomB gen=1), cross-farm isolation, inside-lock fencing_guard /
      fencing_generation enforcement across commit_asmae_result / commit_event /
      commit_acquisition_plan / save_hydraulic_checkpoint, and rejection of
      conflicting guard vs explicit generation.
  (b) snapshot_store tenant/farm/geometry/knowledge_cutoff_time isolation,
      exact vs latest lookup, and fail-closed require_scoped=True.
  (c) plot_snapshot_store rejecting DIAGNOSTIC_ONLY / CONTAINED_PROPOSAL
      snapshots with illegal numerical_vector_hash / state_means
      (nodeAgreementValid=False, authorityAgreementValid=False,
      bindingValid=False) across author-time and reader-time paths.
  (d) cache.save_ht_matrix_artifact atomic write, concurrent safety, and
      corrupted existing .npz rejection/recovery.
  (e) Unified artifact_instance_hash parity and plot_state
      normalize_authority_level / scientific_content_hash preservation.
  (f) Explicit V45-Wave1A adversarial falsification cases (1)-(9):
      (1) cross-scope LeaseClaimToken rejected in canonical_worldline & plot_snapshot_store;
      (2) unscoped load_snapshot_exact rejected on scoped tenant-A node & tenant-B blocked
          in plot_snapshot_store._immutable_asmae_payload;
      (3) canonical_worldline hydrate_context & latest_eligible_payload farm/geometry
          isolation on shared namespace='default';
      (4) plot_snapshot_store DIAGNOSTIC_ONLY/CONTAINED_PROPOSAL rejection in
          resolve_publication_authority, reconcile_publication_ledger_and_head, AND
          historical load_and_validate_plot_snapshot_by_id;
      (5) load_latest_plot_snapshot valid_time validation;
      (6) cache.save_ht_matrix_artifact simulated sidecar write failure preserving valid v1;
      (7) snapshot_store contradictory tenant_id/farm_id rejection;
      (8) hydraulic checkpoint cross-farm isolation & sha256:-prefixed geometry_hash scoped_heads;
      (9) unfenced writer blocked once min_generation > 0, cache.get_asmae_cache_key scope
          isolation tests, and reintegration.py fencing + geometry_hash validation tests.
"""

from __future__ import annotations

import concurrent.futures
import copy
import enum
import hashlib
import json
import os
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import patch

import numpy as np
import pytest
from scipy import sparse as sp

from services.agribrain.common.plot_namespace import (
    DomainScopeKey,
    LeaseClaimToken,
    LeaseLostError,
    PlotNamespace,
)
from services.agribrain.layer05_asmae import (
    cache,
    plot_snapshot_store,
    plot_state,
    reintegration,
    snapshot_store,
)
from services.agribrain.layer05_asmae.schema import (
    ASMAEInput,
    ASMAEOutput,
    ResolutionDecision,
    compute_artifact_instance_hash,
)
from services.agribrain.layer10_sire.surface_contract import (
    RENDER_AUTHORIZATION_VERSION,
    SURFACES_SCHEMA_VERSION,
)
from services.agribrain.layer1_fusion.truth_bridge import (
    compute_asmae_vector_numerical_hash,
)
from services.agribrain.world_model import canonical_worldline as cw_module
from services.agribrain.world_model.canonical_worldline import (
    CanonicalWorldlineService,
    ConcurrencyConflictError,
)


# =============================================================================
# Shared Fixtures & Builders
# =============================================================================


@pytest.fixture
def worldline_svc(tmp_path: Path) -> CanonicalWorldlineService:
    return CanonicalWorldlineService(root=tmp_path / "plot_worldlines")


@pytest.fixture
def isolated_snapshot_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "asmae_snapshots"
    monkeypatch.setattr(snapshot_store, "SNAPSHOT_DIR", root)
    monkeypatch.setattr(snapshot_store, "SNAPSHOT_NODE_DIR", root / "nodes")
    return snapshot_store


@pytest.fixture
def isolated_plot_snapshot_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    plot_root = tmp_path / "plot_snapshots"
    snap_root = tmp_path / "asmae_snapshots"
    monkeypatch.setattr(plot_snapshot_store, "PLOT_SNAPSHOT_ROOT", plot_root)
    monkeypatch.setattr(snapshot_store, "SNAPSHOT_DIR", snap_root)
    monkeypatch.setattr(snapshot_store, "SNAPSHOT_NODE_DIR", snap_root / "nodes")
    plot_snapshot_store.clear_canonical_snapshot_cache()
    yield plot_snapshot_store
    plot_snapshot_store.clear_canonical_snapshot_cache()


@pytest.fixture
def isolated_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "artifacts"
    cache_dir = root / "asmae_cache"
    rasters_dir = root / "asmae_rasters"
    operators_dir = root / "asmae_operators"
    cache_dir.mkdir(parents=True, exist_ok=True)
    rasters_dir.mkdir(parents=True, exist_ok=True)
    operators_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cache, "ARTIFACTS_DIR", str(root))
    monkeypatch.setattr(cache, "CACHE_DIR", str(cache_dir))
    monkeypatch.setattr(cache, "RASTERS_DIR", str(rasters_dir))
    monkeypatch.setattr(cache, "OPERATORS_DIR", str(operators_dir))
    return root, operators_dir


def _asmae_worldline_result(
    *,
    plot_id: str = "plot-w1a-01",
    farm_id: Optional[str] = "farm-alpha",
    as_of: str = "2026-08-21T00:00:00+00:00",
    authority_level: str = "DIAGNOSTIC",
    content_hash: str = "content-hash-a",
    production_usable: bool = False,
) -> Dict[str, Any]:
    res: Dict[str, Any] = {
        "plot_id": plot_id,
        "content_hash": content_hash,
        "diagnostics": {"scientific_production_usable": production_usable},
        "plot_state_artifact": {
            "as_of": as_of,
            "authority_level": authority_level,
            "content_hash": content_hash,
        },
    }
    if farm_id is not None:
        res["farm_id"] = farm_id
    return res


def _snapshot_result(
    *,
    plot_id: str = "plot-s-01",
    tenant_id: Optional[str] = None,
    farm_id: Optional[str] = None,
    content_hash: str = "content-01",
    as_of: Optional[str] = "2026-08-10T00:00:00+00:00",
    evidence_cutoff_at: Optional[str] = None,
    valid_time: Optional[str] = None,
    knowledge_cutoff_time: Optional[str] = None,
) -> Dict[str, Any]:
    plot_state_art: Dict[str, Any] = {}
    if as_of is not None:
        plot_state_art["as_of"] = as_of
    if evidence_cutoff_at is not None:
        plot_state_art["evidence_cutoff_at"] = evidence_cutoff_at
    payload: Dict[str, Any] = {
        "plot_id": plot_id,
        "content_hash": content_hash,
        "crop_posterior_lineage": "crop-lineage-v1",
        "crop_worldline_event_id": "crop-ev-1",
        "phenology_worldline_event_id": "phen-ev-1",
        "crop_influence_manifest_hash": "manifest-hash-1",
        "crop_evidence_ledger_hash": "ledger-hash-1",
        "plot_state_artifact": plot_state_art,
        "raster_maps": {"asmae_vigor": [[0.45]]},
    }
    if tenant_id is not None:
        payload["tenant_id"] = tenant_id
    if farm_id is not None:
        payload["farm_id"] = farm_id
    if valid_time is not None:
        payload["valid_time"] = valid_time
    if knowledge_cutoff_time is not None:
        payload["knowledge_cutoff_time"] = knowledge_cutoff_time
    return payload


def _diagnostic_plot_snapshot_bundle(
    *,
    ns: PlotNamespace,
    snapshot_id: str,
    publication_authority: str = "DIAGNOSTIC_ONLY",
    manifest_hash: str = "manifest-diag-01",
    crop_cycle_id: str = "cycle-2026-diag",
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Build a valid non-certified DIAGNOSTIC_ONLY or CONTAINED_PROPOSAL bundle."""
    asmae_result: Dict[str, Any] = {
        "plot_id": ns.plot_id,
        "snapshot_id": snapshot_id,
        "content_hash": hashlib.sha256(f"diag-{snapshot_id}".encode()).hexdigest(),
        "crop_posterior_lineage": "lineage-diag-v1",
        "crop_worldline_event_id": "event-wl-crop-diag",
        "phenology_worldline_event_id": "event-wl-phen-diag",
        "crop_influence_manifest_hash": manifest_hash,
        "crop_evidence_ledger_hash": "ledger-hash-diag",
        "publication_authority": publication_authority,
        "claims_numerical_authority": False,
        "raster_maps": {},
    }
    if publication_authority == "CONTAINED_PROPOSAL":
        asmae_result["contained_proposal"] = True

    frontend: Dict[str, Any] = {
        "version": SURFACES_SCHEMA_VERSION,
        "surface_schema_version": SURFACES_SCHEMA_VERSION,
        "intelligence_snapshot_id": snapshot_id,
        "plot_id": ns.plot_id,
        "tenant_id": ns.tenant_id,
        "farm_id": ns.farm_id,
        "publication_id": f"pub-{snapshot_id}",
        "publication_run_id": f"run-{snapshot_id}",
        "run_id": f"run-{snapshot_id}",
        "pipeline_state": "terminal_layer10_published",
        "publication_status": "VALID_NORMAL",
        "publication_authority": publication_authority,
        "claims_numerical_authority": False,
        "render_authorization_version": RENDER_AUTHORIZATION_VERSION,
        "render_authorizations": {"canopy": {"authorized": True}},
        "mode_display_state": {"canopy": {"displayLevel": "diagnostic"}},
        "source_policy_display_state": {"resolved_policy": "asmae_diagnostic"},
        "core_asmae_evidence_state": {"status": "diagnostic_only"},
        "publication_surface_state": {"status": "published"},
        "asmae_proof": {
            "proof_id": f"proof-{snapshot_id}",
            "status": "diagnostic_only",
        },
        "scientific_evidence_lineage": {
            "crop_posterior_lineage": "lineage-diag-v1",
            "crop_worldline_event_id": "event-wl-crop-diag",
            "phenology_worldline_event_id": "event-wl-phen-diag",
            "replay_mode": "exact_frozen_worldline_events",
        },
        "surfaces": [
            {
                "surface_id": "surface-diag-vigor",
                "surface_type": "canopy_vigor",
                "values": [[0.51]],
                "resolution_m": 10.0,
                "content_hash": hashlib.sha256(b"diag-surf").hexdigest(),
            }
        ],
        "crop_cycle_id": crop_cycle_id,
    }
    if publication_authority == "CONTAINED_PROPOSAL":
        frontend["contained_proposal"] = True

    return asmae_result, frontend


def _reseal_plot_snapshot_on_disk(
    ns: PlotNamespace,
    snapshot_id: str,
    job_id: str,
    *,
    mutate_node: Optional[Callable[[Dict[str, Any]], None]] = None,
    mutate_publication: Optional[Callable[[Dict[str, Any]], None]] = None,
    mutate_receipt: Optional[Callable[[Dict[str, Any]], None]] = None,
    update_head: bool = True,
) -> Dict[str, str]:
    """Adversarially mutate node/publication/receipt on disk AND re-seal hashes & commits.jsonl.

    Supports both current-head snapshots, historical non-head snapshots (updating
    the ledger chain and keeping head.json pointed at the tip snapshot), and
    crash-recovery tests (``update_head=False``).
    """
    directory = plot_snapshot_store._plot_dir(ns)
    safe_job_id = hashlib.sha256(str(job_id).encode("utf-8")).hexdigest()[:32]
    node_path = directory / "nodes" / f"{snapshot_id}.json"
    pub_path = directory / "publications" / f"{safe_job_id}.json"
    rcpt_path = directory / "receipts" / f"{safe_job_id}.json"
    head_path = plot_snapshot_store._head_path(ns)
    commits_path = directory / "commits.jsonl"

    node = json.loads(node_path.read_text(encoding="utf-8"))
    pub = json.loads(pub_path.read_text(encoding="utf-8"))
    rcpt = json.loads(rcpt_path.read_text(encoding="utf-8"))
    head = json.loads(head_path.read_text(encoding="utf-8")) if head_path.exists() else None

    if mutate_node is not None:
        mutate_node(node)
    if mutate_publication is not None:
        mutate_publication(pub)
    if mutate_receipt is not None:
        mutate_receipt(rcpt)

    # Recompute node_hash
    hashable_node = {
        k: v
        for k, v in node.items()
        if not k.endswith("_ref")
        and k
        not in (
            "node_hash",
            "snapshot_age_seconds",
            "snapshot_ref",
            "publication_receipt_ref",
            "publication_receipt_hash",
            "publication_job_id",
            "frontend_publication_hash",
            "surface_inventory_hash",
            "validation",
            "historical",
        )
    }
    new_node_hash = hashlib.sha256(
        plot_snapshot_store._json_bytes(hashable_node)
    ).hexdigest()
    node["node_hash"] = new_node_hash
    node_path.write_bytes(plot_snapshot_store._json_bytes(node))

    # Recompute publication_hash bound to new_node_hash
    pub["node_hash"] = new_node_hash
    hashable_pub = {
        k: v for k, v in pub.items() if not k.endswith("_ref") and k != "publication_hash"
    }
    new_pub_hash = hashlib.sha256(
        plot_snapshot_store._json_bytes(hashable_pub)
    ).hexdigest()
    pub["publication_hash"] = new_pub_hash
    pub_path.write_bytes(plot_snapshot_store._json_bytes(pub))

    # Recompute receipt_hash bound to new_node_hash & new_pub_hash
    rcpt["node_hash"] = new_node_hash
    rcpt["frontend_publication_hash"] = new_pub_hash
    hashable_rcpt = {
        k: v for k, v in rcpt.items() if not k.endswith("_ref") and k != "receipt_hash"
    }
    new_rcpt_hash = hashlib.sha256(
        plot_snapshot_store._json_bytes(hashable_rcpt)
    ).hexdigest()
    rcpt["receipt_hash"] = new_rcpt_hash
    rcpt_path.write_bytes(plot_snapshot_store._json_bytes(rcpt))

    # Re-seal commits.jsonl chain
    records = [
        json.loads(line)
        for line in commits_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    prev_hash = "0" * 64
    new_lines: List[str] = []
    target_commit_hash = ""
    for rec in records:
        rec["parent_commit_hash"] = prev_hash
        if rec.get("snapshot_id") == snapshot_id and rec.get("publication_job_id") == str(job_id):
            rec["node_hash"] = new_node_hash
            rec["frontend_publication_hash"] = new_pub_hash
            rec["publication_receipt_hash"] = new_rcpt_hash
        rec_no_hash = {k: v for k, v in rec.items() if k != "commit_hash"}
        rec["commit_hash"] = hashlib.sha256(
            plot_snapshot_store._json_bytes(rec_no_hash)
        ).hexdigest()
        prev_hash = rec["commit_hash"]
        if rec.get("snapshot_id") == snapshot_id:
            target_commit_hash = rec["commit_hash"]
        new_lines.append(json.dumps(rec, separators=(",", ":")))
    commits_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    tip_commit_hash = prev_hash if records else ""

    # Re-seal head.json when requested
    if update_head and isinstance(head, dict):
        if head.get("snapshot_id") == snapshot_id:
            head["node_hash"] = new_node_hash
            head["frontend_publication_hash"] = new_pub_hash
            head["publication_receipt_hash"] = new_rcpt_hash
            if target_commit_hash:
                head["commit_hash"] = target_commit_hash
        elif tip_commit_hash:
            # Historical snapshot resealed: keep head pointed at tip snapshot with updated chain hash
            head["commit_hash"] = tip_commit_hash
        head_path.write_bytes(plot_snapshot_store._json_bytes(head))
    plot_snapshot_store.clear_canonical_snapshot_cache()
    return {
        "node_hash": new_node_hash,
        "publication_hash": new_pub_hash,
        "receipt_hash": new_rcpt_hash,
        "target_commit_hash": target_commit_hash,
        "tip_commit_hash": tip_commit_hash,
    }


# =============================================================================
# (a) CanonicalWorldlineService: Cross-Geometry, Cross-Farm, Inside-Lock Fencing
# =============================================================================


class TestCanonicalWorldlineIsolationAndFencing:
    """(a) Worldline scope isolation and inside-lock fencing enforcement."""

    def test_cross_geometry_isolation_geomA_gen10_does_not_block_geomB_gen1(
        self, worldline_svc: CanonicalWorldlineService
    ) -> None:
        tenant = "tenant-iso"
        farm = "farm-iso-a"
        plot = "plot-iso-1"
        geom_a = "geom-alpha-aaaa1111"
        geom_b = "geom-beta-bbbb2222"

        # Commit on geomA at fencing_generation=10 across commit_event
        ev_a = worldline_svc.commit_event(
            plot_id=plot,
            event_type="CURRENT_POSTERIOR_DIAGNOSTIC",
            payload={"geom": "A", "v": 10},
            geometry_hash=geom_a,
            effective_at="2026-08-20T00:00:00+00:00",
            observation_or_valid_time="2026-08-20T00:00:00+00:00",
            authority="DIAGNOSTIC",
            tenant_id=tenant,
            farm_id=farm,
            namespace=farm,
            fencing_generation=10,
        )
        assert ev_a["geometry_hash"] == geom_a

        # Stale generation on geomA MUST be rejected
        with pytest.raises(LeaseLostError, match="stale_fencing_generation_blocked"):
            worldline_svc.commit_event(
                plot_id=plot,
                event_type="CURRENT_POSTERIOR_DIAGNOSTIC",
                payload={"geom": "A", "v": 9},
                geometry_hash=geom_a,
                effective_at="2026-08-20T01:00:00+00:00",
                observation_or_valid_time="2026-08-20T01:00:00+00:00",
                authority="DIAGNOSTIC",
                tenant_id=tenant,
                farm_id=farm,
                namespace=farm,
                fencing_generation=9,
            )

        # sha256:-prefixed geomA maps to same canonical geometry key and is also fenced at 10
        with pytest.raises(LeaseLostError, match="stale_fencing_generation_blocked"):
            worldline_svc.commit_event(
                plot_id=plot,
                event_type="CURRENT_POSTERIOR_DIAGNOSTIC",
                payload={"geom": "A-prefixed", "v": 9},
                geometry_hash=f"sha256:{geom_a}",
                effective_at="2026-08-20T02:00:00+00:00",
                observation_or_valid_time="2026-08-20T02:00:00+00:00",
                authority="DIAGNOSTIC",
                tenant_id=tenant,
                farm_id=farm,
                namespace=farm,
                fencing_generation=9,
            )

        # geomB at gen=1 MUST NOT be blocked by geomA gen=10 across ALL 4 write methods
        ev_b = worldline_svc.commit_event(
            plot_id=plot,
            event_type="CURRENT_POSTERIOR_DIAGNOSTIC",
            payload={"geom": "B", "v": 1},
            geometry_hash=geom_b,
            effective_at="2026-08-20T00:00:00+00:00",
            observation_or_valid_time="2026-08-20T00:00:00+00:00",
            authority="DIAGNOSTIC",
            tenant_id=tenant,
            farm_id=farm,
            namespace=farm,
            fencing_generation=1,
        )
        assert ev_b["geometry_hash"] == geom_b

        res_b = worldline_svc.commit_asmae_result(
            _asmae_worldline_result(plot_id=plot, farm_id=farm, content_hash="c-b-1"),
            geometry_hash=geom_b,
            tenant_id=tenant,
            farm_id=farm,
            namespace=farm,
            fencing_generation=1,
        )
        assert res_b["geometry_hash"] == geom_b

        plan_b = worldline_svc.commit_acquisition_plan(
            plot_id=plot,
            geometry_hash=geom_b,
            reason="need_s2_geom_b",
            tenant_id=tenant,
            farm_id=farm,
            namespace=farm,
            fencing_generation=1,
        )
        assert plan_b["event_type"] == "ARCHIVE_ACQUISITION_PLAN"

        cp_b = worldline_svc.save_hydraulic_checkpoint(
            plot_id=plot,
            checkpoint_id="cp-geom-b-1",
            checkpoint_payload={"soil_moisture": 0.31},
            tenant_id=tenant,
            farm_id=farm,
            namespace=farm,
            cycle_id="cycle-2026",
            geometry_hash=geom_b,
            fencing_generation=1,
        )
        assert cp_b["checkpoint_id"] == "cp-geom-b-1"

        # Scoped latest_payload must stay isolated per geometry
        latest_a = worldline_svc.latest_payload(
            plot,
            "CURRENT_POSTERIOR_DIAGNOSTIC",
            tenant_id=tenant,
            namespace=farm,
            farm_id=farm,
            geometry_hash=geom_a,
        )
        latest_b = worldline_svc.latest_payload(
            plot,
            "CURRENT_POSTERIOR_DIAGNOSTIC",
            tenant_id=tenant,
            namespace=farm,
            farm_id=farm,
            geometry_hash=geom_b,
        )
        assert latest_a.get("geom") == "A"
        assert latest_b.get("output_content_hash") == "c-b-1"

    def test_cross_farm_isolation_even_on_shared_default_namespace(
        self, worldline_svc: CanonicalWorldlineService
    ) -> None:
        tenant = "tenant-xfarm"
        plot = "plot-shared-id"
        geom = "geom-shared-9999"
        farm_a = "farm-alpha-01"
        farm_b = "farm-beta-02"

        # Farm A commits at gen=10 on namespace="default"
        ev_a = worldline_svc.commit_event(
            plot_id=plot,
            event_type="CROP_POSTERIOR",
            payload={"crop": "wheat", "score": 0.91},
            geometry_hash=geom,
            effective_at="2026-08-21T00:00:00+00:00",
            observation_or_valid_time="2026-08-21T00:00:00+00:00",
            authority="DIAGNOSTIC",
            tenant_id=tenant,
            farm_id=farm_a,
            namespace="default",
            fencing_generation=10,
        )

        # Stale gen=5 on farm_a is rejected
        with pytest.raises(LeaseLostError, match="stale_fencing_generation_blocked"):
            worldline_svc.commit_event(
                plot_id=plot,
                event_type="CROP_POSTERIOR",
                payload={"crop": "wheat", "score": 0.50},
                geometry_hash=geom,
                effective_at="2026-08-21T01:00:00+00:00",
                observation_or_valid_time="2026-08-21T01:00:00+00:00",
                authority="DIAGNOSTIC",
                tenant_id=tenant,
                farm_id=farm_a,
                namespace="default",
                fencing_generation=5,
            )

        # Farm B with identical payload/timestamp/geometry at gen=1 MUST succeed
        # and MUST receive a distinct event_id (no cross-farm collision)
        ev_b = worldline_svc.commit_event(
            plot_id=plot,
            event_type="CROP_POSTERIOR",
            payload={"crop": "wheat", "score": 0.91},
            geometry_hash=geom,
            effective_at="2026-08-21T00:00:00+00:00",
            observation_or_valid_time="2026-08-21T00:00:00+00:00",
            authority="DIAGNOSTIC",
            tenant_id=tenant,
            farm_id=farm_b,
            namespace="default",
            fencing_generation=1,
        )
        assert ev_b["event_id"] != ev_a["event_id"]
        assert ev_a["farm_id"] == farm_a
        assert ev_b["farm_id"] == farm_b

        # Update farm B with a different crop and verify latest_payload + select_eligible_events isolation
        worldline_svc.commit_event(
            plot_id=plot,
            event_type="CROP_POSTERIOR",
            payload={"crop": "citrus", "score": 0.88},
            geometry_hash=geom,
            effective_at="2026-08-22T00:00:00+00:00",
            observation_or_valid_time="2026-08-22T00:00:00+00:00",
            authority="DIAGNOSTIC",
            tenant_id=tenant,
            farm_id=farm_b,
            namespace="default",
            fencing_generation=2,
        )
        latest_a = worldline_svc.latest_payload(
            plot, "CROP_POSTERIOR", tenant_id=tenant, namespace="default", farm_id=farm_a, geometry_hash=geom
        )
        latest_b = worldline_svc.latest_payload(
            plot, "CROP_POSTERIOR", tenant_id=tenant, namespace="default", farm_id=farm_b, geometry_hash=geom
        )
        assert latest_a["crop"] == "wheat"
        assert latest_b["crop"] == "citrus"

        eligible_a = worldline_svc.select_eligible_events(
            plot,
            "CROP_POSTERIOR",
            valid_time_T="2026-08-30T00:00:00+00:00",
            knowledge_cutoff_K="2099-01-01T00:00:00+00:00",
            tenant_id=tenant,
            namespace="default",
            farm_id=farm_a,
            geometry_hash=geom,
        )
        eligible_b = worldline_svc.select_eligible_events(
            plot,
            "CROP_POSTERIOR",
            valid_time_T="2026-08-30T00:00:00+00:00",
            knowledge_cutoff_K="2099-01-01T00:00:00+00:00",
            tenant_id=tenant,
            namespace="default",
            farm_id=farm_b,
            geometry_hash=geom,
        )
        assert len(eligible_a) == 1 and eligible_a[0]["farm_id"] == farm_a
        assert len(eligible_b) == 2 and all(e["farm_id"] == farm_b for e in eligible_b)

        # Hydraulic checkpoints are also isolated across farms on shared namespace="default"
        worldline_svc.save_hydraulic_checkpoint(
            plot_id=plot,
            checkpoint_id="cp-farm-a",
            checkpoint_payload={"rzm": 0.25},
            tenant_id=tenant,
            farm_id=farm_a,
            namespace="default",
            cycle_id="cycle-2026",
            geometry_hash=geom,
            fencing_generation=10,
        )
        worldline_svc.save_hydraulic_checkpoint(
            plot_id=plot,
            checkpoint_id="cp-farm-b",
            checkpoint_payload={"rzm": 0.44},
            tenant_id=tenant,
            farm_id=farm_b,
            namespace="default",
            cycle_id="cycle-2026",
            geometry_hash=geom,
            fencing_generation=2,
        )
        loaded_cp_a = worldline_svc.load_latest_hydraulic_checkpoint(
            plot, tenant_id=tenant, namespace="default", farm_id=farm_a, cycle_id="cycle-2026", geometry_hash=geom
        )
        loaded_cp_b = worldline_svc.load_latest_hydraulic_checkpoint(
            plot, tenant_id=tenant, namespace="default", farm_id=farm_b, cycle_id="cycle-2026", geometry_hash=geom
        )
        assert loaded_cp_a is not None and loaded_cp_a["payload"]["rzm"] == pytest.approx(0.25)
        assert loaded_cp_b is not None and loaded_cp_b["payload"]["rzm"] == pytest.approx(0.44)

    @pytest.mark.parametrize(
        "method_name",
        [
            "commit_event",
            "commit_asmae_result",
            "commit_acquisition_plan",
            "save_hydraulic_checkpoint",
        ],
    )
    def test_inside_lock_fencing_guard_and_generation_across_all_write_methods(
        self,
        worldline_svc: CanonicalWorldlineService,
        method_name: str,
    ) -> None:
        tenant = "tenant-lock"
        farm = "farm-lock"
        plot = f"plot-{method_name}"
        geom = "geom-lock-1234"
        lock_file = worldline_svc._plot_dir(plot, tenant, farm) / "head.lock"

        def _invoke(
            *,
            fencing_guard: Optional[Callable[[], Any]] = None,
            fencing_generation: Optional[int] = None,
            suffix: str = "1",
        ) -> Dict[str, Any]:
            if method_name == "commit_event":
                return worldline_svc.commit_event(
                    plot_id=plot,
                    event_type="CURRENT_POSTERIOR_DIAGNOSTIC",
                    payload={"tag": suffix},
                    geometry_hash=geom,
                    effective_at="2026-08-21T00:00:00+00:00",
                    observation_or_valid_time="2026-08-21T00:00:00+00:00",
                    authority="DIAGNOSTIC",
                    tenant_id=tenant,
                    farm_id=farm,
                    namespace=farm,
                    fencing_guard=fencing_guard,
                    fencing_generation=fencing_generation,
                )
            if method_name == "commit_asmae_result":
                return worldline_svc.commit_asmae_result(
                    _asmae_worldline_result(
                        plot_id=plot,
                        farm_id=farm,
                        content_hash=f"content-{suffix}",
                    ),
                    geometry_hash=geom,
                    tenant_id=tenant,
                    farm_id=farm,
                    namespace=farm,
                    fencing_guard=fencing_guard,
                    fencing_generation=fencing_generation,
                )
            if method_name == "commit_acquisition_plan":
                return worldline_svc.commit_acquisition_plan(
                    plot_id=plot,
                    geometry_hash=geom,
                    reason=f"reason-{suffix}",
                    tenant_id=tenant,
                    farm_id=farm,
                    namespace=farm,
                    fencing_guard=fencing_guard,
                    fencing_generation=fencing_generation,
                )
            assert method_name == "save_hydraulic_checkpoint"
            return worldline_svc.save_hydraulic_checkpoint(
                plot_id=plot,
                checkpoint_id=f"cp-{suffix}",
                checkpoint_payload={"val": suffix},
                tenant_id=tenant,
                farm_id=farm,
                namespace=farm,
                cycle_id="cycle-2026",
                geometry_hash=geom,
                fencing_guard=fencing_guard,
                fencing_generation=fencing_generation,
            )

        # 1. Prove fencing_guard executes INSIDE _head_lock (head.lock exists while guard runs)
        lock_observed_held: List[bool] = []

        def _guard_gen_5() -> int:
            lock_observed_held.append(lock_file.exists())
            return 5

        rec = _invoke(fencing_guard=_guard_gen_5, fencing_generation=5, suffix="ok-5")
        assert rec
        assert lock_observed_held == [True], f"{method_name} must invoke fencing_guard inside _head_lock"
        assert not lock_file.exists(), "head.lock must be released after commit"

        # 2. Stale explicit generation (< 5) rejected inside lock without persisting
        with pytest.raises(LeaseLostError, match="stale_fencing_generation_blocked"):
            _invoke(fencing_generation=4, suffix="stale-4")

        # 3. Guard returning False rejected inside lock
        false_lock_observed: List[bool] = []

        def _guard_false() -> bool:
            false_lock_observed.append(lock_file.exists())
            return False

        with pytest.raises(LeaseLostError, match="fencing_guard_rejected"):
            _invoke(fencing_guard=_guard_false, fencing_generation=6, suffix="guard-false")
        assert false_lock_observed == [True]

        # 4. Guard returning stale generation (< 5) rejected inside lock
        with pytest.raises(LeaseLostError, match="stale_fencing_generation_blocked"):
            _invoke(fencing_guard=lambda: 3, suffix="guard-stale-3")

        # 5. Conflicting guard vs explicit generation rejected with LeaseLostError
        with pytest.raises(LeaseLostError, match="fencing_generation_mismatch"):
            _invoke(fencing_guard=lambda: 7, fencing_generation=8, suffix="conflict-int")

        with pytest.raises(LeaseLostError, match="fencing_generation_mismatch"):
            _invoke(
                fencing_guard=lambda: {"fencing_generation": 9},
                fencing_generation=6,
                suffix="conflict-dict",
            )

        scope_key = DomainScopeKey(
            tenant_id=tenant, farm_id=farm, plot_id=plot, geometry_hash=geom, namespace=farm
        )
        token_gen_6 = LeaseClaimToken(
            scope_key=scope_key,
            claim_token="claim-tok-6",
            fencing_generation=6,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        )
        with pytest.raises(LeaseLostError, match="fencing_generation_mismatch"):
            _invoke(fencing_guard=token_gen_6, fencing_generation=7, suffix="conflict-token")

        # Expired LeaseClaimToken rejected even with matching generation
        expired_token = LeaseClaimToken(
            scope_key=scope_key,
            claim_token="claim-tok-exp",
            fencing_generation=10,
            expires_at=(datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat(),
        )
        with pytest.raises(LeaseLostError, match="lease_claim_expired"):
            _invoke(fencing_guard=expired_token, fencing_generation=10, suffix="expired-token")

        # Valid matching LeaseClaimToken succeeds and advances watermark to 6
        rec_6 = _invoke(fencing_guard=token_gen_6, fencing_generation=6, suffix="ok-6")
        assert rec_6

        # Verify rejected writes never persisted
        if method_name == "save_hydraulic_checkpoint":
            cp = worldline_svc.load_latest_hydraulic_checkpoint(
                plot, tenant_id=tenant, namespace=farm, cycle_id="cycle-2026", geometry_hash=geom
            )
            assert cp is not None and cp["checkpoint_id"] == "cp-ok-6"
        else:
            events = worldline_svc.load_all_events(plot, tenant_id=tenant, namespace=farm)
            assert len(events) == 2

    def test_concurrent_lock_toctou_stale_writer_blocked_after_lock_acquisition(
        self, worldline_svc: CanonicalWorldlineService
    ) -> None:
        """Adversarial TOCTOU: writer with gen=3 waiting on _head_lock is blocked once holder advances watermark to gen=5."""
        tenant = "tenant-race"
        farm = "farm-race"
        plot = "plot-race-1"
        geom = "geom-race-1"

        holder_acquired = threading.Event()
        release_holder = threading.Event()
        errors: List[Exception] = []

        def _holder_thread() -> None:
            with worldline_svc._head_lock(plot, tenant, farm):
                holder_acquired.set()
                # Advance watermark while holding the lock, simulating a newer lease owner
                wm_path = worldline_svc._fencing_watermark_path(plot, tenant, farm)
                scope_key = DomainScopeKey(
                    tenant_id=tenant, farm_id=farm, plot_id=plot, geometry_hash=geom, namespace=farm
                )
                worldline_svc._advance_fencing_watermark_unlocked(
                    wm_path=wm_path,
                    wm_data={},
                    tenant_id=tenant,
                    farm_id=farm,
                    namespace=farm,
                    plot_id=plot,
                    canon_geom=geom,
                    raw_geom=geom,
                    scope_hash=scope_key.scope_hash,
                    eff_generation=5,
                    exact_min=0,
                    force_write=True,
                )
                release_holder.wait(timeout=5.0)

        def _stale_writer() -> None:
            try:
                worldline_svc.commit_event(
                    plot_id=plot,
                    event_type="CURRENT_POSTERIOR_DIAGNOSTIC",
                    payload={"stale": True},
                    geometry_hash=geom,
                    effective_at="2026-08-21T00:00:00+00:00",
                    observation_or_valid_time="2026-08-21T00:00:00+00:00",
                    authority="DIAGNOSTIC",
                    tenant_id=tenant,
                    farm_id=farm,
                    namespace=farm,
                    fencing_generation=3,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=_holder_thread)
        t1.start()
        assert holder_acquired.wait(timeout=5.0)

        t2 = threading.Thread(target=_stale_writer)
        t2.start()
        # Let stale writer block briefly on head.lock, then release holder
        release_holder.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert len(errors) == 1 and isinstance(errors[0], LeaseLostError)
        assert worldline_svc.load_all_events(plot, tenant_id=tenant, namespace=farm) == []

    def test_advance_fencing_watermark_rejects_conflicting_guard_and_strict_placeholders(
        self, worldline_svc: CanonicalWorldlineService
    ) -> None:
        with pytest.raises(LeaseLostError, match="fencing_generation_mismatch"):
            worldline_svc.advance_fencing_watermark(
                plot_id="plot-adv",
                tenant_id="tenant-adv",
                farm_id="farm-adv",
                namespace="farm-adv",
                geometry_hash="geom-adv-1",
                fencing_guard=lambda: 4,
                fencing_generation=5,
            )

        with pytest.raises(ValueError, match="invalid_or_placeholder_scope"):
            worldline_svc.commit_event(
                plot_id="plot-adv",
                event_type="CURRENT_POSTERIOR_DIAGNOSTIC",
                payload={"x": 1},
                geometry_hash="g1",
                effective_at="2026-08-21T00:00:00+00:00",
                observation_or_valid_time="2026-08-21T00:00:00+00:00",
                authority="DIAGNOSTIC",
                tenant_id="default_tenant",
                farm_id="farm-adv",
                namespace="farm-adv",
                require_complete_scope=True,
            )


# =============================================================================
# (b) snapshot_store: Scope Isolation, Bitemporal Cutoff, Exact vs Latest, Strict
# =============================================================================


class TestSnapshotStoreIsolationAndFailClosed:
    """(b) snapshot_store isolation, cutoff, exact vs latest, require_scoped=True."""

    def test_tenant_farm_geometry_isolation_exact_and_latest(
        self, isolated_snapshot_store
    ) -> None:
        store = isolated_snapshot_store
        scopes = [
            ("tenant-a", "farm-a", "plot-1", "geom-a1", "content-ta-fa-ga"),
            ("tenant-b", "farm-a", "plot-1", "geom-a1", "content-tb-fa-ga"),
            ("tenant-a", "farm-b", "plot-1", "geom-a1", "content-ta-fb-ga"),
            ("tenant-a", "farm-a", "plot-1", "geom-b2", "content-ta-fa-gb"),
        ]
        published: Dict[tuple[str, str, str, str], tuple[str, str]] = {}
        for t, f, p, g, content in scopes:
            res = _snapshot_result(plot_id=p, tenant_id=t, farm_id=f, content_hash=content)
            ref = store.publish_latest_snapshot(
                res,
                context_hash=f"ctx-{content}",
                geometry_hash=g,
                tenant_id=t,
                farm_id=f,
                require_scoped=True,
            )
            published[(t, f, p, g)] = (ref, res["snapshot_id"])

        # All 4 scopes must produce 4 distinct snapshot_ids
        assert len({sid for _, sid in published.values()}) == 4

        # Each scope reads ONLY its own latest snapshot
        for (t, f, p, g, content) in scopes:
            latest = store.load_latest_snapshot(
                p, g, tenant_id=t, farm_id=f, require_scoped=True
            )
            assert latest is not None
            assert latest["content_hash"] == content
            assert latest["snapshot_status"] == "latest_known_good"

        # Cross-tenant, cross-farm, cross-geometry exact lookups MUST fail closed (None)
        ref_a, sid_a = published[("tenant-a", "farm-a", "plot-1", "geom-a1")]
        assert (
            store.load_snapshot_exact(
                plot_id="plot-1",
                geometry_hash="geom-a1",
                snapshot_ref=ref_a,
                tenant_id="tenant-b",
                farm_id="farm-a",
                require_scoped=True,
            )
            is None
        )
        assert (
            store.load_snapshot_exact(
                plot_id="plot-1",
                geometry_hash="geom-a1",
                snapshot_ref=ref_a,
                tenant_id="tenant-a",
                farm_id="farm-b",
                require_scoped=True,
            )
            is None
        )
        assert (
            store.load_snapshot_exact(
                plot_id="plot-1",
                geometry_hash="geom-b2",
                snapshot_ref=ref_a,
                tenant_id="tenant-a",
                farm_id="farm-a",
                require_scoped=True,
            )
            is None
        )

        # Matching scope succeeds on exact load and snapshot_is_compatible
        exact_a = store.load_snapshot_exact(
            plot_id="plot-1",
            geometry_hash="geom-a1",
            snapshot_ref=ref_a,
            snapshot_id=sid_a,
            tenant_id="tenant-a",
            farm_id="farm-a",
            require_scoped=True,
        )
        assert exact_a is not None
        assert exact_a["content_hash"] == "content-ta-fa-ga"
        assert exact_a["snapshot_status"] == "immutable_exact"
        assert store.snapshot_is_compatible(
            "plot-1",
            geometry_hash="geom-a1",
            snapshot_id=sid_a,
            tenant_id="tenant-a",
            farm_id="farm-a",
            require_scoped=True,
        )
        assert not store.snapshot_is_compatible(
            "plot-1",
            geometry_hash="geom-a1",
            snapshot_id=sid_a,
            tenant_id="tenant-b",
            farm_id="farm-a",
            require_scoped=True,
        )

    def test_knowledge_cutoff_time_and_valid_time_bitemporal_isolation(
        self, isolated_snapshot_store
    ) -> None:
        store = isolated_snapshot_store
        t, f, p, g = "tenant-bt", "farm-bt", "plot-bt", "geom-bt-01"
        res = _snapshot_result(
            plot_id=p,
            tenant_id=t,
            farm_id=f,
            content_hash="content-bt-1",
            as_of="2026-08-10T00:00:00+00:00",
            evidence_cutoff_at="2026-08-12T12:00:00+00:00",
        )
        ref = store.publish_latest_snapshot(
            res,
            context_hash="ctx-bt",
            geometry_hash=g,
            tenant_id=t,
            farm_id=f,
            valid_time="2026-08-10T00:00:00+00:00",
            knowledge_cutoff_time="2026-08-12T12:00:00+00:00",
            require_scoped=True,
        )

        # Boundary cutoff == snapshot cutoff -> allowed
        assert (
            store.load_latest_snapshot(
                p,
                g,
                tenant_id=t,
                farm_id=f,
                valid_time="2026-08-10T00:00:00Z",
                knowledge_cutoff_time="2026-08-12T12:00:00+00:00",
                require_scoped=True,
            )
            is not None
        )
        # Cutoff AFTER snapshot cutoff -> allowed
        assert (
            store.load_snapshot_exact(
                plot_id=p,
                geometry_hash=g,
                snapshot_ref=ref,
                tenant_id=t,
                farm_id=f,
                knowledge_cutoff_time="2026-08-15T00:00:00+00:00",
                require_scoped=True,
            )
            is not None
        )

        # Cutoff BEFORE snapshot cutoff -> MUST fail closed (prevent future leakage)
        assert (
            store.load_latest_snapshot(
                p,
                g,
                tenant_id=t,
                farm_id=f,
                knowledge_cutoff_time="2026-08-11T00:00:00+00:00",
                require_scoped=True,
            )
            is None
        )
        assert (
            store.load_snapshot_exact(
                plot_id=p,
                geometry_hash=g,
                snapshot_ref=ref,
                tenant_id=t,
                farm_id=f,
                knowledge_cutoff_time="2026-08-11T00:00:00+00:00",
                require_scoped=True,
            )
            is None
        )

        # Mismatched valid_time or malformed cutoff -> fail closed
        assert (
            store.load_latest_snapshot(
                p,
                g,
                tenant_id=t,
                farm_id=f,
                valid_time="2026-08-09T00:00:00+00:00",
                require_scoped=True,
            )
            is None
        )
        assert (
            store.load_latest_snapshot(
                p,
                g,
                tenant_id=t,
                farm_id=f,
                knowledge_cutoff_time="not-a-timestamp",
                require_scoped=True,
            )
            is None
        )

        # Snapshot with NO timestamps at all must fail closed when knowledge_cutoff_time is queried
        res_no_ts = _snapshot_result(
            plot_id=p,
            tenant_id=t,
            farm_id=f,
            content_hash="content-no-ts",
            as_of=None,
            evidence_cutoff_at=None,
        )
        ref_no_ts = store.publish_latest_snapshot(
            res_no_ts,
            context_hash="ctx-no-ts",
            geometry_hash="geom-bt-02",
            tenant_id=t,
            farm_id=f,
            require_scoped=True,
        )
        assert (
            store.load_snapshot_exact(
                plot_id=p,
                geometry_hash="geom-bt-02",
                snapshot_ref=ref_no_ts,
                tenant_id=t,
                farm_id=f,
                knowledge_cutoff_time="2099-01-01T00:00:00+00:00",
                require_scoped=True,
            )
            is None
        )

    def test_exact_vs_latest_lookup_and_mutable_scoped_head_rejection(
        self, isolated_snapshot_store
    ) -> None:
        store = isolated_snapshot_store
        t, f, p, g = "tenant-ex", "farm-ex", "plot-ex", "geom-ex-1"

        v1 = _snapshot_result(plot_id=p, tenant_id=t, farm_id=f, content_hash="v1-hash")
        ref_v1 = store.publish_latest_snapshot(
            v1, context_hash="ctx-1", geometry_hash=g, tenant_id=t, farm_id=f, require_scoped=True
        )
        v2 = _snapshot_result(plot_id=p, tenant_id=t, farm_id=f, content_hash="v2-hash")
        ref_v2 = store.publish_latest_snapshot(
            v2, context_hash="ctx-2", geometry_hash=g, tenant_id=t, farm_id=f, require_scoped=True
        )
        assert ref_v1 != ref_v2

        # Latest points to v2, exact still loads immutable v1
        latest = store.load_latest_snapshot(p, g, tenant_id=t, farm_id=f, require_scoped=True)
        exact_v1 = store.load_snapshot_exact(
            plot_id=p, geometry_hash=g, snapshot_ref=ref_v1, tenant_id=t, farm_id=f, require_scoped=True
        )
        assert latest is not None and latest["content_hash"] == "v2-hash"
        assert latest["snapshot_status"] == "latest_known_good"
        assert exact_v1 is not None and exact_v1["content_hash"] == "v1-hash"
        assert exact_v1["snapshot_status"] == "immutable_exact"

        # Passing mutable scoped head path to load_snapshot_exact MUST raise SnapshotIntegrityError
        scoped_head = store._scoped_path(p, tenant_id=t, farm_id=f, geometry_hash=g)
        assert scoped_head.exists()
        with pytest.raises(store.SnapshotIntegrityError, match="does not identify an immutable node"):
            store.load_snapshot_exact(
                plot_id=p,
                geometry_hash=g,
                snapshot_ref=str(scoped_head),
                tenant_id=t,
                farm_id=f,
                require_scoped=True,
            )

        # Disagreeing snapshot_ref and snapshot_id MUST raise SnapshotIntegrityError
        with pytest.raises(store.SnapshotIntegrityError, match="do not agree"):
            store.load_snapshot_exact(
                plot_id=p,
                geometry_hash=g,
                snapshot_ref=ref_v1,
                snapshot_id=v2["snapshot_id"],
                tenant_id=t,
                farm_id=f,
                require_scoped=True,
            )

    @pytest.mark.parametrize(
        "bad_tenant,bad_farm,bad_plot,bad_geom",
        [
            ("", "farm-ok", "plot-ok", "geom-ok-1"),
            ("default_tenant", "farm-ok", "plot-ok", "geom-ok-1"),
            ("tenant-ok", "", "plot-ok", "geom-ok-1"),
            ("tenant-ok", "default", "plot-ok", "geom-ok-1"),
            ("tenant-ok", "default_farm", "plot-ok", "geom-ok-1"),
            ("tenant-ok", "farm-ok", "default_plot", "geom-ok-1"),
            ("tenant-ok", "farm-ok", "plot-ok", "g1"),
            ("tenant-ok", "farm-ok", "plot-ok", "sha256:g1"),
            ("tenant-ok", "farm-ok", "plot-ok", "f750290c"),
            ("tenant-ok", "farm-ok", "plot-ok", "default_geom"),
            ("tenant-ok", "farm-ok", "plot-ok", "e1"),
        ],
    )
    def test_require_scoped_true_fails_closed_on_missing_or_placeholder_scope(
        self,
        isolated_snapshot_store,
        bad_tenant: str,
        bad_farm: str,
        bad_plot: str,
        bad_geom: str,
    ) -> None:
        store = isolated_snapshot_store
        res = _snapshot_result(plot_id=bad_plot)

        with pytest.raises(store.SnapshotIntegrityError):
            store.compute_snapshot_id(
                res,
                geometry_hash=bad_geom,
                tenant_id=bad_tenant,
                farm_id=bad_farm,
                require_scoped=True,
            )

        with pytest.raises(store.SnapshotIntegrityError):
            store.publish_latest_snapshot(
                res,
                context_hash="ctx-bad",
                geometry_hash=bad_geom,
                tenant_id=bad_tenant,
                farm_id=bad_farm,
                require_scoped=True,
            )

        with pytest.raises(store.SnapshotIntegrityError):
            store.load_latest_snapshot(
                bad_plot,
                bad_geom,
                tenant_id=bad_tenant,
                farm_id=bad_farm,
                require_scoped=True,
            )

        with pytest.raises(store.SnapshotIntegrityError):
            store.load_snapshot_exact(
                plot_id=bad_plot,
                geometry_hash=bad_geom,
                snapshot_id="ASMAE-SNAPSHOT-00000000000000000000000000000000",
                tenant_id=bad_tenant,
                farm_id=bad_farm,
                require_scoped=True,
            )

    def test_legacy_unscoped_node_rejected_under_require_scoped_true(
        self, isolated_snapshot_store
    ) -> None:
        store = isolated_snapshot_store
        legacy_res = _snapshot_result(plot_id="plot-leg", content_hash="legacy-hash")
        legacy_ref = store.publish_latest_snapshot(
            legacy_res, context_hash="ctx-leg", geometry_hash="geom-leg-1", require_scoped=False
        )
        # Strict exact reader must not admit unscoped legacy node
        assert (
            store.load_snapshot_exact(
                plot_id="plot-leg",
                geometry_hash="geom-leg-1",
                snapshot_ref=legacy_ref,
                tenant_id="tenant-real",
                farm_id="farm-real",
                require_scoped=True,
            )
            is None
        )


# =============================================================================
# (c) plot_snapshot_store: Reject DIAGNOSTIC_ONLY / CONTAINED_PROPOSAL with Illegal Numericals
# =============================================================================


class TestPlotSnapshotAuthorityContainment:
    """(c) plot_snapshot_store authority agreement & illegal numerical field rejection."""

    @pytest.mark.parametrize("authority", ["DIAGNOSTIC_ONLY", "CONTAINED_PROPOSAL"])
    @pytest.mark.parametrize(
        "illegal_field",
        [
            "proof_numerical_vector_hash",
            "frontend_numerical_record",
            "result_asmae_numerical_digest",
            "result_state_means_and_cov",
            "claims_numerical_authority_true",
        ],
    )
    def test_author_time_rejects_diagnostic_or_contained_with_illegal_numericals(
        self,
        isolated_plot_snapshot_store,
        authority: str,
        illegal_field: str,
    ) -> None:
        ns = PlotNamespace("tenant-auth", "farm-auth", "plot-auth")
        sid = f"ASMAE-SNAPSHOT-AUTH-{authority}-{illegal_field}"
        asmae_res, frontend = _diagnostic_plot_snapshot_bundle(
            ns=ns, snapshot_id=sid, publication_authority=authority
        )
        states = {"root_zone_moisture": 0.35}
        sigmas = {"root_zone_moisture": 0.02}
        vec_hash = compute_asmae_vector_numerical_hash(states, sigmas)

        if illegal_field == "proof_numerical_vector_hash":
            frontend["asmae_proof"]["numerical_vector_hash"] = vec_hash
        elif illegal_field == "frontend_numerical_record":
            frontend["asmae_posterior_numerical_record"] = {
                "states": states,
                "sigmas": sigmas,
                "numerical_vector_hash": vec_hash,
            }
        elif illegal_field == "result_asmae_numerical_digest":
            asmae_res["asmae_numerical_digest"] = vec_hash
        elif illegal_field == "result_state_means_and_cov":
            asmae_res["state_means"] = states
            asmae_res["state_covariances"] = {"root_zone_moisture": 0.0004}
        elif illegal_field == "claims_numerical_authority_true":
            frontend["claims_numerical_authority"] = True

        with pytest.raises(ValueError, match="contradicts"):
            plot_snapshot_store.publish_canonical_plot_snapshot(
                namespace=ns,
                geometry_hash="geom-auth-01",
                snapshot_id=sid,
                asmae_result=asmae_res,
                frontend_payload=frontend,
                job_id=f"job-{illegal_field}",
                manifest_hash="manifest-diag-01",
                publication_authority=authority,
            )

    @pytest.mark.parametrize("authority", ["DIAGNOSTIC_ONLY", "CONTAINED_PROPOSAL"])
    @pytest.mark.parametrize(
        "tamper_kind",
        [
            "inject_proof_numerical_vector_hash",
            "inject_lineage_vector_hash",
            "inject_node_state_means",
            "inject_node_numerical_digest",
            "inject_frontend_numerical_record",
        ],
    )
    def test_reader_time_rejects_resealed_diagnostic_or_contained_with_illegal_numericals(
        self,
        isolated_plot_snapshot_store,
        authority: str,
        tamper_kind: str,
    ) -> None:
        """Even with cryptographically re-sealed hashes, both latest and by_id readers MUST reject."""
        ns = PlotNamespace("tenant-rd", "farm-rd", f"plot-{authority.lower()}-{tamper_kind}")
        geom = "geom-rd-01"
        sid = f"ASMAE-SNAPSHOT-RD-{authority[:4]}-{tamper_kind[:8]}"
        job_id = f"job-{authority}-{tamper_kind}"
        asmae_res, frontend = _diagnostic_plot_snapshot_bundle(
            ns=ns, snapshot_id=sid, publication_authority=authority
        )

        # 1. Publish clean valid snapshot
        plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom,
            snapshot_id=sid,
            asmae_result=asmae_res,
            frontend_payload=frontend,
            job_id=job_id,
            manifest_hash="manifest-diag-01",
            publication_authority=authority,
        )
        clean_latest = plot_snapshot_store.load_latest_plot_snapshot(ns, geom)
        assert clean_latest is not None
        assert clean_latest["validation"]["authorityAgreementValid"] is True
        assert clean_latest["validation"]["nodeAgreementValid"] is True
        assert clean_latest["validation"]["bindingValid"] is True

        # 2. Adversarially inject illegal numerical_vector_hash / state_means AND re-seal all hashes
        states = {"root_zone_moisture": 0.41, "canopy_vigor": 0.62}
        sigmas = {"root_zone_moisture": 0.01, "canopy_vigor": 0.02}
        vec_hash = compute_asmae_vector_numerical_hash(states, sigmas)

        def _mut_node(node: Dict[str, Any]) -> None:
            if tamper_kind == "inject_node_state_means":
                node.setdefault("asmae", {})["state_means"] = states
            elif tamper_kind == "inject_node_numerical_digest":
                node.setdefault("asmae", {})["asmae_numerical_digest"] = vec_hash

        def _mut_pub(pub: Dict[str, Any]) -> None:
            fe = pub["frontend_payload"]
            if tamper_kind == "inject_proof_numerical_vector_hash":
                fe.setdefault("asmae_proof", {})["numerical_vector_hash"] = vec_hash
            elif tamper_kind == "inject_lineage_vector_hash":
                fe.setdefault("scientific_evidence_lineage", {})[
                    "asmae_posterior_vector_hash"
                ] = vec_hash
            elif tamper_kind == "inject_frontend_numerical_record":
                fe["asmae_posterior_numerical_record"] = {
                    "states": states,
                    "sigmas": sigmas,
                    "numerical_vector_hash": vec_hash,
                }

        _reseal_plot_snapshot_on_disk(
            ns, sid, job_id, mutate_node=_mut_node, mutate_publication=_mut_pub
        )

        # 3. Verify load_latest_plot_snapshot fails closed with exact flags
        loaded_latest = plot_snapshot_store.load_latest_plot_snapshot(
            ns, geom, force_verify=True
        )
        assert loaded_latest is not None
        val_latest = loaded_latest["validation"]
        assert val_latest["nodeValid"] is True
        assert val_latest["publicationValid"] is True
        assert val_latest["receiptValid"] is True
        assert val_latest["nodeAgreementValid"] is False
        assert val_latest["authorityAgreementValid"] is False
        assert val_latest["numericalBindingValid"] is False
        assert val_latest["bindingValid"] is False
        assert val_latest["contractValid"] is False
        assert loaded_latest["scientific_authority_certified"] is False
        assert loaded_latest["scientific_publication_authorized"] is False
        assert loaded_latest["contract_validation"]["authority_agreement_valid"] is False
        assert (
            loaded_latest["contract_validation"]["derived_publication_status"]
            == "INVALID_AUTHORITY_CONTAINMENT"
        )

        # 4. Verify evaluate_snapshot_admission quarantines the illegal snapshot
        admission = plot_snapshot_store.evaluate_snapshot_admission(loaded_latest, ns)
        assert admission["is_valid"] is False
        assert admission["quarantined"] is True
        assert "bindingValid" in admission["invalid_integrity_flags"]

        # 5. Verify load_and_validate_plot_snapshot_by_id ALSO fails closed with exact parity
        loaded_by_id = plot_snapshot_store.load_and_validate_plot_snapshot_by_id(
            snapshot_id=sid, namespace=ns
        )
        assert loaded_by_id is not None
        val_by_id = loaded_by_id["validation"]
        assert val_by_id["nodeAgreementValid"] is False
        assert val_by_id["authorityAgreementValid"] is False
        assert val_by_id["numericalBindingValid"] is False
        assert val_by_id["bindingValid"] is False
        assert val_by_id["contractValid"] is False
        assert loaded_by_id["contract_validation"]["authority_agreement_valid"] is False

    def test_plot_snapshot_fencing_and_knowledge_cutoff_enforcement(
        self, isolated_plot_snapshot_store
    ) -> None:
        """Verify plot_snapshot_store write-boundary fencing & reader knowledge_cutoff_time gate."""
        ns = PlotNamespace("tenant-pf", "farm-pf", "plot-pf")
        geom_a = "geom-pf-a"
        geom_b = "geom-pf-b"
        a1, f1 = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id="ASMAE-SNAPSHOT-PF-1")
        plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom_a,
            snapshot_id="ASMAE-SNAPSHOT-PF-1",
            asmae_result=a1,
            frontend_payload=f1,
            job_id="job-pf-1",
            manifest_hash="manifest-diag-01",
            publication_authority="DIAGNOSTIC_ONLY",
            fencing_generation=10,
        )

        # Stale gen=9 on geom_a rejected with LeaseLostError
        a2, f2 = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id="ASMAE-SNAPSHOT-PF-2")
        with pytest.raises(LeaseLostError, match="stale_fencing_generation_blocked"):
            plot_snapshot_store.publish_canonical_plot_snapshot(
                namespace=ns,
                geometry_hash=geom_a,
                snapshot_id="ASMAE-SNAPSHOT-PF-2",
                asmae_result=a2,
                frontend_payload=f2,
                job_id="job-pf-2",
                manifest_hash="manifest-diag-01",
                publication_authority="DIAGNOSTIC_ONLY",
                allow_overwrite=True,
                fencing_generation=9,
            )

        # Conflicting guard vs explicit generation rejected
        with pytest.raises(LeaseLostError, match="fencing_generation_mismatch"):
            plot_snapshot_store.publish_canonical_plot_snapshot(
                namespace=ns,
                geometry_hash=geom_a,
                snapshot_id="ASMAE-SNAPSHOT-PF-2",
                asmae_result=a2,
                frontend_payload=f2,
                job_id="job-pf-2",
                manifest_hash="manifest-diag-01",
                publication_authority="DIAGNOSTIC_ONLY",
                allow_overwrite=True,
                fencing_guard=lambda: 11,
                fencing_generation=12,
            )

        # geom_b at gen=1 is NOT blocked by geom_a gen=10
        a3, f3 = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id="ASMAE-SNAPSHOT-PF-3")
        head_b = plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom_b,
            snapshot_id="ASMAE-SNAPSHOT-PF-3",
            asmae_result=a3,
            frontend_payload=f3,
            job_id="job-pf-3",
            manifest_hash="manifest-diag-01",
            publication_authority="DIAGNOSTIC_ONLY",
            allow_overwrite=True,
            fencing_generation=1,
        )
        assert head_b["snapshot_id"] == "ASMAE-SNAPSHOT-PF-3"

        # Knowledge cutoff prior to snapshot published_at fails closed (returns None)
        assert (
            plot_snapshot_store.load_latest_plot_snapshot(
                ns,
                geom_b,
                knowledge_cutoff_time="2000-01-01T00:00:00+00:00",
            )
            is None
        )
        assert (
            plot_snapshot_store.load_latest_plot_snapshot(
                ns,
                geom_b,
                knowledge_cutoff_time="2099-01-01T00:00:00+00:00",
            )
            is not None
        )


# =============================================================================
# (d) cache.save_ht_matrix_artifact: Atomic Write, Concurrency, Corruption Recovery
# =============================================================================


class TestHTMatrixArtifactIntegrity:
    """(d) cache.save_ht_matrix_artifact atomic persistence, concurrency & corruption recovery."""

    def test_atomic_write_csr_and_dense_scoped_and_verified(
        self, isolated_cache
    ) -> None:
        root, operators_dir = isolated_cache
        csr = sp.csr_matrix(
            np.array([[1.0, 0.0, 2.5], [0.0, 3.25, 0.0]], dtype=np.float64)
        )
        dense = np.array([[0.5, 1.5], [2.5, 3.5]], dtype=np.float64)

        rel_csr = cache.save_ht_matrix_artifact(
            "op_s2_001",
            csr,
            tenant_id="tenant-ht-a",
            farm_id="farm-ht-a",
            plot_id="plot-ht-a",
            geometry_hash="geom-ht-a",
        )
        assert rel_csr.startswith("asmae_operators/") and rel_csr.endswith(".npz")
        full_csr = root / rel_csr
        meta_csr = Path(f"{full_csr}.meta.json")
        assert full_csr.is_file()
        assert meta_csr.is_file()

        # No leftover temp or lock files
        leftovers = list(operators_dir.rglob("*.tmp")) + list(operators_dir.rglob("*.lock"))
        assert leftovers == []

        assert cache.verify_ht_matrix_artifact(
            rel_csr,
            operator_id="op_s2_001",
            expected_shape=(2, 3),
            tenant_id="tenant-ht-a",
            farm_id="farm-ht-a",
            plot_id="plot-ht-a",
            geometry_hash="geom-ht-a",
        )
        # Wrong scope or shape or operator_id MUST fail verification
        assert not cache.verify_ht_matrix_artifact(
            rel_csr,
            operator_id="op_s2_001",
            expected_shape=(2, 3),
            tenant_id="tenant-ht-b",
            farm_id="farm-ht-a",
            plot_id="plot-ht-a",
            geometry_hash="geom-ht-a",
        )
        assert not cache.verify_ht_matrix_artifact(
            rel_csr, operator_id="op_s2_002", expected_shape=(2, 3)
        )
        assert not cache.verify_ht_matrix_artifact(
            rel_csr, operator_id="op_s2_001", expected_shape=(3, 2)
        )

        # Same operator_id under a different tenant writes to an isolated path
        rel_csr_b = cache.save_ht_matrix_artifact(
            "op_s2_001",
            csr * 2.0,
            tenant_id="tenant-ht-b",
            farm_id="farm-ht-a",
            plot_id="plot-ht-a",
            geometry_hash="geom-ht-a",
        )
        assert rel_csr_b != rel_csr
        assert cache.verify_ht_matrix_artifact(
            rel_csr_b,
            operator_id="op_s2_001",
            expected_shape=(2, 3),
            tenant_id="tenant-ht-b",
            farm_id="farm-ht-a",
            plot_id="plot-ht-a",
            geometry_hash="geom-ht-a",
        )

        # Dense matrix atomic write + verify
        rel_dense = cache.save_ht_matrix_artifact("op_dense_01", dense)
        assert rel_dense == "asmae_operators/ht_op_dense_01.npz"
        assert cache.verify_ht_matrix_artifact(
            rel_dense, operator_id="op_dense_01", expected_shape=(2, 2)
        )

        # Adversarial inputs: path traversal and object dtype fail closed
        assert cache.save_ht_matrix_artifact("../escape", csr) == ""
        assert (
            cache.save_ht_matrix_artifact(
                "op_bad_scope", csr, tenant_id="../evil", farm_id="f", plot_id="p", geometry_hash="g"
            )
            == ""
        )
        assert cache.save_ht_matrix_artifact("op_obj", np.array([{"a": 1}], dtype=object)) == ""

    def test_atomic_write_failure_leaves_no_partial_npz_or_sidecar(
        self, isolated_cache
    ) -> None:
        root, operators_dir = isolated_cache
        csr = sp.csr_matrix(np.eye(3, dtype=np.float64))

        with patch.object(cache.sp, "save_npz", side_effect=OSError("simulated disk full")):
            rel = cache.save_ht_matrix_artifact("op_fail_midwrite", csr)

        assert rel == ""
        assert not (operators_dir / "ht_op_fail_midwrite.npz").exists()
        assert not (operators_dir / "ht_op_fail_midwrite.npz.meta.json").exists()
        assert list(operators_dir.rglob("*.tmp")) == []
        assert list(operators_dir.rglob("*.lock")) == []

    def test_concurrent_save_ht_matrix_artifact_safety(
        self, isolated_cache
    ) -> None:
        root, operators_dir = isolated_cache
        csr = sp.csr_matrix(
            np.arange(12, dtype=np.float64).reshape(3, 4)
        )
        n_workers = 8
        barrier = threading.Barrier(n_workers)

        def _worker() -> str:
            barrier.wait(timeout=5.0)
            return cache.save_ht_matrix_artifact(
                "op_concurrent_shared",
                csr,
                tenant_id="tenant-cc",
                farm_id="farm-cc",
                plot_id="plot-cc",
                geometry_hash="geom-cc",
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=n_workers) as pool:
            futures = [pool.submit(_worker) for _ in range(n_workers)]
            results = [f.result(timeout=15.0) for f in futures]

        assert len(set(results)) == 1
        rel_ref = results[0]
        assert rel_ref != ""
        assert cache.verify_ht_matrix_artifact(
            rel_ref,
            operator_id="op_concurrent_shared",
            expected_shape=(3, 4),
            tenant_id="tenant-cc",
            farm_id="farm-cc",
            plot_id="plot-cc",
            geometry_hash="geom-cc",
        )
        loaded = sp.load_npz(root / rel_ref)
        np.testing.assert_allclose(loaded.toarray(), csr.toarray())
        assert list(operators_dir.rglob("*.tmp")) == []
        assert list(operators_dir.rglob("*.lock")) == []

    def test_corrupted_existing_npz_and_sidecar_rejected_and_recovered_atomically(
        self, isolated_cache
    ) -> None:
        root, _ = isolated_cache
        csr_v1 = sp.csr_matrix(np.array([[1.0, 2.0], [0.0, 4.0]], dtype=np.float64))
        rel = cache.save_ht_matrix_artifact("op_recover", csr_v1)
        full_path = root / rel
        meta_path = Path(f"{full_path}.meta.json")

        # 1. Idempotent fast path on valid existing artifact does not call os.replace
        with patch.object(cache.os, "replace", side_effect=AssertionError("unexpected rewrite")):
            assert cache.save_ht_matrix_artifact("op_recover", csr_v1) == rel

        # 2. Corrupt .npz bytes (bit flip preserving size) -> verify returns False -> save recovers
        raw = bytearray(full_path.read_bytes())
        raw[len(raw) // 2] ^= 0xFF
        full_path.write_bytes(bytes(raw))
        assert not cache.verify_ht_matrix_artifact(rel, operator_id="op_recover", expected_shape=(2, 2))

        recovered_rel = cache.save_ht_matrix_artifact("op_recover", csr_v1)
        assert recovered_rel == rel
        assert cache.verify_ht_matrix_artifact(rel, operator_id="op_recover", expected_shape=(2, 2))
        np.testing.assert_allclose(sp.load_npz(full_path).toarray(), csr_v1.toarray())

        # 3. 0-byte truncated .npz -> verify False -> save recovers
        full_path.write_bytes(b"")
        assert not cache.verify_ht_matrix_artifact(rel, operator_id="op_recover")
        assert cache.save_ht_matrix_artifact("op_recover", csr_v1) == rel
        assert cache.verify_ht_matrix_artifact(rel, operator_id="op_recover", expected_shape=(2, 2))

        # 4. Missing sidecar .meta.json -> verify False -> save recovers
        meta_path.unlink()
        assert not cache.verify_ht_matrix_artifact(rel, operator_id="op_recover")
        assert cache.save_ht_matrix_artifact("op_recover", csr_v1) == rel
        assert meta_path.is_file()
        assert cache.verify_ht_matrix_artifact(rel, operator_id="op_recover", expected_shape=(2, 2))

        # 5. Tampered sidecar JSON -> verify False -> save recovers
        meta_path.write_text("{corrupt-json", encoding="utf-8")
        assert not cache.verify_ht_matrix_artifact(rel, operator_id="op_recover")
        assert cache.save_ht_matrix_artifact("op_recover", csr_v1) == rel
        assert cache.verify_ht_matrix_artifact(rel, operator_id="op_recover", expected_shape=(2, 2))

        # 6. Existing valid .npz with DIFFERENT matrix content -> replaced atomically with new matrix
        csr_v2 = sp.csr_matrix(np.array([[9.0, 0.0], [3.0, 5.0]], dtype=np.float64))
        assert cache.save_ht_matrix_artifact("op_recover", csr_v2) == rel
        assert cache.verify_ht_matrix_artifact(rel, operator_id="op_recover", expected_shape=(2, 2))
        np.testing.assert_allclose(sp.load_npz(full_path).toarray(), csr_v2.toarray())


# =============================================================================
# (e) Unified artifact_instance_hash Parity & plot_state Authority / Hash Preservation
# =============================================================================


class TestArtifactInstanceHashAndPlotStatePreservation:
    """(e) artifact_instance_hash parity and plot_state normalization/hash invariants."""

    def test_unified_artifact_instance_hash_parity_across_all_representations(
        self,
    ) -> None:
        gen_dt = datetime(2026, 8, 21, 12, 30, 0, tzinfo=timezone.utc)
        shadow_payload = {"model": "shadow_v1", "delta": 0.03}

        out = ASMAEOutput(
            plot_id="plot-hash-1",
            run_id="run-001",
            generated_at=gen_dt,
            resolution_decision=ResolutionDecision(selected_effective_resolution_m=10),
            raster_maps={"vigor": [[0.5, 0.6], [0.7, 0.8]]},
            uncertainty_maps={"vigor": [[0.02, 0.02], [0.03, 0.03]]},
            diagnostics={"production_usable": True, "shadow_ml": shadow_payload},
            served_projection_hash="served-proj-abc123",
        )
        c_hash = out.content_hash()
        inst_method = out.artifact_instance_hash()

        # 1. Object form parity
        assert compute_artifact_instance_hash(out) == inst_method

        # 2. Serialized mapping form parity (using content_hash + ISO generated_at)
        serialized = {
            "content_hash": c_hash,
            "plot_id": "plot-hash-1",
            "run_id": "run-001",
            "generated_at": gen_dt.isoformat(),
            "diagnostics": {"shadow_ml": shadow_payload},
            "served_projection_hash": "served-proj-abc123",
        }
        assert compute_artifact_instance_hash(serialized) == inst_method

        # 3. Cached/served mapping alias parity (output_content_hash + original_generated_at)
        cached_alias = {
            "output_content_hash": c_hash,
            "plot_id": "plot-hash-1",
            "run_id": "run-001",
            "original_generated_at": gen_dt,
            "diagnostics": {"shadow_ml": shadow_payload},
            "served_projection_hash": "served-proj-abc123",
        }
        assert compute_artifact_instance_hash(cached_alias) == inst_method

        # 4. Explicit scalar/kwargs form parity
        assert (
            compute_artifact_instance_hash(
                c_hash,
                plot_id="plot-hash-1",
                run_id="run-001",
                generated_at=gen_dt,
                shadow_ml=shadow_payload,
                served_projection_hash="served-proj-abc123",
            )
            == inst_method
        )

        # Sensitivity checks: run_id, shadow_ml, and served_projection_hash each alter instance hash
        out_diff_run = copy.deepcopy(out)
        out_diff_run.run_id = "run-002"
        assert out_diff_run.content_hash() == c_hash
        assert out_diff_run.artifact_instance_hash() != inst_method

        assert (
            out.artifact_instance_hash(served_projection_hash="served-proj-xyz999")
            != inst_method
        )
        assert (
            out.artifact_instance_hash(served_projection_hash="served-proj-xyz999")
            == compute_artifact_instance_hash(
                dict(serialized, served_projection_hash="served-proj-xyz999")
            )
        )

        out_diff_shadow = copy.deepcopy(out)
        out_diff_shadow.diagnostics["shadow_ml"] = {"model": "shadow_v1", "delta": 0.99}
        assert out_diff_shadow.artifact_instance_hash() != inst_method

    def test_normalize_authority_level_canonical_legacy_enum_and_strict(self) -> None:
        class _FakeEnum(enum.Enum):
            DIAG_OLD = "DIAGNOSTIC_ONLY"
            PROD_OLD = "PRODUCTION_ASSIMILATED"
            BAD = "BOGUS_LEVEL"

        # Canonical levels (case-insensitive / whitespace-trimmed)
        for level in plot_state.AUTHORITY_LEVELS:
            assert plot_state.normalize_authority_level(level) == level
            assert plot_state.normalize_authority_level(f"  {level.lower()}  ") == level

        # Legacy mappings
        expected_legacy = {
            "DIAGNOSTIC_ONLY": "DIAGNOSTIC",
            "DIAGNOSTIC_NO_STATE_UPDATE": "DIAGNOSTIC",
            "DIAGNOSTIC_ADVISORY": "DIAGNOSTIC",
            "CONTAINED_PROPOSAL": "DIAGNOSTIC",
            "VISUAL_ONLY": "NONE",
            "VISUAL_ONLY_NO_DIAGNOSIS": "NONE",
            "VISUALIZATION_ONLY": "NONE",
            "BLOCKED": "NONE",
            "FAIL_CLOSED": "NONE",
            "UNAVAILABLE": "NONE",
            "UNKNOWN": "NONE",
            "PRODUCTION_ASSIMILATED": "PRODUCTION",
            "DECISION_SUPPORT": "PRODUCTION",
            "ASSIMILATED": "PRODUCTION",
            "OBSERVED": "PRODUCTION",
            "REAL": "PRODUCTION",
            "SCOUTING_ADVISORY": "SCOUTING",
            "SCOUT": "SCOUTING",
            "SCOUT_ONLY": "SCOUTING",
            "CERTIFIED_NUMERICAL": "CERTIFIED",
        }
        for raw, canonical in expected_legacy.items():
            assert plot_state.normalize_authority_level(raw, strict=True) == canonical

        # Enum support
        assert plot_state.normalize_authority_level(_FakeEnum.DIAG_OLD, strict=True) == "DIAGNOSTIC"
        assert plot_state.normalize_authority_level(_FakeEnum.PROD_OLD, strict=True) == "PRODUCTION"

        # Non-strict fallback vs strict rejection
        assert plot_state.normalize_authority_level("totally_unknown") == "NONE"
        assert plot_state.normalize_authority_level("totally_unknown", default="DIAGNOSTIC") == "DIAGNOSTIC"
        assert plot_state.normalize_authority_level("totally_unknown", default="also_bad") == "NONE"
        with pytest.raises(ValueError, match="invalid authority level"):
            plot_state.normalize_authority_level("totally_unknown", strict=True)
        with pytest.raises(ValueError, match="invalid authority level"):
            plot_state.normalize_authority_level(_FakeEnum.BAD, strict=True)
        with pytest.raises(ValueError, match="invalid authority level"):
            plot_state.normalize_authority_level("", strict=True)

    def test_plot_state_scientific_content_hash_preserved_across_authority_intersections(
        self,
    ) -> None:
        base_artifact = plot_state.build_plot_state_artifact(
            plot_id="plot-ps-1",
            run_id="run-ps-1",
            as_of="2026-08-21T00:00:00+00:00",
            availability="CURRENT_SPATIAL_ASSIMILATED",
            authority="PRODUCTION_ASSIMILATED",  # legacy alias normalized to PRODUCTION
            posterior={"root_zone_moisture": {"mean": 0.34, "sigma": 0.02}},
            support_ledger={},
            production_usable=True,
            current_spatial_assimilation=True,
            geometry_hash="geom-ps-1",
        )
        assert base_artifact["authority_level"] == "PRODUCTION"
        orig_sci_hash = base_artifact["scientific_content_hash"]
        assert orig_sci_hash == base_artifact["content_hash"]
        assert len(orig_sci_hash) == 64

        snapshot_before = copy.deepcopy(base_artifact)

        # 1. Production-allowed intersection preserves PRODUCTION & scientific_content_hash
        served_prod = plot_state.intersect_artifact_authority(
            base_artifact,
            production_allowed=True,
            scientific_production_usable=True,
        )
        assert served_prod["authority_level"] == "PRODUCTION"
        assert served_prod["served_authority_level"] == "PRODUCTION"
        assert served_prod["production_usable"] is True
        assert served_prod["served_production_usable"] is True
        assert served_prod["scientific_content_hash"] == orig_sci_hash
        assert len(served_prod["served_projection_hash"]) == 64

        # 2. Downgrade via production_allowed=False -> DIAGNOSTIC, scientific_content_hash UNCHANGED,
        #    served_projection_hash CHANGES
        served_diag = plot_state.intersect_artifact_authority(
            base_artifact,
            production_allowed=False,
            scientific_production_usable=True,
        )
        assert served_diag["authority_level"] == "DIAGNOSTIC"
        assert served_diag["served_authority_level"] == "DIAGNOSTIC"
        assert served_diag["production_usable"] is False
        assert served_diag["served_production_usable"] is False
        assert served_diag["scientific_content_hash"] == orig_sci_hash
        assert served_diag["served_projection_hash"] != served_prod["served_projection_hash"]

        # Caller dict must not have been mutated
        assert base_artifact == snapshot_before

        # 3. Empty posterior downgrades to NONE while STILL preserving scientific_content_hash
        empty_post_art = copy.deepcopy(base_artifact)
        empty_post_art["posterior"] = {}
        served_none = plot_state.intersect_artifact_authority(
            empty_post_art, production_allowed=True, scientific_production_usable=True
        )
        assert served_none["authority_level"] == "NONE"
        assert served_none["served_authority_level"] == "NONE"
        assert served_none["production_usable"] is False
        assert served_none["scientific_content_hash"] == orig_sci_hash
        assert served_none["served_projection_hash"] != served_prod["served_projection_hash"]

        # 4. ASMAEOutput.content_hash ignores volatile served_* fields on plot_state_artifact,
        #    while artifact_instance_hash distinguishes the two served_projection_hash projections
        out_prod = ASMAEOutput(
            plot_id="plot-ps-1",
            run_id="run-ps-1",
            generated_at=datetime(2026, 8, 21, 0, 0, tzinfo=timezone.utc),
            plot_state_artifact=served_prod,
            served_projection_hash=served_prod["served_projection_hash"],
        )
        out_diag_same_sci = ASMAEOutput(
            plot_id="plot-ps-1",
            run_id="run-ps-1",
            generated_at=datetime(2026, 8, 21, 0, 0, tzinfo=timezone.utc),
            plot_state_artifact=served_prod,
            served_projection_hash=served_diag["served_projection_hash"],
        )
        assert out_prod.content_hash() == out_diag_same_sci.content_hash()
        assert out_prod.artifact_instance_hash() != out_diag_same_sci.artifact_instance_hash()

        # 5. Legacy artifact lacking content_hash/scientific_content_hash gets deterministic hash
        #    invariant to run_id / generated_at / served_* keys
        legacy_a = {
            "plot_id": "plot-leg-1",
            "run_id": "run-a",
            "generated_at": "2026-08-21T00:00:00+00:00",
            "authority_level": "DIAGNOSTIC_ONLY",
            "posterior": {"canopy_vigor": {"mean": 0.55}},
            "served_authority_level": "NONE",
        }
        legacy_b = dict(
            legacy_a,
            run_id="run-b",
            generated_at="2026-08-22T00:00:00+00:00",
            served_authority_level="DIAGNOSTIC",
        )
        out_leg_a = plot_state.intersect_artifact_authority(legacy_a, production_allowed=False)
        out_leg_b = plot_state.intersect_artifact_authority(legacy_b, production_allowed=False)
        assert out_leg_a["authority_level"] == "DIAGNOSTIC"
        assert out_leg_a["scientific_content_hash"] == out_leg_b["scientific_content_hash"]

        # 6. build_plot_state_artifact rejects invalid or empty authority
        with pytest.raises(ValueError, match="explicit valid authority"):
            plot_state.build_plot_state_artifact(
                plot_id="plot-ps-1",
                run_id="run-ps-1",
                as_of="2026-08-21T00:00:00+00:00",
                availability="UNAVAILABLE",
                authority="NOT_A_REAL_AUTHORITY",
                posterior={},
                support_ledger={},
                production_usable=False,
                current_spatial_assimilation=False,
                geometry_hash="geom-ps-1",
            )


# =============================================================================
# V45-Wave1A Adversarial Falsification Cases (1)-(9)
# =============================================================================


class TestAdversarialCase1CrossScopeLeaseClaimToken:
    """Case (1): Cross-scope LeaseClaimToken rejected in canonical_worldline & plot_snapshot_store."""

    @staticmethod
    def _token_for(
        *,
        tenant_id: str,
        farm_id: str,
        plot_id: str,
        geometry_hash: str,
        namespace: str,
        generation: int = 5,
    ) -> LeaseClaimToken:
        return LeaseClaimToken(
            scope_key=DomainScopeKey(
                tenant_id=tenant_id,
                farm_id=farm_id,
                plot_id=plot_id,
                geometry_hash=geometry_hash,
                namespace=namespace,
            ),
            claim_token=f"claim-{tenant_id}-{farm_id}-{plot_id}-{geometry_hash}-{generation}",
            fencing_generation=generation,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        )

    @pytest.mark.parametrize(
        "wrong_dim",
        ["tenant", "farm", "plot", "geometry", "namespace"],
    )
    @pytest.mark.parametrize(
        "method_name",
        [
            "commit_event",
            "commit_asmae_result",
            "commit_acquisition_plan",
            "save_hydraulic_checkpoint",
            "advance_fencing_watermark",
        ],
    )
    def test_canonical_worldline_rejects_cross_scope_lease_token(
        self,
        worldline_svc: CanonicalWorldlineService,
        wrong_dim: str,
        method_name: str,
    ) -> None:
        tenant = "tenant-c1-a"
        farm = "farm-c1-a"
        plot = f"plot-c1-{method_name}-{wrong_dim}"
        geom = "geom-c1-alpha"
        ns = farm

        wrong_kwargs = {
            "tenant_id": "tenant-c1-other" if wrong_dim == "tenant" else tenant,
            "farm_id": "farm-c1-other" if wrong_dim == "farm" else farm,
            "plot_id": "plot-c1-other" if wrong_dim == "plot" else plot,
            "geometry_hash": "geom-c1-other" if wrong_dim == "geometry" else geom,
            "namespace": "default" if wrong_dim == "namespace" else ns,
            "generation": 5,
        }
        wrong_token = self._token_for(**wrong_kwargs)
        valid_token = self._token_for(
            tenant_id=tenant,
            farm_id=farm,
            plot_id=plot,
            geometry_hash=geom,
            namespace=ns,
            generation=5,
        )

        def _invoke(guard: Any, gen: Optional[int]) -> Dict[str, Any]:
            if method_name == "commit_event":
                return worldline_svc.commit_event(
                    plot_id=plot,
                    event_type="CURRENT_POSTERIOR_DIAGNOSTIC",
                    payload={"ok": True},
                    geometry_hash=geom,
                    effective_at="2026-08-21T00:00:00+00:00",
                    observation_or_valid_time="2026-08-21T00:00:00+00:00",
                    authority="DIAGNOSTIC",
                    tenant_id=tenant,
                    farm_id=farm,
                    namespace=ns,
                    fencing_guard=guard,
                    fencing_generation=gen,
                )
            if method_name == "commit_asmae_result":
                return worldline_svc.commit_asmae_result(
                    _asmae_worldline_result(plot_id=plot, farm_id=farm, content_hash="c1-ok"),
                    geometry_hash=geom,
                    tenant_id=tenant,
                    farm_id=farm,
                    namespace=ns,
                    fencing_guard=guard,
                    fencing_generation=gen,
                )
            if method_name == "commit_acquisition_plan":
                return worldline_svc.commit_acquisition_plan(
                    plot_id=plot,
                    geometry_hash=geom,
                    reason="c1_reason",
                    tenant_id=tenant,
                    farm_id=farm,
                    namespace=ns,
                    fencing_guard=guard,
                    fencing_generation=gen,
                )
            if method_name == "save_hydraulic_checkpoint":
                return worldline_svc.save_hydraulic_checkpoint(
                    plot_id=plot,
                    checkpoint_id="cp-c1-ok",
                    checkpoint_payload={"rzm": 0.33},
                    tenant_id=tenant,
                    farm_id=farm,
                    namespace=ns,
                    cycle_id="cycle-2026",
                    geometry_hash=geom,
                    fencing_guard=guard,
                    fencing_generation=gen,
                )
            assert method_name == "advance_fencing_watermark"
            return worldline_svc.advance_fencing_watermark(
                plot_id=plot,
                fencing_generation=gen if gen is not None else 5,
                tenant_id=tenant,
                farm_id=farm,
                namespace=ns,
                geometry_hash=geom,
                fencing_guard=guard,
            )

        # Direct wrong-scope LeaseClaimToken -> rejected
        with pytest.raises(LeaseLostError, match="lease_scope_mismatch"):
            _invoke(wrong_token, 5)

        # Callable guard returning wrong-scope LeaseClaimToken -> rejected
        with pytest.raises(LeaseLostError, match="lease_scope_mismatch"):
            _invoke(lambda: wrong_token, 5)

        # Callable guard returning mapping with wrong scope_hash -> rejected
        with pytest.raises(LeaseLostError, match="lease_scope_mismatch"):
            _invoke(
                lambda: {"fencing_generation": 5, "scope_hash": wrong_token.scope_hash},
                5,
            )

        # Verify rejected writes persisted nothing and did not create a watermark
        assert worldline_svc.load_all_events(plot, tenant_id=tenant, namespace=ns) == []
        assert (
            worldline_svc.load_latest_hydraulic_checkpoint(
                plot, tenant_id=tenant, namespace=ns, cycle_id="cycle-2026", geometry_hash=geom
            )
            is None
        )
        assert not worldline_svc._fencing_watermark_path(plot, tenant, ns).exists()

        # Matching scope LeaseClaimToken succeeds
        rec = _invoke(valid_token, 5)
        assert rec

    @pytest.mark.parametrize(
        "wrong_dim",
        ["tenant", "farm", "plot", "geometry", "namespace"],
    )
    def test_plot_snapshot_store_rejects_cross_scope_lease_token(
        self,
        isolated_plot_snapshot_store,
        wrong_dim: str,
    ) -> None:
        ns = PlotNamespace("tenant-ps-c1", "farm-ps-c1", f"plot-ps-c1-{wrong_dim}")
        geom = "geom-ps-c1-alpha"
        sid = f"ASMAE-SNAPSHOT-C1-{wrong_dim}"
        asmae_res, frontend = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id=sid)

        # Default publication scope namespace aligns with ns.farm_id (matching canonical_worldline)
        wrong_token = self._token_for(
            tenant_id="tenant-ps-other" if wrong_dim == "tenant" else ns.tenant_id,
            farm_id="farm-ps-other" if wrong_dim == "farm" else ns.farm_id,
            plot_id="plot-ps-other" if wrong_dim == "plot" else ns.plot_id,
            geometry_hash="geom-ps-other" if wrong_dim == "geometry" else geom,
            namespace="default" if wrong_dim == "namespace" else ns.farm_id,
            generation=4,
        )

        # Direct cross-scope token rejected
        with pytest.raises(LeaseLostError, match="lease_scope_mismatch"):
            plot_snapshot_store.publish_canonical_plot_snapshot(
                namespace=ns,
                geometry_hash=geom,
                snapshot_id=sid,
                asmae_result=asmae_res,
                frontend_payload=frontend,
                job_id=f"job-c1-{wrong_dim}",
                manifest_hash="manifest-diag-01",
                publication_authority="DIAGNOSTIC_ONLY",
                fencing_guard=wrong_token,
                fencing_generation=4,
            )

        # Callable guard returning cross-scope token / mapping rejected
        with pytest.raises(LeaseLostError, match="lease_scope_mismatch"):
            plot_snapshot_store.publish_canonical_plot_snapshot(
                namespace=ns,
                geometry_hash=geom,
                snapshot_id=sid,
                asmae_result=asmae_res,
                frontend_payload=frontend,
                job_id=f"job-c1-{wrong_dim}",
                manifest_hash="manifest-diag-01",
                publication_authority="DIAGNOSTIC_ONLY",
                fencing_guard=lambda: wrong_token,
                fencing_generation=4,
            )
        with pytest.raises(LeaseLostError, match="lease_scope_mismatch"):
            plot_snapshot_store.publish_canonical_plot_snapshot(
                namespace=ns,
                geometry_hash=geom,
                snapshot_id=sid,
                asmae_result=asmae_res,
                frontend_payload=frontend,
                job_id=f"job-c1-{wrong_dim}",
                manifest_hash="manifest-diag-01",
                publication_authority="DIAGNOSTIC_ONLY",
                fencing_guard=lambda: {
                    "fencing_generation": 4,
                    "scope_hash": wrong_token.scope_hash,
                },
                fencing_generation=4,
            )

        # Nothing published on disk
        assert not plot_snapshot_store._head_path(ns).exists()
        assert plot_snapshot_store.load_latest_plot_snapshot(ns, geom) is None

        # Valid same-scope token with exact sha256:-prefixed geometry_hash & ns.farm_id namespace succeeds
        prefixed_geom = f"sha256:{geom}"
        valid_token = self._token_for(
            tenant_id=ns.tenant_id,
            farm_id=ns.farm_id,
            plot_id=ns.plot_id,
            geometry_hash=prefixed_geom,
            namespace=ns.farm_id,
            generation=4,
        )
        head = plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=prefixed_geom,
            snapshot_id=sid,
            asmae_result=asmae_res,
            frontend_payload=frontend,
            job_id=f"job-c1-{wrong_dim}",
            manifest_hash="manifest-diag-01",
            publication_authority="DIAGNOSTIC_ONLY",
            fencing_guard=valid_token,
            fencing_generation=4,
        )
        assert head["snapshot_id"] == sid


class TestAdversarialCase2UnscopedExactAndCrossTenantImmutablePayload:
    """Case (2): Unscoped load_snapshot_exact rejected on scoped tenant-A node & tenant-B blocked in _immutable_asmae_payload."""

    def test_unscoped_and_partial_load_snapshot_exact_rejected_on_scoped_tenant_a_node(
        self, isolated_snapshot_store
    ) -> None:
        store = isolated_snapshot_store
        res_a = _snapshot_result(
            plot_id="plot-c2",
            tenant_id="tenant-a",
            farm_id="farm-a",
            content_hash="secret-tenant-a-hash",
        )
        ref_a = store.publish_latest_snapshot(
            res_a,
            context_hash="ctx-c2-a",
            geometry_hash="geom-c2-1",
            tenant_id="tenant-a",
            farm_id="farm-a",
            require_scoped=True,
        )
        sid_a = res_a["snapshot_id"]

        # Unscoped exact read (require_scoped=False, tenant_id=None, farm_id=None) MUST fail closed
        assert (
            store.load_snapshot_exact(
                plot_id="plot-c2",
                geometry_hash="geom-c2-1",
                snapshot_ref=ref_a,
                snapshot_id=sid_a,
                tenant_id=None,
                farm_id=None,
                require_scoped=False,
            )
            is None
        )
        # Partially scoped exact reads MUST ALSO fail closed
        assert (
            store.load_snapshot_exact(
                plot_id="plot-c2",
                geometry_hash="geom-c2-1",
                snapshot_ref=ref_a,
                tenant_id="tenant-a",
                farm_id=None,
                require_scoped=False,
            )
            is None
        )
        assert (
            store.load_snapshot_exact(
                plot_id="plot-c2",
                geometry_hash="geom-c2-1",
                snapshot_ref=ref_a,
                tenant_id=None,
                farm_id="farm-a",
                require_scoped=False,
            )
            is None
        )
        # Unscoped load_latest_snapshot cannot read tenant-A's scoped snapshot
        assert (
            store.load_latest_snapshot(
                "plot-c2",
                "geom-c2-1",
                tenant_id=None,
                farm_id=None,
                require_scoped=False,
            )
            is None
        )

        # Exact match for tenant-A succeeds
        loaded_a = store.load_snapshot_exact(
            plot_id="plot-c2",
            geometry_hash="geom-c2-1",
            snapshot_ref=ref_a,
            snapshot_id=sid_a,
            tenant_id="tenant-a",
            farm_id="farm-a",
            require_scoped=True,
        )
        assert loaded_a is not None and loaded_a["content_hash"] == "secret-tenant-a-hash"

    def test_tenant_b_blocked_in_immutable_asmae_payload_and_canonical_publish(
        self, isolated_plot_snapshot_store
    ) -> None:
        plot = "plot-c2-steal"
        geom = "geom-c2-steal"
        res_a = _snapshot_result(
            plot_id=plot,
            tenant_id="tenant-a",
            farm_id="farm-a",
            content_hash="tenant-a-science-secret",
        )
        ref_a = snapshot_store.publish_latest_snapshot(
            res_a,
            context_hash="ctx-c2-steal",
            geometry_hash=geom,
            tenant_id="tenant-a",
            farm_id="farm-a",
            require_scoped=True,
        )
        sid_a = res_a["snapshot_id"]

        # Attack 1: tenant-B passes a forged result pointing to tenant-A's snapshot_ref
        # with tenant_id/farm_id stripped from the dict (attempting to exploit legacy unscoped fallback)
        forged_unscoped_dict = {
            "plot_id": plot,
            "snapshot_id": sid_a,
            "snapshot_ref": ref_a,
            "content_hash": "tenant-a-science-secret",
        }
        for req_scoped in (False, True):
            with pytest.raises(
                ValueError, match="canonical publication immutable ASMAE source is unavailable"
            ):
                plot_snapshot_store._immutable_asmae_payload(
                    forged_unscoped_dict,
                    plot_id=plot,
                    geometry_hash=geom,
                    snapshot_id=sid_a,
                    tenant_id="tenant-b",
                    farm_id="farm-a",
                    require_scoped=req_scoped,
                )

        # Attack 2: tenant-B passes result dict still containing tenant-A's tenant_id / farm_id
        forged_with_tenant_a = dict(forged_unscoped_dict, tenant_id="tenant-a", farm_id="farm-a")
        with pytest.raises(ValueError, match="canonical publication tenant_id mismatch"):
            plot_snapshot_store._immutable_asmae_payload(
                forged_with_tenant_a,
                plot_id=plot,
                geometry_hash=geom,
                snapshot_id=sid_a,
                tenant_id="tenant-b",
                farm_id="farm-a",
                require_scoped=False,
            )
        with pytest.raises(ValueError, match="canonical publication farm_id mismatch"):
            plot_snapshot_store._immutable_asmae_payload(
                forged_with_tenant_a,
                plot_id=plot,
                geometry_hash=geom,
                snapshot_id=sid_a,
                tenant_id="tenant-a",
                farm_id="farm-b",
                require_scoped=False,
            )

        # Attack 3: End-to-end publish_canonical_plot_snapshot as tenant-B using tenant-A's ref
        ns_b = PlotNamespace("tenant-b", "farm-a", plot)
        asmae_b, fe_b = _diagnostic_plot_snapshot_bundle(ns=ns_b, snapshot_id=sid_a)
        asmae_b["snapshot_ref"] = ref_a
        with pytest.raises(ValueError, match="canonical publication immutable ASMAE source is unavailable"):
            plot_snapshot_store.publish_canonical_plot_snapshot(
                namespace=ns_b,
                geometry_hash=geom,
                snapshot_id=sid_a,
                asmae_result=asmae_b,
                frontend_payload=fe_b,
                job_id="job-steal-b",
                manifest_hash="manifest-diag-01",
                publication_authority="DIAGNOSTIC_ONLY",
                require_complete_scope=False,
            )
        assert not plot_snapshot_store._head_path(ns_b).exists()

        # Positive control 1: tenant-A legitimately loads its own scoped node
        payload_a = plot_snapshot_store._immutable_asmae_payload(
            forged_unscoped_dict,
            plot_id=plot,
            geometry_hash=geom,
            snapshot_id=sid_a,
            tenant_id="tenant-a",
            farm_id="farm-a",
            require_scoped=True,
        )
        assert payload_a["content_hash"] == "tenant-a-science-secret"
        assert payload_a["tenant_id"] == "tenant-a"

        # Positive control 2: genuinely legacy unscoped node works ONLY when require_scoped=False
        leg_res = _snapshot_result(plot_id=plot, content_hash="legacy-unscoped-hash")
        leg_ref = snapshot_store.publish_latest_snapshot(
            leg_res, context_hash="ctx-leg-c2", geometry_hash=geom, require_scoped=False
        )
        leg_sid = leg_res["snapshot_id"]
        leg_input = {"plot_id": plot, "snapshot_id": leg_sid, "snapshot_ref": leg_ref}
        leg_loaded = plot_snapshot_store._immutable_asmae_payload(
            leg_input,
            plot_id=plot,
            geometry_hash=geom,
            snapshot_id=leg_sid,
            tenant_id="tenant-a",
            farm_id="farm-a",
            require_scoped=False,
        )
        assert leg_loaded["content_hash"] == "legacy-unscoped-hash"
        with pytest.raises(ValueError, match="canonical publication immutable ASMAE source is unavailable"):
            plot_snapshot_store._immutable_asmae_payload(
                leg_input,
                plot_id=plot,
                geometry_hash=geom,
                snapshot_id=leg_sid,
                tenant_id="tenant-a",
                farm_id="farm-a",
                require_scoped=True,
            )


class TestAdversarialCase3WorldlineHydrateAndEligibleIsolation:
    """Case (3): canonical_worldline hydrate_context & latest_eligible_payload farm/geometry isolation on namespace='default'."""

    def test_hydrate_context_and_latest_eligible_payload_isolated_on_shared_default_namespace(
        self, worldline_svc: CanonicalWorldlineService
    ) -> None:
        tenant = "tenant-c3"
        plot = "plot-c3-shared"
        farm_a = "farm-c3-alpha"
        farm_b = "farm-c3-beta"
        farm_empty = "farm-c3-empty"
        geom_a = "geom-c3-aaaa1111"
        geom_b = "geom-c3-bbbb2222"

        combos = [
            (farm_a, geom_a, "arch-fa-ga", "wheat", "lin-fa-ga"),
            (farm_b, geom_a, "arch-fb-ga", "citrus", "lin-fb-ga"),
            (farm_a, geom_b, "arch-fa-gb", "olive", "lin-fa-gb"),
        ]
        committed_ids: Dict[tuple[str, str, str], str] = {}
        for f_id, g_hash, arch_tag, crop_name, lin_id in combos:
            ev_arch = worldline_svc.commit_event(
                plot_id=plot,
                event_type="ARCHIVE_POSTERIOR_VALIDATED",
                payload={
                    "archive_posterior": {"geometry_hash": g_hash, "tag": arch_tag},
                    "historical_metrics": {"tag": arch_tag},
                },
                geometry_hash=g_hash,
                effective_at="2026-08-10T00:00:00+00:00",
                observation_or_valid_time="2026-08-10T00:00:00+00:00",
                authority="PRODUCTION",
                tenant_id=tenant,
                farm_id=f_id,
                namespace="default",
            )
            ev_crop = worldline_svc.commit_event(
                plot_id=plot,
                event_type="CROP_POSTERIOR",
                payload={
                    "crop_posterior": {"crop": crop_name, "lineage_id": lin_id},
                    "content_hash": f"ch-{lin_id}",
                },
                geometry_hash=g_hash,
                effective_at="2026-08-11T00:00:00+00:00",
                observation_or_valid_time="2026-08-11T00:00:00+00:00",
                authority="DIAGNOSTIC",
                tenant_id=tenant,
                farm_id=f_id,
                namespace="default",
            )
            committed_ids[(f_id, g_hash, "arch")] = ev_arch["event_id"]
            committed_ids[(f_id, g_hash, "crop")] = ev_crop["event_id"]

        t_query = "2026-08-20T00:00:00+00:00"
        k_query = "2099-01-01T00:00:00+00:00"

        # 1. latest_eligible_payload isolates per (farm_id, geometry_hash) including sha256: prefix
        for f_id, g_hash, arch_tag, crop_name, _ in combos:
            arch_res = worldline_svc.latest_eligible_payload(
                plot,
                "ARCHIVE_POSTERIOR_VALIDATED",
                valid_time_T=t_query,
                knowledge_cutoff_K=k_query,
                tenant_id=tenant,
                namespace="default",
                farm_id=f_id,
                geometry_hash=f"sha256:{g_hash}",
            )
            crop_res = worldline_svc.latest_eligible_payload(
                plot,
                "CROP_POSTERIOR",
                valid_time_T=t_query,
                knowledge_cutoff_K=k_query,
                tenant_id=tenant,
                namespace="default",
                farm_id=f_id,
                geometry_hash=g_hash,
            )
            assert arch_res is not None and arch_res["archive_posterior"]["tag"] == arch_tag
            assert crop_res is not None and crop_res["crop_posterior"]["crop"] == crop_name

        # Empty farm and explicit unscoped farm_id="" MUST NEVER leak farm_a or farm_b
        assert (
            worldline_svc.latest_eligible_payload(
                plot,
                "CROP_POSTERIOR",
                valid_time_T=t_query,
                knowledge_cutoff_K=k_query,
                tenant_id=tenant,
                namespace="default",
                farm_id=farm_empty,
                geometry_hash=geom_a,
            )
            is None
        )
        assert (
            worldline_svc.latest_eligible_payload(
                plot,
                "CROP_POSTERIOR",
                valid_time_T=t_query,
                knowledge_cutoff_K=k_query,
                tenant_id=tenant,
                namespace="default",
                farm_id="",
                geometry_hash=geom_a,
            )
            is None
        )

        # 2. hydrate_context in dual-clock bitemporal replay mode
        for f_id, g_hash, arch_tag, crop_name, lin_id in combos:
            ctx = {
                "tenant_id": tenant,
                "farm_id": f_id,
                "worldline_namespace": "default",
                "geometry_hash": g_hash,
            }
            hydrated = worldline_svc.hydrate_context(
                plot, ctx, valid_time_T=t_query, knowledge_cutoff_K=k_query
            )
            assert hydrated["archive_posterior"]["tag"] == arch_tag
            assert hydrated["crop_posterior"]["crop"] == crop_name
            assert hydrated["crop_lineage_id"] == lin_id
            assert hydrated["worldline_archive_event_id"] == committed_ids[(f_id, g_hash, "arch")]
            assert hydrated["worldline_crop_event_id"] == committed_ids[(f_id, g_hash, "crop")]
            receipt_ids = {
                item["event_id"]
                for item in hydrated["bitemporal_replay_receipt"]["selected_evidence_set"]
            }
            assert receipt_ids == {
                committed_ids[(f_id, g_hash, "arch")],
                committed_ids[(f_id, g_hash, "crop")],
            }

        # Empty farm in replay mode MUST NOT inherit farm_a/farm_b via namespace='default' fallback
        ctx_empty_replay = {
            "tenant_id": tenant,
            "plot_namespace": PlotNamespace(tenant, farm_empty, plot),
            "worldline_namespace": "default",
            "geometry_hash": geom_a,
        }
        hydrated_empty_replay = worldline_svc.hydrate_context(
            plot, ctx_empty_replay, valid_time_T=t_query, knowledge_cutoff_K=k_query
        )
        assert "archive_posterior" not in hydrated_empty_replay
        assert "crop_posterior" not in hydrated_empty_replay
        assert hydrated_empty_replay["bitemporal_replay_receipt"]["selected_evidence_set"] == []

        # 3. hydrate_context in live forward assimilation mode
        for f_id, g_hash, arch_tag, crop_name, lin_id in combos:
            ctx_live = {
                "tenant_id": tenant,
                "farm_id": f_id,
                "worldline_namespace": "default",
                "geometry_hash": g_hash,
            }
            hydrated_live = worldline_svc.hydrate_context(plot, ctx_live)
            assert hydrated_live["archive_posterior"]["tag"] == arch_tag
            assert hydrated_live["crop_posterior"]["crop"] == crop_name
            assert hydrated_live["crop_lineage_id"] == lin_id

        ctx_empty_live = {
            "tenant_id": tenant,
            "farm_id": farm_empty,
            "worldline_namespace": "default",
            "geometry_hash": geom_a,
        }
        hydrated_empty_live = worldline_svc.hydrate_context(plot, ctx_empty_live)
        assert "archive_posterior" not in hydrated_empty_live
        assert "crop_posterior" not in hydrated_empty_live


class TestAdversarialCase4AuthorityRejectionAcrossAllPaths:
    """Case (4): DIAGNOSTIC_ONLY/CONTAINED_PROPOSAL rejection in resolve_publication_authority, reconcile_publication_ledger_and_head, AND historical load_and_validate_plot_snapshot_by_id."""

    @pytest.mark.parametrize("authority", ["DIAGNOSTIC_ONLY", "CONTAINED_PROPOSAL"])
    def test_resolve_publication_authority_rejects_all_illegal_numerical_vectors(
        self, authority: str
    ) -> None:
        states = {"root_zone_moisture": 0.36}
        sigmas = {"root_zone_moisture": 0.02}
        vec_hash = compute_asmae_vector_numerical_hash(states, sigmas)
        num_rec = {"states": states, "sigmas": sigmas, "numerical_vector_hash": vec_hash}

        illegal_cases = [
            ({"claims_numerical_authority": True}, {}),
            ({}, {"claims_numerical_authority": True}),
            ({"numerical_authority_claimed": True}, {}),
            ({}, {"asmae_numerical_digest": vec_hash}),
            ({}, {"state_means": states}),
            ({}, {"asmae_posterior_numerical_record": num_rec}),
            ({}, {"asmae": {"asmae_numerical_digest": vec_hash}}),
            ({}, {"asmae": {"state_means": states}}),
            ({}, {"asmae": {"asmae_posterior_numerical_record": num_rec}}),
            ({"asmae_posterior_numerical_record": num_rec}, {}),
            ({"asmae_proof": {"numerical_vector_hash": vec_hash}}, {}),
            ({"scientific_evidence_lineage": {"asmae_posterior_vector_hash": vec_hash}}, {}),
        ]
        for fe, sci in illegal_cases:
            with pytest.raises(ValueError, match="contradicts"):
                plot_snapshot_store.resolve_publication_authority(
                    publication_authority=authority,
                    frontend_payload=fe,
                    scientific_result=sci,
                )

        # Implicit claims_numerical_authority=False with illegal numerical evidence also rejected
        with pytest.raises(ValueError, match="Contradictory evidence"):
            plot_snapshot_store.resolve_publication_authority(
                publication_authority=None,
                frontend_payload={
                    "claims_numerical_authority": False,
                    "asmae_proof": {"numerical_vector_hash": vec_hash},
                },
                scientific_result={},
            )

        # Clean payloads resolve to the declared non-certified authority
        assert (
            plot_snapshot_store.resolve_publication_authority(
                publication_authority=authority,
                frontend_payload={"claims_numerical_authority": False},
                scientific_result={"claims_numerical_authority": False},
            )
            == authority
        )

    @pytest.mark.parametrize("authority", ["DIAGNOSTIC_ONLY", "CONTAINED_PROPOSAL"])
    @pytest.mark.parametrize(
        "tamper_kind",
        ["node_state_means", "proof_vector_hash", "frontend_numerical_record"],
    )
    def test_reconcile_publication_ledger_and_head_blocks_tampered_noncertified_tip(
        self,
        isolated_plot_snapshot_store,
        authority: str,
        tamper_kind: str,
    ) -> None:
        ns = PlotNamespace("tenant-c4-rec", "farm-c4-rec", f"plot-rec-{authority.lower()}-{tamper_kind}")
        geom = "geom-c4-rec"
        directory = plot_snapshot_store._plot_dir(ns)
        head_path = plot_snapshot_store._head_path(ns)

        # 1. Publish clean snapshot 1 and preserve head_1 bytes
        sid_1 = f"ASMAE-SNAPSHOT-REC1-{authority[:4]}-{tamper_kind[:6]}"
        a1, f1 = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id=sid_1, publication_authority=authority)
        plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom,
            snapshot_id=sid_1,
            asmae_result=a1,
            frontend_payload=f1,
            job_id="job-rec-1",
            manifest_hash="manifest-diag-01",
            publication_authority=authority,
        )
        head_1_bytes = head_path.read_bytes()

        # 2. Publish clean snapshot 2, then adversarially tamper & re-seal snapshot 2 + commits.jsonl
        sid_2 = f"ASMAE-SNAPSHOT-REC2-{authority[:4]}-{tamper_kind[:6]}"
        a2, f2 = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id=sid_2, publication_authority=authority)
        plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom,
            snapshot_id=sid_2,
            asmae_result=a2,
            frontend_payload=f2,
            job_id="job-rec-2",
            manifest_hash="manifest-diag-01",
            publication_authority=authority,
            allow_overwrite=True,
        )

        # Positive control: BEFORE tampering, a clean ledger tip sid_2 DOES reconcile over stale head_1
        head_path.write_bytes(head_1_bytes)
        plot_snapshot_store.clear_canonical_snapshot_cache()
        reconciled_clean = plot_snapshot_store.reconcile_publication_ledger_and_head(directory, ns)
        assert reconciled_clean is not None and reconciled_clean["snapshot_id"] == sid_2

        states = {"root_zone_moisture": 0.39}
        sigmas = {"root_zone_moisture": 0.02}
        vec_hash = compute_asmae_vector_numerical_hash(states, sigmas)

        def _mut_node(node: Dict[str, Any]) -> None:
            if tamper_kind == "node_state_means":
                node.setdefault("asmae", {})["state_means"] = states

        def _mut_pub(pub: Dict[str, Any]) -> None:
            fe = pub["frontend_payload"]
            if tamper_kind == "proof_vector_hash":
                fe.setdefault("asmae_proof", {})["numerical_vector_hash"] = vec_hash
            elif tamper_kind == "frontend_numerical_record":
                fe["asmae_posterior_numerical_record"] = {
                    "states": states,
                    "sigmas": sigmas,
                    "numerical_vector_hash": vec_hash,
                }

        _reseal_plot_snapshot_on_disk(
            ns,
            sid_2,
            "job-rec-2",
            mutate_node=_mut_node,
            mutate_publication=_mut_pub,
            update_head=False,
        )
        # Simulate crash after commits.jsonl fsync of sid_2 before head.json replacement
        head_path.write_bytes(head_1_bytes)
        plot_snapshot_store.clear_canonical_snapshot_cache()

        # Ledger itself is cryptographically valid, yet reconcile MUST refuse to promote sid_2
        ledger_ok, records, err = plot_snapshot_store.validate_publication_commit_ledger(directory)
        assert ledger_ok is True and err is None and records[-1]["snapshot_id"] == sid_2

        reconciled = plot_snapshot_store.reconcile_publication_ledger_and_head(directory, ns)
        assert reconciled is not None
        assert reconciled["snapshot_id"] == sid_1
        persisted_head = json.loads(head_path.read_text(encoding="utf-8"))
        assert persisted_head["snapshot_id"] == sid_1

        # Genesis crash recovery (no head.json): reconcile MUST return None and NOT create head.json
        head_path.unlink()
        assert plot_snapshot_store.reconcile_publication_ledger_and_head(directory, ns) is None
        assert not head_path.exists()

    @pytest.mark.parametrize("authority", ["DIAGNOSTIC_ONLY", "CONTAINED_PROPOSAL"])
    @pytest.mark.parametrize(
        "tamper_kind",
        [
            "inject_node_state_means",
            "inject_node_numerical_digest",
            "inject_proof_numerical_vector_hash",
            "inject_lineage_vector_hash",
            "inject_frontend_numerical_record",
        ],
    )
    def test_historical_load_and_validate_plot_snapshot_by_id_rejects_noncertified_illegal_numericals(
        self,
        isolated_plot_snapshot_store,
        authority: str,
        tamper_kind: str,
    ) -> None:
        """Exercises the strictly historical (non-head) branch of load_and_validate_plot_snapshot_by_id."""
        ns = PlotNamespace("tenant-c4-hist", "farm-c4-hist", f"plot-hist-{authority.lower()}-{tamper_kind}")
        geom = "geom-c4-hist"
        sid_hist = f"ASMAE-SNAPSHOT-HIST-{authority[:4]}-{tamper_kind[:8]}"
        sid_head = f"ASMAE-SNAPSHOT-HEAD-{authority[:4]}-{tamper_kind[:8]}"
        job_hist = f"job-hist-{tamper_kind}"
        job_head = f"job-head-{tamper_kind}"

        # 1. Publish sid_hist, then supersede with clean sid_head so sid_hist is strictly historical
        a_hist, f_hist = _diagnostic_plot_snapshot_bundle(
            ns=ns, snapshot_id=sid_hist, publication_authority=authority
        )
        plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom,
            snapshot_id=sid_hist,
            asmae_result=a_hist,
            frontend_payload=f_hist,
            job_id=job_hist,
            manifest_hash="manifest-diag-01",
            publication_authority=authority,
        )
        a_head, f_head = _diagnostic_plot_snapshot_bundle(
            ns=ns, snapshot_id=sid_head, publication_authority=authority
        )
        plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom,
            snapshot_id=sid_head,
            asmae_result=a_head,
            frontend_payload=f_head,
            job_id=job_head,
            manifest_hash="manifest-diag-01",
            publication_authority=authority,
            allow_overwrite=True,
        )

        # 2. Adversarially tamper & re-seal ONLY historical sid_hist while keeping head at sid_head
        states = {"root_zone_moisture": 0.42, "canopy_vigor": 0.61}
        sigmas = {"root_zone_moisture": 0.015, "canopy_vigor": 0.025}
        vec_hash = compute_asmae_vector_numerical_hash(states, sigmas)

        def _mut_node(node: Dict[str, Any]) -> None:
            if tamper_kind == "inject_node_state_means":
                node.setdefault("asmae", {})["state_means"] = states
            elif tamper_kind == "inject_node_numerical_digest":
                node.setdefault("asmae", {})["asmae_numerical_digest"] = vec_hash

        def _mut_pub(pub: Dict[str, Any]) -> None:
            fe = pub["frontend_payload"]
            if tamper_kind == "inject_proof_numerical_vector_hash":
                fe.setdefault("asmae_proof", {})["numerical_vector_hash"] = vec_hash
            elif tamper_kind == "inject_lineage_vector_hash":
                fe.setdefault("scientific_evidence_lineage", {})[
                    "asmae_posterior_vector_hash"
                ] = vec_hash
            elif tamper_kind == "inject_frontend_numerical_record":
                fe["asmae_posterior_numerical_record"] = {
                    "states": states,
                    "sigmas": sigmas,
                    "numerical_vector_hash": vec_hash,
                }

        _reseal_plot_snapshot_on_disk(
            ns, sid_hist, job_hist, mutate_node=_mut_node, mutate_publication=_mut_pub, update_head=True
        )

        # Confirm current head is still clean sid_head (so by_id MUST take the historical code path)
        latest = plot_snapshot_store.load_latest_plot_snapshot(ns, geom, force_verify=True)
        assert latest is not None and latest["snapshot_id"] == sid_head
        assert latest["validation"]["bindingValid"] is True

        # 3. Historical load_and_validate_plot_snapshot_by_id MUST fail closed on illegal numericals
        hist_loaded = plot_snapshot_store.load_and_validate_plot_snapshot_by_id(
            snapshot_id=sid_hist, namespace=ns
        )
        assert hist_loaded is not None
        assert hist_loaded.get("historical") is True
        val = hist_loaded["validation"]
        assert val["nodeValid"] is True
        assert val["publicationValid"] is True
        assert val["receiptValid"] is True
        assert val["authorityAgreementValid"] is False
        assert val["nodeAgreementValid"] is False
        assert val["numericalBindingValid"] is False
        assert val["bindingValid"] is False
        assert val["contractValid"] is False
        assert hist_loaded["scientific_authority_certified"] is False
        assert hist_loaded["scientific_publication_authorized"] is False
        assert hist_loaded["contract_validation"]["authority_agreement_valid"] is False
        assert (
            hist_loaded["contract_validation"]["derived_publication_status"]
            == "INVALID_AUTHORITY_CONTAINMENT"
        )
        admission = plot_snapshot_store.evaluate_snapshot_admission(hist_loaded, ns)
        assert admission["is_valid"] is False
        assert admission["quarantined"] is True
        assert "authorityAgreementValid" in admission["invalid_integrity_flags"]


class TestAdversarialCase5LoadLatestPlotSnapshotValidTime:
    """Case (5): load_latest_plot_snapshot valid_time validation across cold, cached, replay, and missing-time snapshots."""

    def test_valid_time_matching_mismatch_malformed_and_cache_isolation(
        self, isolated_plot_snapshot_store
    ) -> None:
        ns = PlotNamespace("tenant-c5", "farm-c5", "plot-c5-vt")
        geom = "geom-c5-vt"
        sid = "ASMAE-SNAPSHOT-C5-VT1"
        asmae_res, frontend = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id=sid)
        asmae_res["plot_state_artifact"] = {"as_of": "2026-08-15T00:00:00+00:00"}
        frontend["observation_window"] = {"start": "2026-08-01", "end": "2026-08-15"}

        plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom,
            snapshot_id=sid,
            asmae_result=asmae_res,
            frontend_payload=frontend,
            job_id="job-c5-vt1",
            manifest_hash="manifest-diag-01",
            publication_authority="DIAGNOSTIC_ONLY",
        )

        # Matching valid_time representations (ISO, Z, datetime, date-only) all succeed
        for good_vt in (
            "2026-08-15T00:00:00+00:00",
            "2026-08-15T00:00:00Z",
            datetime(2026, 8, 15, 0, 0, tzinfo=timezone.utc),
            "2026-08-15",
        ):
            loaded = plot_snapshot_store.load_latest_plot_snapshot(
                ns, geom, valid_time=good_vt, force_verify=False
            )
            assert loaded is not None and loaded["snapshot_id"] == sid

        # Mismatched, out-of-window, or malformed valid_time MUST fail closed (both cached and force_verify)
        for bad_vt in (
            "2026-08-14T00:00:00+00:00",
            "2026-08-16T00:00:00+00:00",
            "2026-07-15T00:00:00+00:00",
            "not-a-timestamp",
            "",
        ):
            assert (
                plot_snapshot_store.load_latest_plot_snapshot(
                    ns, geom, valid_time=bad_vt, force_verify=False
                )
                is None
            )
            assert (
                plot_snapshot_store.load_latest_plot_snapshot(
                    ns, geom, valid_time=bad_vt, force_verify=True
                )
                is None
            )

    def test_valid_time_with_bitemporal_replay_receipt_and_unobserved_time_fail_closed(
        self, isolated_plot_snapshot_store
    ) -> None:
        # 1. Snapshot with bitemporal_replay_receipt.query_parameters.observation_valid_time
        ns_rr = PlotNamespace("tenant-c5", "farm-c5", "plot-c5-rr")
        geom = "geom-c5-rr"
        sid_rr = "ASMAE-SNAPSHOT-C5-RR"
        a_rr, f_rr = _diagnostic_plot_snapshot_bundle(ns=ns_rr, snapshot_id=sid_rr)
        digest = "sha256:" + ("a" * 64)
        a_rr["bitemporal_replay_receipt"] = {
            "evidence_set_digest": digest,
            "query_parameters": {
                "observation_valid_time": "2026-08-20T12:00:00+00:00",
                "knowledge_cutoff_time": "2026-08-21T00:00:00+00:00",
            },
        }
        plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns_rr,
            geometry_hash=geom,
            snapshot_id=sid_rr,
            asmae_result=a_rr,
            frontend_payload=f_rr,
            job_id="job-c5-rr",
            manifest_hash="manifest-diag-01",
            publication_authority="DIAGNOSTIC_ONLY",
        )
        assert (
            plot_snapshot_store.load_latest_plot_snapshot(
                ns_rr, geom, valid_time="2026-08-20T12:00:00Z"
            )
            is not None
        )
        assert (
            plot_snapshot_store.load_latest_plot_snapshot(
                ns_rr, geom, valid_time="2026-08-20T13:00:00Z"
            )
            is None
        )

        # 2. Snapshot with NO observed valid_time / as_of / observation_window fails closed when valid_time is requested
        ns_notime = PlotNamespace("tenant-c5", "farm-c5", "plot-c5-notime")
        sid_nt = "ASMAE-SNAPSHOT-C5-NT"
        a_nt, f_nt = _diagnostic_plot_snapshot_bundle(ns=ns_notime, snapshot_id=sid_nt)
        plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns_notime,
            geometry_hash="geom-c5-nt",
            snapshot_id=sid_nt,
            asmae_result=a_nt,
            frontend_payload=f_nt,
            job_id="job-c5-nt",
            manifest_hash="manifest-diag-01",
            publication_authority="DIAGNOSTIC_ONLY",
        )
        assert plot_snapshot_store.load_latest_plot_snapshot(ns_notime, "geom-c5-nt") is not None
        assert (
            plot_snapshot_store.load_latest_plot_snapshot(
                ns_notime, "geom-c5-nt", valid_time="2026-08-20T00:00:00+00:00"
            )
            is None
        )


class TestAdversarialCase6HTMatrixSidecarWriteFailureRollback:
    """Case (6): cache.save_ht_matrix_artifact simulated sidecar write failure preserving valid v1 artifact."""

    def test_sidecar_write_failure_preserves_valid_v1_csr_and_dense_artifacts(
        self, isolated_cache
    ) -> None:
        root, operators_dir = isolated_cache
        csr_v1 = sp.csr_matrix(np.array([[1.5, 0.0], [0.0, 4.25]], dtype=np.float64))
        csr_v2 = sp.csr_matrix(np.array([[9.0, 8.0], [7.0, 6.0]], dtype=np.float64))

        scope = {
            "tenant_id": "tenant-c6",
            "farm_id": "farm-c6",
            "plot_id": "plot-c6",
            "geometry_hash": "geom-c6",
        }
        rel_v1 = cache.save_ht_matrix_artifact("op_sidecar_rb", csr_v1, **scope)
        assert rel_v1 != ""
        full_path = root / rel_v1
        meta_path = Path(f"{full_path}.meta.json")
        v1_npz_bytes = full_path.read_bytes()
        v1_meta_bytes = meta_path.read_bytes()

        # Simulate sidecar write failure AFTER os.replace has overwritten full_path with v2
        with patch.object(
            cache, "_atomic_json_write", side_effect=OSError("simulated sidecar write failure")
        ):
            rel_v2 = cache.save_ht_matrix_artifact("op_sidecar_rb", csr_v2, **scope)

        assert rel_v2 == ""
        # Rollback MUST preserve exact v1 .npz and .meta.json bytes and verification status
        assert full_path.read_bytes() == v1_npz_bytes
        assert meta_path.read_bytes() == v1_meta_bytes
        assert cache.verify_ht_matrix_artifact(
            rel_v1, operator_id="op_sidecar_rb", expected_shape=(2, 2), **scope
        )
        np.testing.assert_allclose(sp.load_npz(full_path).toarray(), csr_v1.toarray())
        assert list(operators_dir.rglob("*.tmp")) == []
        assert list(operators_dir.rglob("*.lock")) == []

        # Fresh write (no prior v1) with simulated sidecar write failure MUST leave no orphan .npz
        with patch.object(
            cache, "_atomic_json_write", side_effect=OSError("simulated fresh sidecar failure")
        ):
            rel_fresh = cache.save_ht_matrix_artifact("op_sidecar_fresh_fail", csr_v2, **scope)

        assert rel_fresh == ""
        assert list(operators_dir.rglob("*op_sidecar_fresh_fail*")) == []
        assert list(operators_dir.rglob("*.tmp")) == []
        assert list(operators_dir.rglob("*.lock")) == []


class TestAdversarialCase7SnapshotStoreContradictoryScope:
    """Case (7): snapshot_store contradictory tenant_id/farm_id rejection."""

    def test_contradictory_explicit_result_and_plot_namespace_scope_rejected(
        self, isolated_snapshot_store
    ) -> None:
        store = isolated_snapshot_store

        # 1. Explicit tenant_id contradicts result["tenant_id"]
        res_ta = _snapshot_result(
            plot_id="plot-c7", tenant_id="tenant-a", farm_id="farm-a", content_hash="c7-1"
        )
        with pytest.raises(store.SnapshotIntegrityError, match="contradictory_tenant_id"):
            store.compute_snapshot_id(
                res_ta, geometry_hash="geom-c7", tenant_id="tenant-b", farm_id="farm-a"
            )
        with pytest.raises(store.SnapshotIntegrityError, match="contradictory_tenant_id"):
            store.publish_latest_snapshot(
                res_ta,
                context_hash="ctx-c7",
                geometry_hash="geom-c7",
                tenant_id="tenant-b",
                farm_id="farm-a",
                require_scoped=True,
            )

        # 2. Explicit farm_id contradicts result["farm_id"]
        with pytest.raises(store.SnapshotIntegrityError, match="contradictory_farm_id"):
            store.compute_snapshot_id(
                res_ta, geometry_hash="geom-c7", tenant_id="tenant-a", farm_id="farm-b"
            )
        with pytest.raises(store.SnapshotIntegrityError, match="contradictory_farm_id"):
            store.publish_latest_snapshot(
                res_ta,
                context_hash="ctx-c7",
                geometry_hash="geom-c7",
                tenant_id="tenant-a",
                farm_id="farm-b",
                require_scoped=True,
            )

        # 3. result["tenant_id"] / result["farm_id"] contradicts result["plot_namespace"] (dict & dataclass)
        res_ns_bad_t = dict(
            res_ta,
            plot_namespace={"tenant_id": "tenant-evil", "farm_id": "farm-a", "plot_id": "plot-c7"},
        )
        with pytest.raises(store.SnapshotIntegrityError, match="contradictory_tenant_id"):
            store.publish_latest_snapshot(
                res_ns_bad_t, context_hash="ctx-c7", geometry_hash="geom-c7"
            )

        res_ns_bad_f = dict(
            res_ta,
            plot_namespace=PlotNamespace("tenant-a", "farm-evil", "plot-c7"),
        )
        with pytest.raises(store.SnapshotIntegrityError, match="contradictory_farm_id"):
            store.publish_latest_snapshot(
                res_ns_bad_f, context_hash="ctx-c7", geometry_hash="geom-c7"
            )

        # 4. Explicit tenant_id/farm_id contradicts result["plot_namespace"] when top-level keys absent
        res_only_ns = _snapshot_result(plot_id="plot-c7", content_hash="c7-only-ns")
        res_only_ns["plot_namespace"] = PlotNamespace("tenant-a", "farm-a", "plot-c7")
        with pytest.raises(store.SnapshotIntegrityError, match="contradictory_tenant_id"):
            store.compute_snapshot_id(
                res_only_ns, geometry_hash="geom-c7", tenant_id="tenant-b", farm_id="farm-a"
            )
        with pytest.raises(store.SnapshotIntegrityError, match="contradictory_farm_id"):
            store.compute_snapshot_id(
                res_only_ns, geometry_hash="geom-c7", tenant_id="tenant-a", farm_id="farm-b"
            )

        # 5. Tampered on-disk envelope with contradictory envelope vs result tenant/farm fails closed on read
        good_res = _snapshot_result(
            plot_id="plot-c7-disk", tenant_id="tenant-a", farm_id="farm-a", content_hash="c7-disk"
        )
        ref = store.publish_latest_snapshot(
            good_res,
            context_hash="ctx-c7-disk",
            geometry_hash="geom-c7-disk",
            tenant_id="tenant-a",
            farm_id="farm-a",
            require_scoped=True,
        )
        node_path = Path(ref)
        env = json.loads(node_path.read_text(encoding="utf-8"))
        env["result"]["tenant_id"] = "tenant-tampered"
        node_path.write_text(json.dumps(env), encoding="utf-8")
        assert (
            store.load_snapshot_exact(
                plot_id="plot-c7-disk",
                geometry_hash="geom-c7-disk",
                snapshot_ref=ref,
                tenant_id="tenant-a",
                farm_id="farm-a",
                require_scoped=True,
            )
            is None
        )


class TestAdversarialCase8HydraulicCheckpointIsolationAndSha256ScopedHeads:
    """Case (8): Hydraulic checkpoint cross-farm isolation & sha256:-prefixed geometry_hash scoped_heads."""

    def test_hydraulic_checkpoint_cross_farm_same_checkpoint_id_and_cas_isolation(
        self, worldline_svc: CanonicalWorldlineService
    ) -> None:
        tenant = "tenant-c8"
        plot = "plot-c8-hyd"
        farm_a = "farm-c8-alpha"
        farm_b = "farm-c8-beta"
        farm_c = "farm-c8-empty"
        cycle = "cycle-2026"
        geom = "geom-c8-1111"

        # Both farms save IDENTICAL checkpoint_id on shared namespace="default" -> no collision!
        cp_a1 = worldline_svc.save_hydraulic_checkpoint(
            plot_id=plot,
            checkpoint_id="cp-shared-001",
            checkpoint_payload={"rzm": 0.21, "owner": "A"},
            tenant_id=tenant,
            farm_id=farm_a,
            namespace="default",
            cycle_id=cycle,
            geometry_hash=geom,
        )
        cp_b1 = worldline_svc.save_hydraulic_checkpoint(
            plot_id=plot,
            checkpoint_id="cp-shared-001",
            checkpoint_payload={"rzm": 0.48, "owner": "B"},
            tenant_id=tenant,
            farm_id=farm_b,
            namespace="default",
            cycle_id=cycle,
            geometry_hash=geom,
        )
        assert cp_a1["farm_id"] == farm_a
        assert cp_b1["farm_id"] == farm_b

        path_a = worldline_svc._hydraulic_checkpoint_path(
            plot, "cp-shared-001", tenant, "default", farm_id=farm_a
        )
        path_b = worldline_svc._hydraulic_checkpoint_path(
            plot, "cp-shared-001", tenant, "default", farm_id=farm_b
        )
        assert path_a != path_b and path_a.exists() and path_b.exists()

        # CAS advances independently per farm
        cp_a2 = worldline_svc.save_hydraulic_checkpoint(
            plot_id=plot,
            checkpoint_id="cp-next-a",
            checkpoint_payload={"rzm": 0.29, "owner": "A2"},
            tenant_id=tenant,
            farm_id=farm_a,
            namespace="default",
            cycle_id=cycle,
            geometry_hash=geom,
            expected_predecessor_head="cp-shared-001",
        )
        assert cp_a2["predecessor_head"] == "cp-shared-001"

        # Farm B's predecessor is STILL "cp-shared-001" (not polluted by Farm A's "cp-next-a")
        with pytest.raises(ConcurrencyConflictError):
            worldline_svc.save_hydraulic_checkpoint(
                plot_id=plot,
                checkpoint_id="cp-bad-b",
                checkpoint_payload={"rzm": 0.99},
                tenant_id=tenant,
                farm_id=farm_b,
                namespace="default",
                cycle_id=cycle,
                geometry_hash=geom,
                expected_predecessor_head="cp-next-a",
            )
        cp_b2 = worldline_svc.save_hydraulic_checkpoint(
            plot_id=plot,
            checkpoint_id="cp-next-b",
            checkpoint_payload={"rzm": 0.52, "owner": "B2"},
            tenant_id=tenant,
            farm_id=farm_b,
            namespace="default",
            cycle_id=cycle,
            geometry_hash=geom,
            expected_predecessor_head="cp-shared-001",
        )
        assert cp_b2["predecessor_head"] == "cp-shared-001"

        loaded_a = worldline_svc.load_latest_hydraulic_checkpoint(
            plot, tenant_id=tenant, namespace="default", farm_id=farm_a, cycle_id=cycle, geometry_hash=geom
        )
        loaded_b = worldline_svc.load_latest_hydraulic_checkpoint(
            plot, tenant_id=tenant, namespace="default", farm_id=farm_b, cycle_id=cycle, geometry_hash=geom
        )
        loaded_c = worldline_svc.load_latest_hydraulic_checkpoint(
            plot, tenant_id=tenant, namespace="default", farm_id=farm_c, cycle_id=cycle, geometry_hash=geom
        )
        assert loaded_a is not None and loaded_a["payload"]["owner"] == "A2"
        assert loaded_b is not None and loaded_b["payload"]["owner"] == "B2"
        assert loaded_c is None

    def test_sha256_prefixed_geometry_hash_scoped_heads_normalization_and_migration(
        self, worldline_svc: CanonicalWorldlineService
    ) -> None:
        tenant = "tenant-c8"
        farm = "farm-c8-sha"
        plot = "plot-c8-sha"
        cycle = "cycle-2026"
        raw_geom = "abcdef1234567890"
        prefixed_geom = f"sha256:{raw_geom}"

        # 1. Save with sha256:-prefixed geometry_hash -> scoped_heads uses canonical unprefixed key
        worldline_svc.save_hydraulic_checkpoint(
            plot_id=plot,
            checkpoint_id="cp-sha-1",
            checkpoint_payload={"rzm": 0.30},
            tenant_id=tenant,
            farm_id=farm,
            namespace="default",
            cycle_id=cycle,
            geometry_hash=prefixed_geom,
        )
        head_path = worldline_svc._hydraulic_head_path(plot, tenant, "default")
        head_data = json.loads(head_path.read_text(encoding="utf-8"))
        canonical_key = f"{farm}::{cycle}::{raw_geom}"
        prefixed_key = f"{farm}::{cycle}::{prefixed_geom}"
        assert canonical_key in head_data["scoped_heads"]
        assert prefixed_key not in head_data["scoped_heads"]
        assert head_data["scoped_heads"][canonical_key] == "cp-sha-1"

        # 2. Load works identically with unprefixed and sha256:-prefixed geometry_hash
        got_unpref = worldline_svc.load_latest_hydraulic_checkpoint(
            plot, tenant_id=tenant, namespace="default", farm_id=farm, cycle_id=cycle, geometry_hash=raw_geom
        )
        got_pref = worldline_svc.load_latest_hydraulic_checkpoint(
            plot, tenant_id=tenant, namespace="default", farm_id=farm, cycle_id=cycle, geometry_hash=prefixed_geom
        )
        assert got_unpref is not None and got_unpref["checkpoint_id"] == "cp-sha-1"
        assert got_pref is not None and got_pref["checkpoint_id"] == "cp-sha-1"

        # 3. CAS from unprefixed geometry_hash sees cp-sha-1 as predecessor and updates SAME scoped_heads key
        cp2 = worldline_svc.save_hydraulic_checkpoint(
            plot_id=plot,
            checkpoint_id="cp-sha-2",
            checkpoint_payload={"rzm": 0.35},
            tenant_id=tenant,
            farm_id=farm,
            namespace="default",
            cycle_id=cycle,
            geometry_hash=raw_geom,
            expected_predecessor_head="cp-sha-1",
        )
        assert cp2["predecessor_head"] == "cp-sha-1"
        head_data2 = json.loads(head_path.read_text(encoding="utf-8"))
        assert list(head_data2["scoped_heads"].keys()) == [canonical_key]
        assert head_data2["scoped_heads"][canonical_key] == "cp-sha-2"

        # 4. Legacy head containing an unnormalized sha256: key in scoped_heads is migrated cleanly
        head_data2["scoped_heads"] = {prefixed_key: "cp-sha-2"}
        head_data2["scoped_sequences"] = {prefixed_key: head_data2["sequence"]}
        head_path.write_text(json.dumps(head_data2), encoding="utf-8")
        cp3 = worldline_svc.save_hydraulic_checkpoint(
            plot_id=plot,
            checkpoint_id="cp-sha-3",
            checkpoint_payload={"rzm": 0.40},
            tenant_id=tenant,
            farm_id=farm,
            namespace="default",
            cycle_id=cycle,
            geometry_hash=prefixed_geom,
            expected_predecessor_head="cp-sha-2",
        )
        assert cp3["predecessor_head"] == "cp-sha-2"
        head_data3 = json.loads(head_path.read_text(encoding="utf-8"))
        assert canonical_key in head_data3["scoped_heads"]
        assert prefixed_key not in head_data3["scoped_heads"]
        assert prefixed_key not in head_data3["scoped_sequences"]

        # 5. Contradictory geometry_hash vs geometry_version raises ValueError
        with pytest.raises(ValueError, match="geometry_hash_and_geometry_version_mismatch"):
            worldline_svc.save_hydraulic_checkpoint(
                plot_id=plot,
                checkpoint_id="cp-sha-bad",
                checkpoint_payload={"rzm": 0.1},
                tenant_id=tenant,
                farm_id=farm,
                namespace="default",
                cycle_id=cycle,
                geometry_hash="sha256:aaaa1111",
                geometry_version="bbbb2222",
            )


class TestAdversarialCase9UnfencedBlockedCacheKeyAndReintegration:
    """Case (9): Unfenced writer blocked once min_generation > 0, cache.get_asmae_cache_key scope isolation, and reintegration fencing + geometry_hash validation."""

    @pytest.mark.parametrize(
        "method_name",
        [
            "commit_event",
            "commit_asmae_result",
            "commit_acquisition_plan",
            "save_hydraulic_checkpoint",
        ],
    )
    def test_unfenced_writer_blocked_once_min_generation_gt_0_in_worldline(
        self,
        worldline_svc: CanonicalWorldlineService,
        method_name: str,
    ) -> None:
        tenant = "tenant-c9"
        farm = "farm-c9"
        plot = f"plot-c9-unfence-{method_name}"
        geom_fenced = "geom-c9-fenced"
        geom_fresh = "geom-c9-fresh"

        # Advance watermark to min_generation=1 on geom_fenced
        worldline_svc.advance_fencing_watermark(
            plot_id=plot,
            fencing_generation=1,
            tenant_id=tenant,
            farm_id=farm,
            namespace=farm,
            geometry_hash=geom_fenced,
        )

        def _call_unfenced(geom_val: str) -> Dict[str, Any]:
            if method_name == "commit_event":
                return worldline_svc.commit_event(
                    plot_id=plot,
                    event_type="CURRENT_POSTERIOR_DIAGNOSTIC",
                    payload={"unfenced": True},
                    geometry_hash=geom_val,
                    effective_at="2026-08-21T00:00:00+00:00",
                    observation_or_valid_time="2026-08-21T00:00:00+00:00",
                    authority="DIAGNOSTIC",
                    tenant_id=tenant,
                    farm_id=farm,
                    namespace=farm,
                )
            if method_name == "commit_asmae_result":
                return worldline_svc.commit_asmae_result(
                    _asmae_worldline_result(plot_id=plot, farm_id=farm, content_hash=f"u-{geom_val}"),
                    geometry_hash=geom_val,
                    tenant_id=tenant,
                    farm_id=farm,
                    namespace=farm,
                )
            if method_name == "commit_acquisition_plan":
                return worldline_svc.commit_acquisition_plan(
                    plot_id=plot,
                    geometry_hash=geom_val,
                    reason=f"u-{geom_val}",
                    tenant_id=tenant,
                    farm_id=farm,
                    namespace=farm,
                )
            return worldline_svc.save_hydraulic_checkpoint(
                plot_id=plot,
                checkpoint_id=f"cp-{geom_val}",
                checkpoint_payload={"v": 1},
                tenant_id=tenant,
                farm_id=farm,
                namespace=farm,
                cycle_id="cycle-2026",
                geometry_hash=geom_val,
            )

        # Unfenced write on fenced scope (min_generation=1) MUST fail closed
        with pytest.raises(LeaseLostError, match="unfenced_write_blocked"):
            _call_unfenced(geom_fenced)

        # Untouched scope (geom_fresh, min_generation=0) is still allowed
        assert _call_unfenced(geom_fresh)

    def test_unfenced_writer_blocked_once_min_generation_gt_0_in_plot_snapshot_store(
        self, isolated_plot_snapshot_store
    ) -> None:
        ns = PlotNamespace("tenant-c9", "farm-c9", "plot-c9-ps")
        geom_a = "geom-c9-ps-a"
        geom_b = "geom-c9-ps-b"

        a1, f1 = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id="ASMAE-SNAPSHOT-C9-1")
        plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom_a,
            snapshot_id="ASMAE-SNAPSHOT-C9-1",
            asmae_result=a1,
            frontend_payload=f1,
            job_id="job-c9-1",
            manifest_hash="manifest-diag-01",
            publication_authority="DIAGNOSTIC_ONLY",
            fencing_generation=1,
        )

        # Unfenced writer on geom_a MUST be blocked
        a2, f2 = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id="ASMAE-SNAPSHOT-C9-2")
        with pytest.raises(LeaseLostError, match="unfenced_write_blocked"):
            plot_snapshot_store.publish_canonical_plot_snapshot(
                namespace=ns,
                geometry_hash=geom_a,
                snapshot_id="ASMAE-SNAPSHOT-C9-2",
                asmae_result=a2,
                frontend_payload=f2,
                job_id="job-c9-2",
                manifest_hash="manifest-diag-01",
                publication_authority="DIAGNOSTIC_ONLY",
                allow_overwrite=True,
            )

        # Untouched geom_b (min_generation == 0) still accepts unfenced write
        a3, f3 = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id="ASMAE-SNAPSHOT-C9-3")
        head_b = plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom_b,
            snapshot_id="ASMAE-SNAPSHOT-C9-3",
            asmae_result=a3,
            frontend_payload=f3,
            job_id="job-c9-3",
            manifest_hash="manifest-diag-01",
            publication_authority="DIAGNOSTIC_ONLY",
            allow_overwrite=True,
        )
        assert head_b["snapshot_id"] == "ASMAE-SNAPSHOT-C9-3"

    def test_get_asmae_cache_key_scope_and_bitemporal_isolation(self) -> None:
        def _make_input(**overrides: Any) -> ASMAEInput:
            base: Dict[str, Any] = {
                "plot_id": "plot-ck-1",
                "run_id": "run-ck-1",
                "polygon_geojson": {
                    "type": "Polygon",
                    "coordinates": [[[0.0, 0.0], [0.01, 0.0], [0.01, 0.01], [0.0, 0.0]]],
                },
                "geometry_hash": "geom-ck-a",
                "start_date": date(2026, 8, 1),
                "end_date": date(2026, 8, 15),
                "layer0_source_packages": {},
                "mode": "standard",
                "tenant_id": "tenant-ck-a",
                "farm_id": "farm-ck-a",
                "bitemporal_replay_receipt": {
                    "query_parameters": {
                        "observation_valid_time": "2026-08-15T00:00:00+00:00",
                        "knowledge_cutoff_time": "2026-08-16T00:00:00+00:00",
                    }
                },
            }
            base.update(overrides)
            return ASMAEInput(**base)

        base_inp = _make_input()
        base_key = cache.get_asmae_cache_key(base_inp)

        # Invariant to run_id ONLY
        assert cache.get_asmae_cache_key(_make_input(run_id="run-ck-999")) == base_key

        # Every scope/bitemporal/contract dimension MUST produce a unique cache key
        variants = {
            "base": base_key,
            "diff_tenant_attr": cache.get_asmae_cache_key(_make_input(tenant_id="tenant-ck-b")),
            "diff_farm_attr": cache.get_asmae_cache_key(_make_input(farm_id="farm-ck-b")),
            "diff_plot": cache.get_asmae_cache_key(_make_input(plot_id="plot-ck-2")),
            "diff_geom": cache.get_asmae_cache_key(_make_input(geometry_hash="geom-ck-b")),
            "diff_start": cache.get_asmae_cache_key(_make_input(start_date=date(2026, 8, 2))),
            "diff_end": cache.get_asmae_cache_key(_make_input(end_date=date(2026, 8, 16))),
            "diff_mode": cache.get_asmae_cache_key(_make_input(mode="shadow")),
            "diff_valid_time_kw": cache.get_asmae_cache_key(
                base_inp, valid_time="2026-08-14T00:00:00+00:00"
            ),
            "diff_cutoff_kw": cache.get_asmae_cache_key(
                base_inp, knowledge_cutoff_time="2026-08-20T00:00:00+00:00"
            ),
            "diff_worker_ver": cache.get_asmae_cache_key(
                base_inp, worker_contract_version="worker_v2"
            ),
            "diff_tenant_kw": cache.get_asmae_cache_key(base_inp, tenant_id="tenant-ck-c"),
            "diff_farm_kw": cache.get_asmae_cache_key(base_inp, farm_id="farm-ck-c"),
            "diff_receipt_vt": cache.get_asmae_cache_key(
                _make_input(
                    bitemporal_replay_receipt={
                        "query_parameters": {
                            "observation_valid_time": "2026-08-13T00:00:00+00:00",
                            "knowledge_cutoff_time": "2026-08-16T00:00:00+00:00",
                        }
                    }
                )
            ),
        }
        assert len(set(variants.values())) == len(variants)

    def test_reintegration_geometry_hash_and_fencing_validation(
        self,
        isolated_plot_snapshot_store,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        wl_root = tmp_path / "reint_worldlines"
        monkeypatch.setattr(cw_module, "CANONICAL_WORLDLINE_ROOT", wl_root)

        ns = PlotNamespace("tenant-reint", "farm-reint", "plot-reint-1")
        geom = "geom-reint-abcdef12"
        sid = "ASMAE-SNAPSHOT-REINT-001"
        job_id = "job-reint-001"
        manifest_hash = "manifest-diag-01"

        def _build_reint_args(
            *,
            raw_geom: str = geom,
            ctx_geom: str = geom,
            ctx_tenant: str = ns.tenant_id,
            ctx_farm: str = ns.farm_id,
            raw_tenant: str = ns.tenant_id,
            raw_farm: str = ns.farm_id,
            wl_ns: str = ns.farm_id,
            ctx_fencing_guard: Any = None,
            ctx_fencing_generation: Optional[int] = None,
        ) -> tuple[Dict[str, Any], Dict[str, Any]]:
            asmae_res, _ = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id=sid)
            asmae_res["plot_state_artifact"] = {
                "as_of": "2026-08-21T00:00:00+00:00",
                "authority_level": "DIAGNOSTIC",
            }
            ctx: Dict[str, Any] = {
                "tenant_id": ctx_tenant,
                "farm_id": ctx_farm,
                "plot_id": ns.plot_id,
                "geometry_hash": ctx_geom,
                "worldline_namespace": wl_ns,
                "crop_posterior_lineage": "lineage-diag-v1",
                "crop_worldline_event_id": "event-wl-crop-diag",
                "phenology_worldline_event_id": "event-wl-phen-diag",
                "orchestrator_reintegration": {
                    "contract_version": reintegration.REINTEGRATION_CONTRACT_VERSION,
                    "input": {
                        "plot_id": ns.plot_id,
                        "tenant_id": raw_tenant,
                        "farm_id": raw_farm,
                        "geometry_hash": raw_geom,
                        "date_range": {"start": "2026-08-01", "end": "2026-08-21"},
                        "crop_config": {"crop_type": "wheat"},
                        "operational_context": {},
                        "policy_snapshot": {},
                    },
                },
            }
            if ctx_fencing_guard is not None:
                ctx["fencing_guard"] = ctx_fencing_guard
            if ctx_fencing_generation is not None:
                ctx["fencing_generation"] = ctx_fencing_generation
            return asmae_res, ctx

        # 1. geometry_hash mismatch between raw_input and context rejected
        res_m, ctx_m = _build_reint_args(raw_geom="geom-a", ctx_geom="geom-b")
        with pytest.raises(ValueError, match="reintegration geometry identity mismatch"):
            reintegration.rebuild_canonical_plot_snapshot(
                asmae_result=res_m, context=ctx_m, job_id=job_id, manifest_hash=manifest_hash
            )

        # 2. require_complete_scope=True rejects placeholder geometry_hash tokens
        for bad_geom in ("", "default", "default_geom", "f750290c", "g1", "sha256:g1", "e1"):
            res_bg, ctx_bg = _build_reint_args(raw_geom=bad_geom, ctx_geom=bad_geom)
            with pytest.raises(ValueError, match="invalid_or_placeholder_scope_geometry_hash"):
                reintegration.rebuild_canonical_plot_snapshot(
                    asmae_result=res_bg,
                    context=ctx_bg,
                    job_id=job_id,
                    manifest_hash=manifest_hash,
                    require_complete_scope=True,
                )

        # 3. Worldline namespace mismatch rejected
        res_wl, ctx_wl = _build_reint_args(wl_ns="default")
        with pytest.raises(ValueError, match="reintegration worldline namespace mismatch"):
            reintegration.rebuild_canonical_plot_snapshot(
                asmae_result=res_wl, context=ctx_wl, job_id=job_id, manifest_hash=manifest_hash
            )

        # 4. Pre-orchestrator fencing rejections (explicit and context-inherited)
        res_ok, ctx_ok = _build_reint_args()
        with pytest.raises(LeaseLostError, match="fencing_generation_mismatch"):
            reintegration.rebuild_canonical_plot_snapshot(
                asmae_result=res_ok,
                context=ctx_ok,
                job_id=job_id,
                manifest_hash=manifest_hash,
                fencing_guard=lambda: 3,
                fencing_generation=4,
            )
        with pytest.raises(LeaseLostError, match="fencing_guard_rejected"):
            reintegration.rebuild_canonical_plot_snapshot(
                asmae_result=res_ok,
                context=ctx_ok,
                job_id=job_id,
                manifest_hash=manifest_hash,
                fencing_guard=lambda: False,
            )
        res_ctx_f, ctx_ctx_f = _build_reint_args(
            ctx_fencing_guard=lambda: 7, ctx_fencing_generation=8
        )
        with pytest.raises(LeaseLostError, match="fencing_generation_mismatch"):
            reintegration.rebuild_canonical_plot_snapshot(
                asmae_result=res_ctx_f,
                context=ctx_ctx_f,
                job_id=job_id,
                manifest_hash=manifest_hash,
            )

        expired_tok = LeaseClaimToken(
            scope_key=DomainScopeKey(
                tenant_id=ns.tenant_id,
                farm_id=ns.farm_id,
                plot_id=ns.plot_id,
                geometry_hash=geom,
                namespace=ns.farm_id,
            ),
            claim_token="claim-reint-exp",
            fencing_generation=5,
            expires_at=(datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(),
        )
        with pytest.raises(LeaseLostError, match="lease_claim_expired"):
            reintegration.rebuild_canonical_plot_snapshot(
                asmae_result=res_ok,
                context=ctx_ok,
                job_id=job_id,
                manifest_hash=manifest_hash,
                fencing_guard=expired_tok,
                fencing_generation=5,
            )

        # 5. Reusable-publication path enforces worldline fencing (watermark, cross-scope, unfenced)
        pub_a, pub_f = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id=sid)
        plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom,
            snapshot_id=sid,
            asmae_result=pub_a,
            frontend_payload=pub_f,
            job_id=job_id,
            manifest_hash=manifest_hash,
            publication_authority="DIAGNOSTIC_ONLY",
        )
        # Advance worldline watermark to gen=5 on this plot/geometry
        wl_svc = CanonicalWorldlineService(root=wl_root)
        wl_svc.advance_fencing_watermark(
            plot_id=ns.plot_id,
            fencing_generation=5,
            tenant_id=ns.tenant_id,
            farm_id=ns.farm_id,
            namespace=ns.farm_id,
            geometry_hash=geom,
        )

        # Stale generation (4 < 5) blocked at worldline commit
        with pytest.raises(LeaseLostError, match="stale_fencing_generation_blocked"):
            reintegration.rebuild_canonical_plot_snapshot(
                asmae_result=res_ok,
                context=ctx_ok,
                job_id=job_id,
                manifest_hash=manifest_hash,
                fencing_generation=4,
                require_complete_scope=True,
            )

        # Unfenced retry blocked once min_generation == 5 > 0
        with pytest.raises(LeaseLostError, match="unfenced_write_blocked"):
            reintegration.rebuild_canonical_plot_snapshot(
                asmae_result=res_ok,
                context=ctx_ok,
                job_id=job_id,
                manifest_hash=manifest_hash,
                require_complete_scope=True,
            )

        # Cross-scope LeaseClaimToken blocked at worldline commit
        wrong_scope_tok = LeaseClaimToken(
            scope_key=DomainScopeKey(
                tenant_id=ns.tenant_id,
                farm_id=ns.farm_id,
                plot_id=ns.plot_id,
                geometry_hash="geom-reint-other",
                namespace=ns.farm_id,
            ),
            claim_token="claim-reint-wrong",
            fencing_generation=6,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        )
        with pytest.raises(LeaseLostError, match="lease_scope_mismatch"):
            reintegration.rebuild_canonical_plot_snapshot(
                asmae_result=res_ok,
                context=ctx_ok,
                job_id=job_id,
                manifest_hash=manifest_hash,
                fencing_guard=wrong_scope_tok,
                fencing_generation=6,
                require_complete_scope=True,
            )

        # Valid same-scope LeaseClaimToken at gen=6 succeeds & commits CANONICAL_PLOT_SNAPSHOT
        valid_scope_tok = LeaseClaimToken(
            scope_key=DomainScopeKey(
                tenant_id=ns.tenant_id,
                farm_id=ns.farm_id,
                plot_id=ns.plot_id,
                geometry_hash=geom,
                namespace=ns.farm_id,
            ),
            claim_token="claim-reint-valid",
            fencing_generation=6,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        )
        out = reintegration.rebuild_canonical_plot_snapshot(
            asmae_result=res_ok,
            context=ctx_ok,
            job_id=job_id,
            manifest_hash=manifest_hash,
            fencing_guard=valid_scope_tok,
            fencing_generation=6,
            require_complete_scope=True,
        )
        assert out["status"] == "completed"
        assert out["publication_reused"] is True
        assert out["worldline_event_id"]
        events = wl_svc.load_all_events(ns.plot_id, tenant_id=ns.tenant_id, namespace=ns.farm_id)
        assert len(events) == 1 and events[0]["event_type"] == "CANONICAL_PLOT_SNAPSHOT"


# =============================================================================
# V45-Wave1A-Residual-Closure: Tests for Residual Adversarial Findings (1)-(9)
# =============================================================================


class TestWave1AResidualAdversarialClosure:
    """Qualification tests closing all 9 residual adversarial findings from Wave 1A."""

    def test_residual_1_aligned_scope_hash_namespace_single_token_across_publish_and_worldline(
        self,
        isolated_plot_snapshot_store,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """(1) One LeaseClaimToken passes BOTH publish_canonical_plot_snapshot AND _commit_canonical_snapshot_event in reintegration."""
        from types import SimpleNamespace
        from services.agribrain.common.plot_namespace import compute_domain_scope_hash
        from services.agribrain.layer05_asmae.history.autonomous_scheduler import (
            compute_plot_scope_hash,
        )

        wl_root = tmp_path / "res1_worldlines"
        monkeypatch.setattr(cw_module, "CANONICAL_WORLDLINE_ROOT", wl_root)

        ns = PlotNamespace("tenant-res1", "farm-res1", "plot-res1")
        geom = "geom-res1-abcd1234"
        sid = "ASMAE-SNAPSHOT-RES1-001"
        job_id = "job-res1-001"
        manifest_hash = "manifest-diag-01"

        expected_hash = compute_plot_scope_hash(
            ns.tenant_id, ns.farm_id, ns.plot_id, geom, ns.farm_id
        )
        assert plot_snapshot_store._publication_scope_hash(ns, geom) == expected_hash
        assert (
            plot_snapshot_store._publication_scope_hash(
                ns, geom, worldline_namespace=ns.farm_id
            )
            == expected_hash
        )
        assert plot_snapshot_store._publication_scope_hash(
            ns, geom, worldline_namespace="default"
        ) == compute_domain_scope_hash(ns.tenant_id, ns.farm_id, ns.plot_id, geom, "default")

        # Single LeaseClaimToken aligned with farm_id worldline namespace
        shared_token = LeaseClaimToken(
            scope_key=DomainScopeKey(
                tenant_id=ns.tenant_id,
                farm_id=ns.farm_id,
                plot_id=ns.plot_id,
                geometry_hash=geom,
                namespace=ns.farm_id,
            ),
            claim_token="claim-res1-shared",
            fencing_generation=7,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        )
        assert shared_token.scope_hash == expected_hash

        # Exercise FULL non-reusable reintegration.rebuild_canonical_plot_snapshot path
        asmae_res, frontend_base = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id=sid)
        asmae_res["plot_state_artifact"] = {
            "as_of": "2026-08-21T00:00:00+00:00",
            "authority_level": "DIAGNOSTIC",
        }
        ctx = {
            "tenant_id": ns.tenant_id,
            "farm_id": ns.farm_id,
            "plot_id": ns.plot_id,
            "geometry_hash": geom,
            "worldline_namespace": ns.farm_id,
            "crop_posterior_lineage": "lineage-diag-v1",
            "crop_worldline_event_id": "event-wl-crop-diag",
            "phenology_worldline_event_id": "event-wl-phen-diag",
            "orchestrator_reintegration": {
                "contract_version": reintegration.REINTEGRATION_CONTRACT_VERSION,
                "input": {
                    "plot_id": ns.plot_id,
                    "tenant_id": ns.tenant_id,
                    "farm_id": ns.farm_id,
                    "geometry_hash": geom,
                    "date_range": {"start": "2026-08-01", "end": "2026-08-21"},
                    "crop_config": {"crop_type": "wheat"},
                    "operational_context": {},
                    "policy_snapshot": {},
                },
            },
        }
        fake_artifact = SimpleNamespace(
            meta=SimpleNamespace(
                orchestrator_run_id="orch-run-res1",
                artifact_hash="orch-art-hash-res1",
            ),
            lineage_map={"layer_1": "l1-run", "layer_2": "l2-run", "layer_10": "l10-run"},
            layer_1=SimpleNamespace(
                output=SimpleNamespace(
                    asmae_output={"snapshot_id": sid, "intelligence_snapshot_id": sid}
                )
            ),
            layer_2=SimpleNamespace(
                output=SimpleNamespace(
                    provenance={"crop_posterior_lineage": "lineage-diag-v1"}
                )
            ),
            layer_10=SimpleNamespace(output=SimpleNamespace(surfaces=[])),
        )

        with (
            patch(
                "orchestrator_v2.runner.run_orchestrator",
                return_value=fake_artifact,
            ),
            patch(
                "orchestrator_v2.run_entrypoint._serialize_l10_output",
                return_value={"surfaces": frontend_base["surfaces"]},
            ),
            patch(
                "orchestrator_v2.run_schema.artifact_to_run",
                return_value=copy.deepcopy(frontend_base),
            ),
            patch(
                "orchestrator_v2.run_entrypoint._attach_snapshot_identity",
                side_effect=lambda fe, inp, art: fe,
            ),
        ):
            out = reintegration.rebuild_canonical_plot_snapshot(
                asmae_result=asmae_res,
                context=ctx,
                job_id=job_id,
                manifest_hash=manifest_hash,
                fencing_guard=shared_token,
                fencing_generation=7,
                require_complete_scope=True,
            )

        assert out["status"] == "completed"
        assert out["snapshot_id"] == sid
        assert out["worldline_event_id"]
        assert plot_snapshot_store.load_latest_plot_snapshot(ns, geom) is not None
        wl_svc = CanonicalWorldlineService(root=wl_root)
        events = wl_svc.load_all_events(ns.plot_id, tenant_id=ns.tenant_id, namespace=ns.farm_id)
        assert len(events) == 1 and events[0]["event_type"] == "CANONICAL_PLOT_SNAPSHOT"

        # Explicit worldline_namespace="default" in publish_canonical_plot_snapshot accepts default token
        default_token = LeaseClaimToken(
            scope_key=DomainScopeKey(
                tenant_id=ns.tenant_id,
                farm_id=ns.farm_id,
                plot_id=ns.plot_id,
                geometry_hash=geom,
                namespace="default",
            ),
            claim_token="claim-res1-default",
            fencing_generation=8,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        )
        sid2 = "ASMAE-SNAPSHOT-RES1-002"
        a2, f2 = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id=sid2)
        with pytest.raises(LeaseLostError, match="lease_scope_mismatch"):
            plot_snapshot_store.publish_canonical_plot_snapshot(
                namespace=ns,
                geometry_hash=geom,
                snapshot_id=sid2,
                asmae_result=a2,
                frontend_payload=f2,
                job_id="job-res1-002",
                manifest_hash=manifest_hash,
                publication_authority="DIAGNOSTIC_ONLY",
                worldline_namespace="default",
                allow_overwrite=True,
                fencing_guard=shared_token,
                fencing_generation=7,
            )
        head2 = plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom,
            snapshot_id=sid2,
            asmae_result=a2,
            frontend_payload=f2,
            job_id="job-res1-002",
            manifest_hash=manifest_hash,
            publication_authority="DIAGNOSTIC_ONLY",
            worldline_namespace="default",
            allow_overwrite=True,
            fencing_guard=default_token,
            fencing_generation=8,
        )
        assert head2["snapshot_id"] == sid2

    def test_residual_2_sha256_prefixed_geometry_hash_exact_parity_with_scheduler(
        self,
        worldline_svc: CanonicalWorldlineService,
        isolated_plot_snapshot_store,
    ) -> None:
        """(2) Never strip 'sha256:' before compute_domain_scope_hash; match autonomous_scheduler.compute_plot_scope_hash."""
        from services.agribrain.common.plot_namespace import compute_domain_scope_hash
        from services.agribrain.layer05_asmae.history.autonomous_scheduler import (
            compute_plot_scope_hash,
        )

        tenant = "tenant-res2"
        farm = "farm-res2"
        plot = "plot-res2"
        raw_geom = "abcdef0123456789"
        prefixed_geom = f"sha256:{raw_geom}"
        ns = PlotNamespace(tenant, farm, plot)

        sched_prefixed = compute_plot_scope_hash(tenant, farm, plot, prefixed_geom, farm)
        sched_unprefixed = compute_plot_scope_hash(tenant, farm, plot, raw_geom, farm)
        assert sched_prefixed != sched_unprefixed

        # Exact parity across plot_namespace, plot_snapshot_store, and canonical_worldline
        assert compute_domain_scope_hash(tenant, farm, plot, prefixed_geom, farm) == sched_prefixed
        assert (
            plot_snapshot_store._publication_scope_hash(ns, prefixed_geom, worldline_namespace=farm)
            == sched_prefixed
        )
        wl_scope_info = cw_module._validate_and_resolve_worldline_scope(
            tenant_id=tenant,
            farm_id=farm,
            namespace=farm,
            plot_id=plot,
            geometry_hash=prefixed_geom,
            require_complete_scope=True,
            require_geometry=True,
        )
        assert wl_scope_info[5] == sched_prefixed

        prefixed_token = LeaseClaimToken(
            scope_hash=sched_prefixed,
            claim_token="claim-res2-pref",
            fencing_generation=5,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        )
        unprefixed_token = LeaseClaimToken(
            scope_hash=sched_unprefixed,
            claim_token="claim-res2-unpref",
            fencing_generation=5,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        )

        # Unprefixed token MUST NOT match a sha256:-prefixed geometry write
        with pytest.raises(LeaseLostError, match="lease_scope_mismatch"):
            worldline_svc.commit_event(
                plot_id=plot,
                event_type="CURRENT_POSTERIOR_DIAGNOSTIC",
                payload={"x": 1},
                geometry_hash=prefixed_geom,
                effective_at="2026-08-21T00:00:00+00:00",
                observation_or_valid_time="2026-08-21T00:00:00+00:00",
                authority="DIAGNOSTIC",
                tenant_id=tenant,
                farm_id=farm,
                namespace=farm,
                fencing_guard=unprefixed_token,
                fencing_generation=5,
                require_complete_scope=True,
            )

        sid = "ASMAE-SNAPSHOT-RES2-001"
        a1, f1 = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id=sid)
        with pytest.raises(LeaseLostError, match="lease_scope_mismatch"):
            plot_snapshot_store.publish_canonical_plot_snapshot(
                namespace=ns,
                geometry_hash=prefixed_geom,
                snapshot_id=sid,
                asmae_result=a1,
                frontend_payload=f1,
                job_id="job-res2-bad",
                manifest_hash="manifest-diag-01",
                publication_authority="DIAGNOSTIC_ONLY",
                fencing_guard=unprefixed_token,
                fencing_generation=5,
                require_complete_scope=True,
            )

        # Exact sha256:-prefixed scheduler token passes BOTH worldline AND plot_snapshot_store
        ev = worldline_svc.commit_event(
            plot_id=plot,
            event_type="CURRENT_POSTERIOR_DIAGNOSTIC",
            payload={"x": 2},
            geometry_hash=prefixed_geom,
            effective_at="2026-08-21T00:00:00+00:00",
            observation_or_valid_time="2026-08-21T00:00:00+00:00",
            authority="DIAGNOSTIC",
            tenant_id=tenant,
            farm_id=farm,
            namespace=farm,
            fencing_guard=prefixed_token,
            fencing_generation=5,
            require_complete_scope=True,
        )
        assert ev["scope_hash"] == sched_prefixed

        head = plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=prefixed_geom,
            snapshot_id=sid,
            asmae_result=a1,
            frontend_payload=f1,
            job_id="job-res2-ok",
            manifest_hash="manifest-diag-01",
            publication_authority="DIAGNOSTIC_ONLY",
            fencing_guard=prefixed_token,
            fencing_generation=5,
            require_complete_scope=True,
        )
        assert head["snapshot_id"] == sid

    def test_residual_3_placeholder_scope_identifiers_and_namespace_normalization(
        self,
    ) -> None:
        """(3) 'default', 'default_farm', 'default_geom' in PLACEHOLDER_SCOPE_IDENTIFIERS while non-strict namespace='default' remains allowed."""
        from services.agribrain.common.plot_namespace import (
            PLACEHOLDER_SCOPE_IDENTIFIERS,
            _normalize_scope_namespace,
            compute_domain_scope_hash,
            is_placeholder_identifier,
            validate_strict_scope_identifier,
        )

        for tok in ("default", "default_farm", "default_geom"):
            assert tok in PLACEHOLDER_SCOPE_IDENTIFIERS
            assert is_placeholder_identifier(tok) is True
            assert is_placeholder_identifier(tok.upper()) is True
            assert is_placeholder_identifier(f"sha256:{tok}") is True
            with pytest.raises(ValueError, match="invalid_or_placeholder_scope"):
                validate_strict_scope_identifier(tok, field_name="test")

        # Strict tenant_id/farm_id/plot_id/geometry_hash MUST reject all three
        for tok in ("default", "default_farm", "default_geom"):
            with pytest.raises(ValueError):
                DomainScopeKey(tok, "farm-ok", "plot-ok", "geom-ok")
            with pytest.raises(ValueError):
                DomainScopeKey("tenant-ok", tok, "plot-ok", "geom-ok")
            with pytest.raises(ValueError):
                DomainScopeKey("tenant-ok", "farm-ok", tok, "geom-ok")
            with pytest.raises(ValueError):
                DomainScopeKey("tenant-ok", "farm-ok", "plot-ok", tok)
            assert PlotNamespace(tok, "farm-ok", "plot-ok").is_strictly_valid() is False
            assert PlotNamespace("tenant-ok", tok, "plot-ok").is_strictly_valid() is False
            assert PlotNamespace("tenant-ok", "farm-ok", tok).is_strictly_valid() is False

        # _normalize_scope_namespace still allows 'default' when non-strict
        assert _normalize_scope_namespace("default") == "default"
        assert _normalize_scope_namespace("DEFAULT") == "default"
        assert _normalize_scope_namespace(None) == "default"
        assert _normalize_scope_namespace("") == "default"

        # Non-strict DomainScopeKey / compute_domain_scope_hash still allow namespace='default'
        dsk = DomainScopeKey("tenant-ok", "farm-ok", "plot-ok", "geom-ok", namespace="default")
        assert dsk.namespace == "default"
        assert dsk.scope_hash == compute_domain_scope_hash(
            "tenant-ok", "farm-ok", "plot-ok", "geom-ok", "default"
        )

        # Strict _normalize_scope_namespace rejects 'default'; non-strict still rejects 'default_farm'/'default_geom'
        with pytest.raises(ValueError, match="invalid_or_placeholder_scope_namespace"):
            _normalize_scope_namespace("default", strict=True)
        for bad_ns in ("default_farm", "default_geom", "default_tenant"):
            with pytest.raises(ValueError, match="invalid_or_placeholder_scope_namespace"):
                _normalize_scope_namespace(bad_ns)

    def test_residual_4_reintegration_pre_orchestrator_check_validates_expected_scope_hash(
        self,
        isolated_plot_snapshot_store,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """(4) Cross-scope LeaseClaimToken is rejected BEFORE run_orchestrator executes."""
        wl_root = tmp_path / "res4_worldlines"
        monkeypatch.setattr(cw_module, "CANONICAL_WORLDLINE_ROOT", wl_root)

        ns = PlotNamespace("tenant-res4", "farm-res4", "plot-res4")
        geom = "geom-res4-1111"
        sid = "ASMAE-SNAPSHOT-RES4-001"
        asmae_res, _ = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id=sid)
        ctx = {
            "tenant_id": ns.tenant_id,
            "farm_id": ns.farm_id,
            "plot_id": ns.plot_id,
            "geometry_hash": geom,
            "worldline_namespace": ns.farm_id,
            "crop_posterior_lineage": "lineage-diag-v1",
            "crop_worldline_event_id": "event-wl-crop-diag",
            "phenology_worldline_event_id": "event-wl-phen-diag",
            "orchestrator_reintegration": {
                "contract_version": reintegration.REINTEGRATION_CONTRACT_VERSION,
                "input": {
                    "plot_id": ns.plot_id,
                    "tenant_id": ns.tenant_id,
                    "farm_id": ns.farm_id,
                    "geometry_hash": geom,
                    "date_range": {"start": "2026-08-01", "end": "2026-08-21"},
                    "crop_config": {"crop_type": "wheat"},
                    "operational_context": {},
                    "policy_snapshot": {},
                },
            },
        }
        wrong_scope_tok = LeaseClaimToken(
            scope_key=DomainScopeKey(
                tenant_id=ns.tenant_id,
                farm_id=ns.farm_id,
                plot_id=ns.plot_id,
                geometry_hash="geom-res4-wrong",
                namespace=ns.farm_id,
            ),
            claim_token="claim-res4-wrong",
            fencing_generation=3,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        )
        with (
            patch("orchestrator_v2.runner.run_orchestrator") as mock_orch_short,
            patch("services.agribrain.orchestrator_v2.runner.run_orchestrator") as mock_orch_full,
        ):
            with pytest.raises(LeaseLostError, match="lease_scope_mismatch"):
                reintegration.rebuild_canonical_plot_snapshot(
                    asmae_result=asmae_res,
                    context=ctx,
                    job_id="job-res4-1",
                    manifest_hash="manifest-diag-01",
                    fencing_guard=wrong_scope_tok,
                    fencing_generation=3,
                    require_complete_scope=True,
                )
            mock_orch_short.assert_not_called()
            mock_orch_full.assert_not_called()

    def test_residual_5_load_latest_plot_snapshot_empty_knowledge_cutoff_fails_closed(
        self, isolated_plot_snapshot_store
    ) -> None:
        """(5) Empty/whitespace knowledge_cutoff_time fails closed instead of failing open."""
        ns = PlotNamespace("tenant-res5", "farm-res5", "plot-res5")
        geom = "geom-res5-01"
        sid = "ASMAE-SNAPSHOT-RES5-001"
        a1, f1 = _diagnostic_plot_snapshot_bundle(ns=ns, snapshot_id=sid)
        plot_snapshot_store.publish_canonical_plot_snapshot(
            namespace=ns,
            geometry_hash=geom,
            snapshot_id=sid,
            asmae_result=a1,
            frontend_payload=f1,
            job_id="job-res5-1",
            manifest_hash="manifest-diag-01",
            publication_authority="DIAGNOSTIC_ONLY",
        )

        # Unbounded (None) and valid future cutoff succeed
        assert plot_snapshot_store.load_latest_plot_snapshot(ns, geom) is not None
        assert (
            plot_snapshot_store.load_latest_plot_snapshot(
                ns, geom, knowledge_cutoff_time="2099-01-01T00:00:00+00:00"
            )
            is not None
        )

        # Empty, whitespace, malformed, or non-timestamp cutoffs MUST fail closed (None)
        for bad_cutoff in ("", "   ", "\t\n", "not-a-timestamp", False, {}):
            assert (
                plot_snapshot_store.load_latest_plot_snapshot(
                    ns, geom, knowledge_cutoff_time=bad_cutoff, force_verify=False
                )
                is None
            )
            assert (
                plot_snapshot_store.load_latest_plot_snapshot(
                    ns, geom, knowledge_cutoff_time=bad_cutoff, force_verify=True
                )
                is None
            )

    def test_residual_6_select_eligible_events_default_ns_farm_none_no_leak(
        self, worldline_svc: CanonicalWorldlineService
    ) -> None:
        """(6) select_eligible_events(..., namespace='default', farm_id=None) does NOT leak events with non-empty farm_id."""
        tenant = "tenant-res6"
        plot = "plot-res6"
        geom = "geom-res6-1111"

        # Commit farm-scoped events under shared namespace="default"
        worldline_svc.commit_event(
            plot_id=plot,
            event_type="CROP_POSTERIOR",
            payload={"owner": "farm-a"},
            geometry_hash=geom,
            effective_at="2026-08-10T00:00:00+00:00",
            observation_or_valid_time="2026-08-10T00:00:00+00:00",
            authority="DIAGNOSTIC",
            tenant_id=tenant,
            farm_id="farm-res6-a",
            namespace="default",
        )
        worldline_svc.commit_event(
            plot_id=plot,
            event_type="CROP_POSTERIOR",
            payload={"owner": "farm-b"},
            geometry_hash=geom,
            effective_at="2026-08-11T00:00:00+00:00",
            observation_or_valid_time="2026-08-11T00:00:00+00:00",
            authority="DIAGNOSTIC",
            tenant_id=tenant,
            farm_id="farm-res6-b",
            namespace="default",
        )

        # Unscoped farm_id=None query on namespace='default' MUST NOT leak farm-a or farm-b
        unscoped = worldline_svc.select_eligible_events(
            plot,
            "CROP_POSTERIOR",
            valid_time_T="2026-08-30T00:00:00+00:00",
            knowledge_cutoff_K="2099-01-01T00:00:00+00:00",
            tenant_id=tenant,
            namespace="default",
            farm_id=None,
            geometry_hash=geom,
        )
        assert unscoped == []
        assert (
            worldline_svc.latest_eligible_payload(
                plot,
                "CROP_POSTERIOR",
                valid_time_T="2026-08-30T00:00:00+00:00",
                knowledge_cutoff_K="2099-01-01T00:00:00+00:00",
                tenant_id=tenant,
                namespace="default",
                farm_id=None,
                geometry_hash=geom,
            )
            is None
        )

        # Adding a genuinely legacy unscoped event (farm_id=None): ONLY that event is returned
        worldline_svc.commit_event(
            plot_id=plot,
            event_type="CROP_POSTERIOR",
            payload={"owner": "legacy-unscoped"},
            geometry_hash=geom,
            effective_at="2026-08-12T00:00:00+00:00",
            observation_or_valid_time="2026-08-12T00:00:00+00:00",
            authority="DIAGNOSTIC",
            tenant_id=tenant,
            farm_id=None,
            namespace="default",
        )
        unscoped_after = worldline_svc.select_eligible_events(
            plot,
            "CROP_POSTERIOR",
            valid_time_T="2026-08-30T00:00:00+00:00",
            knowledge_cutoff_K="2099-01-01T00:00:00+00:00",
            tenant_id=tenant,
            namespace="default",
            farm_id=None,
            geometry_hash=geom,
        )
        assert len(unscoped_after) == 1
        assert unscoped_after[0]["payload"]["owner"] == "legacy-unscoped"
        assert unscoped_after[0]["farm_id"] == ""

        # Scoped queries continue to see only their own farm's events
        scoped_a = worldline_svc.select_eligible_events(
            plot,
            "CROP_POSTERIOR",
            valid_time_T="2026-08-30T00:00:00+00:00",
            knowledge_cutoff_K="2099-01-01T00:00:00+00:00",
            tenant_id=tenant,
            namespace="default",
            farm_id="farm-res6-a",
            geometry_hash=geom,
        )
        assert len(scoped_a) == 1 and scoped_a[0]["payload"]["owner"] == "farm-a"

    def test_residual_7_resolve_publication_authority_contradictions_and_unknowns(
        self,
    ) -> None:
        """(7) resolve_publication_authority fails closed on contradictory or unknown publication_authority."""
        # Contradictions between frontend_payload and scientific_result
        with pytest.raises(ValueError, match="Contradictory publication_authority"):
            plot_snapshot_store.resolve_publication_authority(
                frontend_payload={"publication_authority": "DIAGNOSTIC_ONLY"},
                scientific_result={"publication_authority": "CERTIFIED_NUMERICAL"},
            )
        with pytest.raises(ValueError, match="Contradictory publication_authority"):
            plot_snapshot_store.resolve_publication_authority(
                frontend_payload={"publication_authority": "CONTAINED_PROPOSAL"},
                scientific_result={"publication_authority": "DIAGNOSTIC_ONLY"},
            )
        # Contradictions with explicit publication_authority parameter
        with pytest.raises(ValueError, match="Contradictory publication_authority"):
            plot_snapshot_store.resolve_publication_authority(
                publication_authority="DIAGNOSTIC_ONLY",
                frontend_payload={"publication_authority": "CONTAINED_PROPOSAL"},
                scientific_result={},
            )
        with pytest.raises(ValueError, match="Contradictory publication_authority"):
            plot_snapshot_store.resolve_publication_authority(
                publication_authority="CONTAINED_PROPOSAL",
                frontend_payload={},
                scientific_result={"publication_authority": "DIAGNOSTIC_ONLY"},
            )

        # Unknown / empty / non-string publication_authority values fail closed across all 3 inputs
        for bad_auth in ("BOGUS_AUTHORITY", "PRODUCTION", "", "   ", True, ["DIAGNOSTIC_ONLY"]):
            with pytest.raises(ValueError, match="Unknown publication_authority"):
                plot_snapshot_store.resolve_publication_authority(
                    publication_authority=bad_auth,  # type: ignore[arg-type]
                )
            with pytest.raises(ValueError, match="Unknown publication_authority"):
                plot_snapshot_store.resolve_publication_authority(
                    frontend_payload={"publication_authority": bad_auth},
                )
            with pytest.raises(ValueError, match="Unknown publication_authority"):
                plot_snapshot_store.resolve_publication_authority(
                    scientific_result={"publication_authority": bad_auth},
                )

        # Agreeing valid declarations succeed
        assert (
            plot_snapshot_store.resolve_publication_authority(
                publication_authority="DIAGNOSTIC_ONLY",
                frontend_payload={"publication_authority": "diagnostic_only"},
                scientific_result={"publication_authority": " DIAGNOSTIC_ONLY "},
            )
            == "DIAGNOSTIC_ONLY"
        )

    def test_residual_8_snapshot_store_first_write_cutoff_and_validate_envelope_integrity_error(
        self, isolated_snapshot_store
    ) -> None:
        """(8) publish_latest_snapshot checks as_of <= knowledge_cutoff_time on first write; _validate_envelope catches SnapshotIntegrityError."""
        store = isolated_snapshot_store
        t, f, p, g = "tenant-res8", "farm-res8", "plot-res8", "geom-res8-1"

        # 1. First write with plot_state.as_of > knowledge_cutoff_time MUST raise SnapshotIntegrityError immediately
        future_res = _snapshot_result(
            plot_id=p,
            tenant_id=t,
            farm_id=f,
            content_hash="future-leak-hash",
            as_of="2026-08-25T00:00:00+00:00",
        )
        with pytest.raises(store.SnapshotIntegrityError, match="knowledge_cutoff_time"):
            store.publish_latest_snapshot(
                future_res,
                context_hash="ctx-res8-future",
                geometry_hash=g,
                tenant_id=t,
                farm_id=f,
                knowledge_cutoff_time="2026-08-20T00:00:00+00:00",
                require_scoped=True,
            )
        # Must not have mutated result or persisted any node/head on disk
        assert "snapshot_id" not in future_res
        assert list(store.SNAPSHOT_NODE_DIR.glob("*.json")) == [] if store.SNAPSHOT_NODE_DIR.exists() else True
        assert (
            store.load_latest_snapshot(p, g, tenant_id=t, farm_id=f, require_scoped=True)
            is None
        )

        # Valid as_of <= knowledge_cutoff_time succeeds on first write and idempotent retry
        valid_res = _snapshot_result(
            plot_id=p,
            tenant_id=t,
            farm_id=f,
            content_hash="valid-cutoff-hash",
            as_of="2026-08-18T00:00:00+00:00",
        )
        ref1 = store.publish_latest_snapshot(
            valid_res,
            context_hash="ctx-res8-ok",
            geometry_hash=g,
            tenant_id=t,
            farm_id=f,
            knowledge_cutoff_time="2026-08-20T00:00:00+00:00",
            require_scoped=True,
        )
        ref2 = store.publish_latest_snapshot(
            dict(valid_res),
            context_hash="ctx-res8-ok",
            geometry_hash=g,
            tenant_id=t,
            farm_id=f,
            knowledge_cutoff_time="2026-08-20T00:00:00+00:00",
            require_scoped=True,
        )
        assert ref1 == ref2

        # 2. _validate_envelope catches SnapshotIntegrityError from compute_snapshot_id and returns False cleanly
        node_path = Path(ref1)
        tampered_env = json.loads(node_path.read_text(encoding="utf-8"))
        # Inject contradictory plot_namespace inside result while top-level result.tenant_id matches envelope.tenant_id
        tampered_env["result"]["plot_namespace"] = {
            "tenant_id": "tenant-contradictory",
            "farm_id": f,
            "plot_id": p,
        }
        assert (
            store._validate_envelope(
                tampered_env,
                plot_id=p,
                geometry_hash=g,
                tenant_id=t,
                farm_id=f,
                require_scoped=True,
            )
            is False
        )
        node_path.write_text(json.dumps(tampered_env), encoding="utf-8")
        assert (
            store.load_snapshot_exact(
                plot_id=p,
                geometry_hash=g,
                snapshot_ref=ref1,
                tenant_id=t,
                farm_id=f,
                require_scoped=True,
            )
            is None
        )

    def test_residual_9_publish_canonical_layer10_snapshot_fencing_and_strict_scope(
        self, isolated_plot_snapshot_store
    ) -> None:
        """(9) publish_canonical_layer10_snapshot supports fencing_guard, fencing_generation, and require_complete_scope."""
        ns = PlotNamespace("tenant-res9", "farm-res9", "plot-res9")
        geom = "geom-res9-aaaa1111"

        def _l10_payload(sid: str) -> Dict[str, Any]:
            return {
                "version": SURFACES_SCHEMA_VERSION,
                "surface_schema_version": SURFACES_SCHEMA_VERSION,
                "intelligence_snapshot_id": sid,
                "plot_id": ns.plot_id,
                "tenant_id": ns.tenant_id,
                "farm_id": ns.farm_id,
                "publication_id": f"pub-{sid}",
                "publication_status": "VALID_NORMAL",
                "publication_authority": "DIAGNOSTIC_ONLY",
                "claims_numerical_authority": False,
                "render_authorization_version": RENDER_AUTHORIZATION_VERSION,
                "render_authorizations": {"canopy": {"authorized": True}},
                "surfaces": [
                    {
                        "surface_id": "surface-l10-vigor",
                        "surface_type": "canopy_vigor",
                        "values": [[0.49]],
                        "resolution_m": 10.0,
                        "content_hash": hashlib.sha256(sid.encode()).hexdigest(),
                    }
                ],
                "crop_cycle_id": "cycle-2026-l10",
            }

        # 1. require_complete_scope=True rejects placeholder namespace & geometry_hash
        with pytest.raises(ValueError, match="Strict non-placeholder PlotNamespace"):
            plot_snapshot_store.publish_canonical_layer10_snapshot(
                namespace=PlotNamespace("tenant-res9", "default_farm", "plot-res9"),
                geometry_hash=geom,
                frontend_payload=_l10_payload("L10-SNAP-RES9-BAD1"),
                request_run_id="run-res9-bad1",
                require_complete_scope=True,
            )
        with pytest.raises(ValueError, match="invalid_or_placeholder_scope_geometry_hash"):
            plot_snapshot_store.publish_canonical_layer10_snapshot(
                namespace=ns,
                geometry_hash="default_geom",
                frontend_payload=_l10_payload("L10-SNAP-RES9-BAD2"),
                request_run_id="run-res9-bad2",
                require_complete_scope=True,
            )

        # 2. Cross-scope LeaseClaimToken rejected before publication
        wrong_tok = LeaseClaimToken(
            scope_key=DomainScopeKey(
                tenant_id=ns.tenant_id,
                farm_id=ns.farm_id,
                plot_id=ns.plot_id,
                geometry_hash="geom-res9-other",
                namespace=ns.farm_id,
            ),
            claim_token="claim-res9-wrong",
            fencing_generation=5,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        )
        with pytest.raises(LeaseLostError, match="lease_scope_mismatch"):
            plot_snapshot_store.publish_canonical_layer10_snapshot(
                namespace=ns,
                geometry_hash=geom,
                frontend_payload=_l10_payload("L10-SNAP-RES9-WRONG"),
                request_run_id="run-res9-wrong",
                fencing_guard=wrong_tok,
                fencing_generation=5,
                require_complete_scope=True,
            )

        # 3. Matching LeaseClaimToken at gen=5 succeeds and advances watermark
        valid_tok_5 = LeaseClaimToken(
            scope_key=DomainScopeKey(
                tenant_id=ns.tenant_id,
                farm_id=ns.farm_id,
                plot_id=ns.plot_id,
                geometry_hash=geom,
                namespace=ns.farm_id,
            ),
            claim_token="claim-res9-ok5",
            fencing_generation=5,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        )
        head = plot_snapshot_store.publish_canonical_layer10_snapshot(
            namespace=ns,
            geometry_hash=geom,
            frontend_payload=_l10_payload("L10-SNAP-RES9-001"),
            request_run_id="run-res9-001",
            crop_cycle_id="cycle-2026-l10",
            fencing_guard=valid_tok_5,
            fencing_generation=5,
            require_complete_scope=True,
        )
        assert head["snapshot_id"] == "L10-SNAP-RES9-001"

        # 4. Stale gen=4 or unfenced write on a new cycle for the SAME fenced geometry is blocked
        with pytest.raises(LeaseLostError, match="stale_fencing_generation_blocked"):
            plot_snapshot_store.publish_canonical_layer10_snapshot(
                namespace=ns,
                geometry_hash=geom,
                frontend_payload=_l10_payload("L10-SNAP-RES9-002"),
                request_run_id="run-res9-002",
                crop_cycle_id="cycle-2026-l10-next",
                fencing_generation=4,
                require_complete_scope=True,
            )
        with pytest.raises(LeaseLostError, match="unfenced_write_blocked"):
            plot_snapshot_store.publish_canonical_layer10_snapshot(
                namespace=ns,
                geometry_hash=geom,
                frontend_payload=_l10_payload("L10-SNAP-RES9-003"),
                request_run_id="run-res9-003",
                crop_cycle_id="cycle-2026-l10-next",
                require_complete_scope=True,
            )

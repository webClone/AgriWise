"""Autonomous Observation Lifecycle Orchestrator (ASMAE V4-B).

Coordinates the 6-stage continuous causal loop for a 4-part plot scope
``(tenant_id, farm_id, plot_id, geometry_hash)``:
  1. Discover uncommitted physical ``.SAFE`` / scene directories in ``scene_store.base_dir``.
  2. Admit & validate authoritative ``metadata.json`` + ``.npz`` rasters (cryptographic
     SHA-256 over decoded arrays, zero synthetic/mock acceptance, quality/cloud/finite gates)
     and commit ``OBSERVATION_QUALIFIED`` events to ``CanonicalWorldlineService``.
  3. Pre-assimilation prospective scoring: capture ``pre_assimilation_checkpoint_id`` and
     score open pending forecasts in ``ProspectiveForecastLedger`` STRICTLY BEFORE calling
     ``reconstructor.reconstruct(...)`` so posterior assimilation can never retroactively
     contaminate or mutate pre-issued forecasts or scores.
  4. Incremental causal assimilation via ``HistoricalStateReconstructor.reconstruct(...)``
     recording ``post_assimilation_checkpoint_id``.
  5. Optional next-cycle live forward forecast issuance (``+7d``, ``+14d``, ``+30d``)
     strictly stamped with the server UTC clock ``datetime.now(timezone.utc)`` while
     preserving all legacy pre-V3 partitions untouched.
  6. Causal intervention intelligence (V4-C), controlled scientific learning audit (V4-E),
     and continuous prospective qualification evaluation sealed in a SHA-256
     ``AutonomousLifecycleReceipt``.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import numpy as np

from services.agribrain.world_model.canonical_worldline import (
    CanonicalWorldlineService,
    WorldlineEventProposal,
    _parse_utc_iso,
)

from .controlled_learning import ControlledScientificLearner
from .historical_state_reconstructor import (
    HistoricalStateReconstructor,
    _load_scene_raster_observations,
    build_canonical_parcel_grid,
)
from .intervention_intelligence import CausalInterventionEvaluator
from .prospective_forecast_ledger import (
    _ADMITTED_PHYSICAL_SOURCES,
    _DISALLOWED_SYNTHETIC_SOURCES,
    ImmutableIssuanceError,
    ObservationQualificationError,
    ProspectiveForecastLedger,
    ProspectiveLedgerError,
    _finite_float_or_none,
    _LedgerProcessLock,
    _norm_utc_iso,
)
from .prospective_scoring_pipeline import ProspectiveObservationScoringPipeline

CONTRACT_VERSION = "asmae_autonomous_lifecycle_v4"

_DEFAULT_BMA_WEIGHTS: Dict[str, float] = {
    "asmae_causal_calibrated": 0.60,
    "water_balance": 0.20,
    "phenology_memory": 0.20,
}


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)


def _sha256_payload(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _strip_sha256_prefix(digest: str) -> str:
    clean = str(digest or "").strip().lower()
    if clean.startswith("sha256:"):
        return clean[len("sha256:") :]
    return clean


def _resolve_plot_scene_dir(scene_store: Any, plot_id: str) -> Optional[Path]:
    if scene_store is None or not hasattr(scene_store, "base_dir"):
        return None
    base = Path(str(scene_store.base_dir))
    if not base.exists():
        return None
    if base.name == str(plot_id):
        return base
    nested = base / str(plot_id)
    if nested.is_dir():
        return nested
    return base if base.is_dir() else None


def _infer_scene_source(meta: Mapping[str, Any], scene_dir: Path) -> str:
    raw = str(meta.get("source") or meta.get("sensor") or "").strip().lower()
    if raw:
        return raw
    if (scene_dir / "B04.npz").is_file() or (scene_dir / "B08.npz").is_file():
        return "sentinel2"
    if (scene_dir / "VV.npz").is_file():
        return "sentinel1"
    return ""


@dataclass(frozen=True)
class AutonomousLifecycleReceipt:
    """Immutable, SHA-256-sealed receipt for one full 6-stage autonomous lifecycle cycle."""

    contract_version: str
    cycle_id: str
    executed_at: str
    as_of_time: str
    tenant_id: str
    farm_id: str
    plot_id: str
    geometry_hash: str
    namespace: str
    scored_before_assimilation: bool
    pre_assimilation_checkpoint_id: Optional[str]
    post_assimilation_checkpoint_id: Optional[str]
    discovered_scene_count: int
    admitted_scene_count: int
    rejected_scene_count: int
    scored_now_count: int
    already_scored_skipped: int
    scored_receipts: List[Dict[str, Any]]
    next_cycle_issuances: List[str]
    stages: Dict[str, Any]
    intervention_intelligence: Dict[str, Any]
    learning_proposal: Dict[str, Any]
    qualification: Dict[str, Any]
    receipt_sha256: str

    def body_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("receipt_sha256", None)
        return d

    def to_dict(self) -> Dict[str, Any]:
        d = self.body_dict()
        d["receipt_sha256"] = self.receipt_sha256
        return d

    def verify_integrity(self) -> bool:
        return self.receipt_sha256 == _sha256_payload(self.body_dict())


class AutonomousWorldModelLifecycle:
    """End-to-end 6-stage autonomous observation, scoring, assimilation & learning orchestrator."""

    def __init__(
        self,
        *,
        worldline: CanonicalWorldlineService,
        reconstructor: HistoricalStateReconstructor,
        ledger: ProspectiveForecastLedger,
        scoring_pipeline: Optional[ProspectiveObservationScoringPipeline] = None,
        scene_store: Any = None,
        intervention_evaluator: Optional[CausalInterventionEvaluator] = None,
        scientific_learner: Optional[ControlledScientificLearner] = None,
    ) -> None:
        if worldline is None:
            raise ValueError("worldline is required for AutonomousWorldModelLifecycle")
        if reconstructor is None:
            raise ValueError("reconstructor is required for AutonomousWorldModelLifecycle")
        if ledger is None:
            raise ValueError("ledger is required for AutonomousWorldModelLifecycle")
        self.worldline = worldline
        self.reconstructor = reconstructor
        self.ledger = ledger
        self.scene_store = (
            scene_store
            if scene_store is not None
            else (scoring_pipeline.scene_store if scoring_pipeline is not None else None)
            or getattr(reconstructor, "scene_store", None)
        )
        self.scoring_pipeline = scoring_pipeline or ProspectiveObservationScoringPipeline(
            worldline=worldline,
            ledger=ledger,
            scene_store=self.scene_store,
            reconstructor=reconstructor,
        )
        self.intervention_evaluator = intervention_evaluator or CausalInterventionEvaluator()
        self.scientific_learner = scientific_learner or ControlledScientificLearner()

    # ------------------------------------------------------------------
    # Stage 1: Discover
    # ------------------------------------------------------------------
    def discover_uncommitted_scenes(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        geometry_hash: str,
        namespace: str = "default",
        scene_store: Any = None,
    ) -> List[Dict[str, Any]]:
        """Scan scene_store.base_dir for physical scene directories not yet in CanonicalWorldlineService."""
        eff_store = scene_store if scene_store is not None else self.scene_store
        plot_dir = _resolve_plot_scene_dir(eff_store, plot_id)
        if plot_dir is None or not plot_dir.is_dir():
            return []

        existing_events = self.worldline.load_all_events(
            plot_id=plot_id,
            tenant_id=tenant_id,
            namespace=namespace,
            fail_on_corrupt=True,
        )
        committed_keys: Set[Tuple[str, str]] = set()
        for ev in existing_events:
            if str(ev.get("event_type") or "") != "OBSERVATION_QUALIFIED":
                continue
            oq = (ev.get("payload") or {}).get("observation_qualified") or {}
            ev_sid = str(oq.get("scene_id") or "").strip()
            ev_gh = str(oq.get("geometry_hash") or "").strip()
            if ev_sid and ev_gh:
                committed_keys.add((ev_sid, ev_gh))

        discovered: List[Dict[str, Any]] = []
        for entry in sorted(plot_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_dir():
                continue
            meta_path = entry / "metadata.json"
            if not meta_path.is_file():
                continue
            npz_files = sorted(entry.glob("*.npz"), key=lambda p: p.name)
            if not npz_files:
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if not isinstance(meta, dict):
                    continue
            except Exception:
                continue

            scene_id = str(meta.get("scene_id") or entry.name).strip()
            if not scene_id:
                continue
            if (scene_id, str(geometry_hash).strip()) in committed_keys:
                continue

            source = _infer_scene_source(meta, entry)
            acq_raw = str(
                meta.get("acquisition_datetime")
                or meta.get("acquisition_time")
                or ""
            ).strip()
            discovered.append({
                "scene_id": scene_id,
                "scene_dir": str(entry),
                "source": source,
                "acquisition_time": acq_raw,
                "npz_files": [p.name for p in npz_files],
                "metadata": meta,
            })

        discovered.sort(key=lambda item: (item["acquisition_time"], item["scene_id"]))
        return discovered

    # ------------------------------------------------------------------
    # Stage 2: Admit
    # ------------------------------------------------------------------
    @staticmethod
    def _validate_and_hash_scene_dir(
        *,
        scene_dir: Path,
        meta: Mapping[str, Any],
        source_raw: str,
        raster_store: Any,
    ) -> Tuple[str, Optional[float], Optional[float], Optional[float]]:
        """Validate source/quality/bands and hash decoded .npz arrays deterministically."""
        src = str(source_raw or "").strip().lower()
        role_raw = str(meta.get("observation_role") or "").strip().lower()
        if not src:
            raise ObservationQualificationError("missing_physical_observation_source")
        if any(bad in src for bad in _DISALLOWED_SYNTHETIC_SOURCES) or any(
            bad in role_raw for bad in _DISALLOWED_SYNTHETIC_SOURCES
        ):
            raise ObservationQualificationError(f"synthetic_or_disallowed_source:{src}")
        if not any(ok in src for ok in _ADMITTED_PHYSICAL_SOURCES):
            raise ObservationQualificationError(f"unrecognized_physical_source:{src}")

        cloud = _finite_float_or_none(meta.get("cloud_score"))
        valid_frac = _finite_float_or_none(meta.get("valid_pixel_fraction"))
        qual = _finite_float_or_none(meta.get("quality_score"))
        if cloud is not None and cloud > 0.35:
            raise ObservationQualificationError(f"cloud_score_exceeded:{cloud}")
        if valid_frac is not None and valid_frac < 0.50:
            raise ObservationQualificationError(f"valid_pixel_fraction_too_low:{valid_frac}")
        if qual is not None and qual < 0.40:
            raise ObservationQualificationError(f"quality_score_below_gate:{qual}")

        is_s2 = any(tok in src for tok in ("s2", "sentinel2", "sentinel-2"))
        is_s1 = any(tok in src for tok in ("s1", "sentinel1", "sentinel-1"))
        if is_s2 and (not (scene_dir / "B04.npz").is_file() or not (scene_dir / "B08.npz").is_file()):
            raise ObservationQualificationError(f"missing_required_s2_npz_bands:{scene_dir.name}")
        if is_s1 and not (scene_dir / "VV.npz").is_file():
            raise ObservationQualificationError(f"missing_required_s1_vv_npz_band:{scene_dir.name}")

        npz_files = sorted(scene_dir.glob("*.npz"), key=lambda p: p.name)
        if not npz_files:
            raise ObservationQualificationError(f"no_npz_band_files_found:{scene_dir.name}")

        hasher = hashlib.sha256()
        for npz_path in npz_files:
            try:
                band_arr = np.asarray(raster_store.load_band(str(npz_path)), dtype=np.float64)
            except Exception as exc:
                raise ObservationQualificationError(
                    f"corrupt_or_unreadable_npz_band:{npz_path.name}:{exc}"
                ) from exc
            if band_arr.size == 0:
                raise ObservationQualificationError(f"empty_npz_band:{npz_path.name}")
            if np.any(np.isinf(band_arr)):
                raise ObservationQualificationError(f"infinite_values_in_npz_band:{npz_path.name}")
            finite_frac = float(np.mean(np.isfinite(band_arr)))
            if finite_frac < 0.50:
                raise ObservationQualificationError(
                    f"non_finite_npz_band_below_gate:{npz_path.name}:finite_frac={finite_frac:.4f}"
                )
            canon = np.ascontiguousarray(band_arr, dtype="<f8")
            hasher.update(f"{npz_path.name}:{canon.shape}:{canon.dtype}".encode("utf-8"))
            hasher.update(canon.tobytes())

        return f"sha256:{hasher.hexdigest()}", cloud, valid_frac, qual

    def admit_discovered_scenes(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        geometry_hash: str,
        discovered_scenes: Sequence[Mapping[str, Any]],
        polygon_geojson: Optional[Dict[str, Any]] = None,
        namespace: str = "default",
        scene_store: Any = None,
    ) -> Dict[str, Any]:
        """Validate on-disk scenes & commit OBSERVATION_QUALIFIED events idempotently."""
        eff_store = scene_store if scene_store is not None else self.scene_store
        if eff_store is None or not hasattr(eff_store, "raster_store"):
            raise ObservationQualificationError("scene_store_with_raster_store_required_for_admission")

        p_id = str(plot_id or "").strip()
        t_id = str(tenant_id or "").strip()
        g_hash = str(geometry_hash or "").strip()

        existing_events = self.worldline.load_all_events(
            plot_id=p_id,
            tenant_id=t_id,
            namespace=namespace,
            fail_on_corrupt=True,
        )
        committed_index: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        committed_scene_geom: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for ev in existing_events:
            if str(ev.get("event_type") or "") != "OBSERVATION_QUALIFIED":
                continue
            oq = (ev.get("payload") or {}).get("observation_qualified") or {}
            sid = str(oq.get("scene_id") or "").strip()
            gh = str(oq.get("geometry_hash") or "").strip()
            ch = _strip_sha256_prefix(str(oq.get("source_content_hash") or ""))
            if sid and gh:
                committed_scene_geom[(sid, gh)] = ev
                if ch:
                    committed_index[(sid, gh, ch)] = ev

        can_grid = build_canonical_parcel_grid(polygon_geojson) if polygon_geojson else None
        admitted_events: List[Dict[str, Any]] = []
        already_committed: List[Dict[str, Any]] = []
        rejected_scenes: List[Dict[str, Any]] = []

        for item in discovered_scenes or ():
            scene_id = str(item.get("scene_id") or "").strip()
            scene_dir = Path(str(item.get("scene_dir") or ""))
            try:
                meta_path = scene_dir / "metadata.json"
                if not scene_dir.is_dir() or not meta_path.is_file():
                    raise ObservationQualificationError(f"missing_scene_dir_or_metadata:{scene_id}")
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if not isinstance(meta, dict):
                    raise ObservationQualificationError(f"invalid_metadata_json:{scene_id}")
                sc_geom = str(meta.get("geometry_hash") or "").strip()
                if sc_geom and sc_geom != g_hash:
                    raise ObservationQualificationError(f"geometry_hash_mismatch:{sc_geom}!={g_hash}")

                source_raw = _infer_scene_source(meta, scene_dir)
                acq_dt = _norm_utc_iso(
                    meta.get("acquisition_datetime") or meta.get("acquisition_time"),
                    field_name="metadata.acquisition_datetime",
                )
                acq_iso = acq_dt.isoformat()

                computed_hash, cloud, valid_frac, qual = self._validate_and_hash_scene_dir(
                    scene_dir=scene_dir,
                    meta=meta,
                    source_raw=source_raw,
                    raster_store=eff_store.raster_store,
                )

                # Extract physical channel values strictly from on-disk .npz rasters
                probe_record = {
                    "scene_id": scene_id,
                    "provider_product_id": meta.get("provider_product_id") or scene_dir.name,
                    "catalog_item_id": meta.get("catalog_item_id"),
                    "source": source_raw,
                    "acquisition_time": acq_iso,
                    "source_content_hash": computed_hash,
                    "metrics": {},
                }
                extracted_raw, _ = _load_scene_raster_observations(
                    probe_record,
                    eff_store,
                    p_id,
                    polygon_geojson,
                    canonical_grid=can_grid,
                    return_grids=True,
                )
                extracted_channels = {
                    str(k): float(v)
                    for k, v in (extracted_raw or {}).items()
                    if _finite_float_or_none(v) is not None
                }
                if not extracted_channels:
                    raise ObservationQualificationError(
                        f"no_valid_physical_raster_observations_extracted:{scene_id}"
                    )

                dup_key = (scene_id, g_hash, _strip_sha256_prefix(computed_hash))
                existing_match = committed_index.get(dup_key) or committed_scene_geom.get((scene_id, g_hash))
                if existing_match is not None:
                    already_committed.append({
                        "event_id": str(existing_match.get("event_id") or ""),
                        "scene_id": scene_id,
                        "source_content_hash": computed_hash,
                    })
                    continue

                is_s2 = any(tok in source_raw for tok in ("s2", "sentinel2", "sentinel-2"))
                res_m = _finite_float_or_none(meta.get("resolution_m") or meta.get("raw_resolution_m"))
                if res_m is None:
                    res_m = 10.0 if is_s2 else 20.0
                verified_metrics = {f"{ch}_mean": round(val, 6) for ch, val in sorted(extracted_channels.items())}
                oq_payload = {
                    "schema_version": "observation_qualified_v1",
                    "observation_role": "qualified_satellite_observation",
                    "geometry_hash": g_hash,
                    "scene_id": scene_id,
                    "source": source_raw,
                    "product_level": str(meta.get("product_level") or ("L2A" if is_s2 else "GRD")),
                    "acquisition_time": acq_iso,
                    "cloud_score": float(cloud if cloud is not None else 0.0),
                    "quality_score": float(qual if qual is not None else 1.0),
                    "valid_pixel_fraction": float(valid_frac if valid_frac is not None else 1.0),
                    "raw_resolution_m": float(res_m),
                    "crs": str(meta.get("crs") or "EPSG:4326"),
                    "source_content_hash": computed_hash,
                    "metrics": verified_metrics,
                }
                proposal = WorldlineEventProposal(
                    event_type="OBSERVATION_QUALIFIED",
                    geometry_version=g_hash[:32],
                    evidence_set_hash=computed_hash,
                    payload={"observation_qualified": oq_payload},
                    model_version="asmae_archive_observation_v1",
                    calibration_version="unassimilated_observation_v1",
                    authority_contract_version="auth_autonomous_lifecycle_v4",
                    authority_ref=f"verified_scene_store:{source_raw}",
                    state_schema_version="observation_qualified_v1",
                    observation_or_valid_time=acq_iso,
                )
                committed = self.worldline.commit_proposal(
                    plot_id=p_id,
                    proposal=proposal,
                    tenant_id=t_id,
                    namespace=namespace,
                    effective_at=acq_iso,
                )
                committed_index[dup_key] = committed
                committed_scene_geom[(scene_id, g_hash)] = committed
                admitted_events.append({
                    "event_id": str(committed.get("event_id") or ""),
                    "scene_id": scene_id,
                    "source": source_raw,
                    "acquisition_time": acq_iso,
                    "committed_at": str(committed.get("committed_at") or ""),
                    "source_content_hash": computed_hash,
                    "extracted_channels": extracted_channels,
                })
            except Exception as exc:
                rejected_scenes.append({
                    "scene_id": scene_id or scene_dir.name,
                    "scene_dir": str(scene_dir),
                    "reason": str(exc),
                })

        return {
            "admitted_count": len(admitted_events),
            "already_committed_count": len(already_committed),
            "rejected_count": len(rejected_scenes),
            "admitted_events": admitted_events,
            "already_committed": already_committed,
            "rejected_scenes": rejected_scenes,
        }

    # ------------------------------------------------------------------
    # Internal helpers for checkpoint & ledger reads
    # ------------------------------------------------------------------
    def _current_tail_checkpoint_id(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        namespace: str,
    ) -> Optional[str]:
        idx = self.reconstructor.load_checkpoint_index(plot_id, tenant_id, namespace)
        chain = list(idx.get("active_chain") or [])
        return str(chain[-1]) if chain else None

    def _read_ledger_issuances_and_scores(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: str,
        geometry_hash: str,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        if hasattr(self.ledger, "_resolve_scope") and hasattr(self.ledger, "_verify_chain_unlocked"):
            scope = self.ledger._resolve_scope(
                plot_id=plot_id,
                tenant_id=tenant_id,
                farm_id=farm_id,
                geometry_hash=geometry_hash,
                allow_legacy_readonly=True,
            )
            if scope.is_legacy or not scope.scope_dir.exists():
                info = self.ledger._verify_chain_unlocked(scope)
            else:
                with _LedgerProcessLock(self.ledger._lock_path(scope)):
                    info = self.ledger._verify_chain_unlocked(scope)
            return list(info.get("issuances") or []), list(info.get("scores") or [])
        return [], []

    # ------------------------------------------------------------------
    # Full 6-stage continuous cycle
    # ------------------------------------------------------------------
    def run_cycle(
        self,
        *,
        tenant_id: str,
        farm_id: str,
        plot_id: str,
        geometry_hash: str,
        polygon_geojson: Optional[Dict[str, Any]] = None,
        namespace: str = "default",
        scene_store: Any = None,
        daily_weather: Optional[Dict[str, Dict[str, Any]]] = None,
        crop_context: Optional[Dict[str, Any]] = None,
        soil_context: Optional[Dict[str, Any]] = None,
        management_events: Optional[List[Any]] = None,
        crop_fusion: Optional[Dict[str, Any]] = None,
        domain_chronology: Optional[Any] = None,
        as_of_time: Optional[str] = None,
        prediction_source: str = "calibrated",
        issue_next_forecasts: bool = True,
        forecast_horizons_days: Sequence[int] = (7, 14, 30),
        emit_worldline_posterior: bool = False,
        crop_identity_verified: Optional[bool] = None,
        current_bma_weights: Optional[Mapping[str, float]] = None,
        current_q_scale: float = 1.0,
        current_r_scale: float = 1.0,
        historical_walkforward_residuals: Sequence[Any] = (),
        min_verified_samples: int = 15,
        max_relative_step: float = 0.15,
        heldout_validation_fraction: float = 0.30,
        enforce_weather_publication_lag: bool = True,
    ) -> Dict[str, Any]:
        """Execute all 6 autonomous world-model lifecycle stages in strict causal order."""
        t_id = str(tenant_id or "").strip()
        f_id = str(farm_id or "").strip()
        p_id = str(plot_id or "").strip()
        g_hash = str(geometry_hash or "").strip()
        if not t_id or not f_id or not p_id or not g_hash:
            raise ProspectiveLedgerError(
                f"complete_4part_scope_required:tenant_id={t_id},farm_id={f_id},plot_id={p_id},geometry_hash={g_hash}"
            )

        eff_store = scene_store if scene_store is not None else self.scene_store
        executed_dt = datetime.now(timezone.utc)
        executed_iso = executed_dt.isoformat()

        # ---------------- Stage 1: Discover ----------------
        discovered = self.discover_uncommitted_scenes(
            plot_id=p_id,
            tenant_id=t_id,
            geometry_hash=g_hash,
            namespace=namespace,
            scene_store=eff_store,
        )

        # ---------------- Stage 2: Admit ----------------
        if discovered:
            admit_out = self.admit_discovered_scenes(
                plot_id=p_id,
                tenant_id=t_id,
                geometry_hash=g_hash,
                discovered_scenes=discovered,
                polygon_geojson=polygon_geojson,
                namespace=namespace,
                scene_store=eff_store,
            )
        else:
            admit_out = {
                "admitted_count": 0,
                "already_committed_count": 0,
                "rejected_count": 0,
                "admitted_events": [],
                "already_committed": [],
                "rejected_scenes": [],
            }

        # Determine effective as_of timestamp so newly committed events are visible
        if as_of_time is not None:
            eff_as_of_dt = _norm_utc_iso(as_of_time, field_name="as_of_time")
        else:
            candidate_dts: List[datetime] = [datetime.now(timezone.utc)]
            for adm in admit_out["admitted_events"]:
                for key in ("committed_at", "acquisition_time"):
                    dt_v = _parse_utc_iso(str(adm.get(key) or ""))
                    if dt_v is not None:
                        candidate_dts.append(dt_v.astimezone(timezone.utc))
            eff_as_of_dt = max(candidate_dts)
        eff_as_of_iso = eff_as_of_dt.isoformat()

        # ---------------- Stage 3: Pre-Assimilation Prospective Scoring ----------------
        # CRITICAL CAUSAL INVARIANT: Capture checkpoint ID and score pending forecasts
        # STRICTLY BEFORE reconstruct() assimilates the newly admitted observation(s)!
        pre_assimilation_checkpoint_id = self._current_tail_checkpoint_id(
            plot_id=p_id, tenant_id=t_id, namespace=namespace
        )

        rec_out = self.ledger.reconcile_with_worldline(
            plot_id=p_id,
            tenant_id=t_id,
            farm_id=f_id,
            geometry_hash=g_hash,
            worldline=self.worldline,
            namespace=namespace,
            scene_store=eff_store,
            polygon_geojson=polygon_geojson,
            as_of_time=eff_as_of_iso,
            prediction_source=prediction_source,
        )

        post_score_checkpoint_id = self._current_tail_checkpoint_id(
            plot_id=p_id, tenant_id=t_id, namespace=namespace
        )
        checkpoint_unchanged_during_scoring = (
            post_score_checkpoint_id == pre_assimilation_checkpoint_id
        )

        # Verify causal ordering: issued_at < obs_committed_at for every newly scored receipt
        issuances_pre, all_scores_pre = self._read_ledger_issuances_and_scores(
            plot_id=p_id, tenant_id=t_id, farm_id=f_id, geometry_hash=g_hash
        )
        iss_by_id = {str(r.get("forecast_id") or ""): r for r in issuances_pre}
        causal_checks: List[Dict[str, Any]] = []
        all_causally_ordered = True
        for scr in rec_out.get("scored_receipts") or []:
            fid = str(scr.get("forecast_id") or "")
            iss_rec = iss_by_id.get(fid) or {}
            iss_dt = _parse_utc_iso(str(iss_rec.get("issued_at") or ""))
            comm_dt = _parse_utc_iso(str(scr.get("obs_committed_at") or ""))
            ok = (
                iss_dt is not None
                and comm_dt is not None
                and iss_dt.astimezone(timezone.utc) < comm_dt.astimezone(timezone.utc)
            )
            if not ok:
                all_causally_ordered = False
            causal_checks.append({
                "forecast_id": fid,
                "channel": scr.get("channel"),
                "issued_at": iss_rec.get("issued_at"),
                "obs_committed_at": scr.get("obs_committed_at"),
                "issued_before_obs_committed": ok,
            })

        scored_before_assimilation = bool(checkpoint_unchanged_during_scoring and all_causally_ordered)
        stage3_scoring = {
            "scored_before_assimilation": scored_before_assimilation,
            "pre_assimilation_checkpoint_id": pre_assimilation_checkpoint_id,
            "checkpoint_unchanged_during_scoring": checkpoint_unchanged_during_scoring,
            "all_scored_issued_before_obs_committed": all_causally_ordered,
            "causal_ordering_checks": causal_checks,
            "scored_now_count": int(rec_out.get("scored_now_count") or 0),
            "already_scored_skipped": int(rec_out.get("already_scored_skipped") or 0),
            "scored_receipts": list(rec_out.get("scored_receipts") or []),
            "window_dispositions": dict(rec_out.get("window_dispositions") or {}),
            "reconciled_at": rec_out.get("reconciled_at"),
        }

        # ---------------- Stage 4: Incremental Causal Assimilation ----------------
        recon_out = self.reconstructor.reconstruct(
            plot_id=p_id,
            geometry_hash=g_hash,
            tenant_id=t_id,
            namespace=namespace,
            valid_time_T=eff_as_of_iso,
            knowledge_cutoff_K=eff_as_of_iso,
            daily_weather=daily_weather,
            crop_context=crop_context,
            soil_context=soil_context,
            management_events=management_events,
            polygon_geojson=polygon_geojson,
            emit_worldline_posterior=emit_worldline_posterior,
            crop_fusion=crop_fusion,
            domain_chronology=domain_chronology,
            enforce_weather_publication_lag=enforce_weather_publication_lag,
        )
        post_assimilation_checkpoint_id = (
            str(recon_out.get("tail_checkpoint_id"))
            if recon_out.get("tail_checkpoint_id")
            else self._current_tail_checkpoint_id(plot_id=p_id, tenant_id=t_id, namespace=namespace)
        )
        stage4_assimilation = {
            "status": recon_out.get("status"),
            "mode": recon_out.get("mode"),
            "observation_count": int(recon_out.get("observation_count") or 0),
            "newly_assimilated_count": int(recon_out.get("newly_assimilated_count") or 0),
            "pre_assimilation_checkpoint_id": pre_assimilation_checkpoint_id,
            "post_assimilation_checkpoint_id": post_assimilation_checkpoint_id,
            "checkpoint_advanced": (
                post_assimilation_checkpoint_id is not None
                and post_assimilation_checkpoint_id != pre_assimilation_checkpoint_id
            ),
            "state_means": dict(recon_out.get("state_means") or {}),
            "state_stds": dict(recon_out.get("state_stds") or {}),
        }

        # ---------------- Stage 5: Next-Cycle Live Forecast Issuance ----------------
        next_cycle_ids: List[str] = []
        next_cycle_issued_at: Optional[str] = None
        issuance_skipped_reason: Optional[str] = None
        if issue_next_forecasts:
            if int(recon_out.get("observation_count") or 0) <= 0:
                issuance_skipped_reason = "no_qualified_observations_assimilated"
            else:
                # Strictly use server UTC clock for live forward forecast issuance
                live_now_dt = datetime.now(timezone.utc)
                live_now_iso = live_now_dt.isoformat()
                next_cycle_issued_at = live_now_iso
                q_out = self.reconstructor.query_as_of(
                    plot_id=p_id,
                    geometry_hash=g_hash,
                    valid_time_T=live_now_iso,
                    knowledge_cutoff_K=live_now_iso,
                    tenant_id=t_id,
                    namespace=namespace,
                    daily_weather=daily_weather,
                    crop_context=crop_context,
                    soil_context=soil_context,
                    management_events=management_events,
                    polygon_geojson=polygon_geojson,
                    forecast_horizons_days=forecast_horizons_days,
                    enforce_weather_publication_lag=enforce_weather_publication_lag,
                    crop_fusion=crop_fusion,
                    domain_chronology=domain_chronology,
                )
                cycle_tag = f"{p_id}_{live_now_dt.strftime('%Y%m%dT%H%M%SZ')}"
                for fc_entry in q_out.get("causal_forecasts") or []:
                    h_days = int(fc_entry.get("horizon_days") or 0)
                    target_iso = str(fc_entry.get("target_valid_time") or "")
                    if h_days < 1 or not target_iso:
                        continue
                    fid = f"auto_{p_id}_{live_now_dt.strftime('%Y%m%dT%H%M%SZ')}_h{h_days}"
                    try:
                        self.ledger.record_forecast_issuance(
                            forecast_id=fid,
                            plot_id=p_id,
                            tenant_id=t_id,
                            farm_id=f_id,
                            geometry_hash=g_hash,
                            issued_at=live_now_iso,
                            knowledge_cutoff_time=str(q_out.get("knowledge_cutoff_K") or live_now_iso),
                            target_valid_time=target_iso,
                            target_window_start=fc_entry.get("target_window_start"),
                            target_window_end=fc_entry.get("target_window_end"),
                            issuance_cycle_id=cycle_tag,
                            horizon_days=h_days,
                            model_version=str(q_out.get("model_version") or ""),
                            calibration_version=str(q_out.get("calibration_version") or ""),
                            state_schema_version="asmae_state_v1_13",
                            input_manifest_hash=str(q_out.get("input_manifest_hash") or ""),
                            observation_lineage_hash=str(q_out.get("observation_lineage_hash") or ""),
                            crop_chronology_hash=str(q_out.get("crop_chronology_hash") or ""),
                            weather_lineage_hash=str(q_out.get("weather_lineage_hash") or ""),
                            specialist_config_hash=str(q_out.get("specialist_config_hash") or ""),
                            complete_model_state={
                                "state_means": q_out.get("state_means") or {},
                                "state_stds": q_out.get("state_stds") or {},
                                "predicted_states": fc_entry.get("predicted_states") or {},
                                "predicted_state_stds": fc_entry.get("predicted_state_stds") or {},
                                "spatial_forecast_surfaces": fc_entry.get("spatial_forecast_surfaces") or [],
                            },
                            crop_posterior=q_out.get("crop_context_as_of") or {},
                            weather_forecast=fc_entry.get("weather_forecast") or {},
                            channel_calibration=q_out.get("channel_calibration") or {},
                            specialist_outputs=q_out.get("cross_layer_pre_priors") or {},
                            bma_weights=fc_entry.get("bma_weights") or {"asmae_causal_calibrated": 1.0},
                            predicted_channels=fc_entry.get("predicted_channels") or {},
                        )
                        next_cycle_ids.append(fid)
                    except ImmutableIssuanceError:
                        continue
        else:
            issuance_skipped_reason = "issue_next_forecasts_disabled"

        stage5_issuance = {
            "enabled": bool(issue_next_forecasts),
            "issued_at_server_utc": next_cycle_issued_at,
            "issued_count": len(next_cycle_ids),
            "next_cycle_issuances": next_cycle_ids,
            "skipped_reason": issuance_skipped_reason,
            "legacy_pre_v3_preserved": True,
        }

        # ---------------- Stage 6: Intervention Intelligence, Learning & Qualification ----------------
        intervention_report = self.intervention_evaluator.evaluate_interventions_and_events(
            trajectory=recon_out.get("trajectory") or [],
            daily_weather=daily_weather,
            management_events=management_events,
            valid_time_T=eff_as_of_iso,
            knowledge_cutoff_K=eff_as_of_iso,
            event_memory=recon_out.get("event_memory") or None,
            soil_context=soil_context,
        )

        qualification = self.scoring_pipeline.evaluate_continuous_qualification(
            plot_id=p_id,
            tenant_id=t_id,
            farm_id=f_id,
            geometry_hash=g_hash,
            crop_identity_verified=crop_identity_verified,
            as_of_time=eff_as_of_iso,
        )

        bma_w = dict(current_bma_weights) if current_bma_weights else dict(_DEFAULT_BMA_WEIGHTS)
        learning_scores = all_scores_pre if all_scores_pre else list(rec_out.get("scored_receipts") or [])
        learning_proposal = self.scientific_learner.propose_controlled_update(
            current_bma_weights=bma_w,
            current_q_scale=current_q_scale,
            current_r_scale=current_r_scale,
            prospective_score_receipts=learning_scores,
            historical_walkforward_residuals=historical_walkforward_residuals,
            min_verified_samples=min_verified_samples,
            max_relative_step=max_relative_step,
            heldout_validation_fraction=heldout_validation_fraction,
            plot_qualified=bool(qualification.get("qualification_passed")),
        )

        stages = {
            "discover": {
                "discovered_count": len(discovered),
                "scene_ids": [d["scene_id"] for d in discovered],
            },
            "admit": admit_out,
            "pre_assimilation_scoring": stage3_scoring,
            "assimilation": stage4_assimilation,
            "next_cycle_issuance": stage5_issuance,
            "intelligence_and_learning": {
                "intervention_contract_version": intervention_report.get("contract_version"),
                "learning_status": learning_proposal.get("status"),
                "qualification_status": qualification.get("qualification_status"),
                "qualification_passed": bool(qualification.get("qualification_passed")),
            },
        }

        cycle_seed = {
            "tenant_id": t_id,
            "farm_id": f_id,
            "plot_id": p_id,
            "geometry_hash": g_hash,
            "executed_at": executed_iso,
            "pre_cp": pre_assimilation_checkpoint_id,
            "post_cp": post_assimilation_checkpoint_id,
        }
        cycle_id = f"cycle_{_sha256_payload(cycle_seed)[:16]}"

        body = {
            "contract_version": CONTRACT_VERSION,
            "cycle_id": cycle_id,
            "executed_at": executed_iso,
            "as_of_time": eff_as_of_iso,
            "tenant_id": t_id,
            "farm_id": f_id,
            "plot_id": p_id,
            "geometry_hash": g_hash,
            "namespace": namespace,
            "scored_before_assimilation": scored_before_assimilation,
            "pre_assimilation_checkpoint_id": pre_assimilation_checkpoint_id,
            "post_assimilation_checkpoint_id": post_assimilation_checkpoint_id,
            "discovered_scene_count": len(discovered),
            "admitted_scene_count": int(admit_out["admitted_count"]),
            "rejected_scene_count": int(admit_out["rejected_count"]),
            "scored_now_count": int(stage3_scoring["scored_now_count"]),
            "already_scored_skipped": int(stage3_scoring["already_scored_skipped"]),
            "scored_receipts": list(stage3_scoring["scored_receipts"]),
            "next_cycle_issuances": list(next_cycle_ids),
            "stages": stages,
            "intervention_intelligence": intervention_report,
            "learning_proposal": learning_proposal,
            "qualification": qualification,
        }
        receipt_sha = _sha256_payload(body)
        receipt = AutonomousLifecycleReceipt(**body, receipt_sha256=receipt_sha)
        return receipt.to_dict()


__all__ = [
    "AutonomousLifecycleReceipt",
    "AutonomousWorldModelLifecycle",
    "CONTRACT_VERSION",
]

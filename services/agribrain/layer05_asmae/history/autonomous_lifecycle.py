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
import inspect
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Set, Tuple, runtime_checkable

from services.agribrain.world_model.canonical_worldline import (
    CanonicalWorldlineService,
    _parse_utc_iso,
)

try:
    from services.agribrain.common.plot_namespace import (
        LeaseLostError as SharedLeaseLostError,
        resolve_and_validate_fencing_generation,
    )
except ImportError:  # pragma: no cover - short PYTHONPATH fallback
    from common.plot_namespace import (  # type: ignore[no-redef]
        LeaseLostError as SharedLeaseLostError,
        resolve_and_validate_fencing_generation,
    )

from .controlled_learning import (
    ASMAECandidateModelExecutor,
    ASMAEProductionGridCandidateModelExecutor,
    ASMAESpatialCandidateModelExecutor,
    ControlledScientificLearner,
    LEARNING_MODE_CAUSAL_FORECASTING_REPLAY,
)
from .historical_state_reconstructor import (
    HistoricalStateReconstructor,
    build_canonical_parcel_grid,
)
from .intervention_intelligence import CausalInterventionEvaluator
from .prospective_forecast_ledger import (
    ObservationQualificationError,
    ProspectiveForecastLedger,
    ProspectiveLedgerError,
    _LedgerProcessLock,
    _norm_utc_iso,
)
from .prospective_scoring_pipeline import ProspectiveObservationScoringPipeline

CONTRACT_VERSION = "asmae_autonomous_lifecycle_v4"

EXECUTION_AUTHORITY_MODES: Tuple[str, ...] = (
    "LIVE_PROSPECTIVE_QUALIFYING",
    "DIAGNOSTIC_NON_QUALIFYING",
)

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


def _supports_kwarg(fn: Callable[..., Any], kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg_name:
            return True
    return False


def _compute_expected_scope_hash(
    *,
    tenant_id: str,
    farm_id: Optional[str],
    plot_id: str,
    geometry_hash: Optional[str],
    namespace: str,
) -> Optional[str]:
    t_id = str(tenant_id or "").strip()
    f_id = str(farm_id or "").strip()
    p_id = str(plot_id or "").strip()
    g_hash = str(geometry_hash or "").strip()
    ns = str(namespace or "default").strip() or "default"
    if not (t_id and f_id and p_id and g_hash):
        return None
    canonical = json.dumps(
        [t_id, f_id, p_id, g_hash, ns],
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _advance_component_fencing_watermark(
    component: Any,
    *,
    plot_id: str,
    tenant_id: str,
    farm_id: str,
    geometry_hash: str,
    namespace: str,
    fencing_generation: Optional[int],
    fencing_guard: Optional[Callable[[], Any]] = None,
) -> None:
    """Safely invoke ``advance_fencing_watermark`` on a lifecycle component if supported."""
    if fencing_generation is None or component is None or not hasattr(component, "advance_fencing_watermark"):
        return
    fn = getattr(component, "advance_fencing_watermark", None)
    if not callable(fn):
        return
    gen_int = int(fencing_generation)
    ns_clean = str(namespace or "default").strip() or "default"
    default_kwargs: Dict[str, Any] = {
        "plot_id": plot_id,
        "tenant_id": tenant_id,
        "farm_id": farm_id,
        "geometry_hash": geometry_hash,
        "namespace": ns_clean,
        "fencing_generation": gen_int,
    }
    if fencing_guard is not None:
        default_kwargs["fencing_guard"] = fencing_guard
    candidate_kwargs: Dict[str, Any] = {
        **default_kwargs,
        "generation": gen_int,
        "watermark": gen_int,
    }
    sig: Optional[inspect.Signature] = None
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        sig = None

    if sig is not None:
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if has_var_kw:
            call_kwargs = dict(default_kwargs)
            for alias in ("generation", "watermark"):
                if alias in sig.parameters:
                    call_kwargs[alias] = candidate_kwargs[alias]
        else:
            call_kwargs = {k: v for k, v in candidate_kwargs.items() if k in sig.parameters}
        fn(**call_kwargs)
    else:
        fn(**default_kwargs)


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


@runtime_checkable
class ObservationAcquisitionAdapter(Protocol):
    """Protocol for pluggable satellite/sensor scene acquisition adapters (V4.1)."""

    acquisition_mode: str
    external_satellite_download_performed: bool

    def acquire_uncommitted_scenes(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        geometry_hash: str,
        namespace: str = "default",
        farm_id: Optional[str] = None,
        scene_store: Any = None,
        committed_keys: Optional[Set[Tuple[str, str]]] = None,
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Discover or acquire candidate physical scenes not yet committed for (scene_id, geometry_hash)."""
        ...


class LocalSceneStoreDiscoveryAdapter:
    """Default local-only scene store scanner (explicitly reports zero external satellite download)."""

    acquisition_mode: str = "local_scene_store_scan"
    external_satellite_download_performed: bool = False

    def acquire_uncommitted_scenes(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        geometry_hash: str,
        namespace: str = "default",
        farm_id: Optional[str] = None,
        scene_store: Any = None,
        committed_keys: Optional[Set[Tuple[str, str]]] = None,
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        if fencing_guard is not None or fencing_generation is not None:
            resolve_and_validate_fencing_generation(
                fencing_guard=fencing_guard,
                fencing_generation=fencing_generation,
                expected_scope_hash=_compute_expected_scope_hash(
                    tenant_id=tenant_id,
                    farm_id=farm_id,
                    plot_id=plot_id,
                    geometry_hash=geometry_hash,
                    namespace=namespace,
                ),
            )
        plot_dir = _resolve_plot_scene_dir(scene_store, plot_id)
        if plot_dir is None or not plot_dir.is_dir():
            return {
                "acquisition_mode": self.acquisition_mode,
                "external_satellite_download_performed": False,
                "scanned_dir": str(plot_dir) if plot_dir is not None else None,
                "scenes": [],
            }

        committed = committed_keys if committed_keys is not None else set()
        g_clean = str(geometry_hash).strip()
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
            if (scene_id, g_clean) in committed:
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
        return {
            "acquisition_mode": self.acquisition_mode,
            "external_satellite_download_performed": False,
            "scanned_dir": str(plot_dir),
            "scenes": discovered,
        }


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
    execution_authority_mode: str = "LIVE_PROSPECTIVE_QUALIFYING"
    learning_projection_count: int = 0
    learning_execution_mode: str = "WITHHELD_NOT_EXECUTED"
    fencing_generation: Optional[int] = None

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
        pipeline: Optional[ProspectiveObservationScoringPipeline] = None,
        scene_store: Any = None,
        intervention_evaluator: Optional[CausalInterventionEvaluator] = None,
        scientific_learner: Optional[ControlledScientificLearner] = None,
        acquisition_adapter: Optional[ObservationAcquisitionAdapter] = None,
        acquisition_queue: Optional[Any] = None,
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
        eff_pipeline = scoring_pipeline if scoring_pipeline is not None else pipeline
        self.scene_store = (
            scene_store
            if scene_store is not None
            else (eff_pipeline.scene_store if eff_pipeline is not None else None)
            or getattr(reconstructor, "scene_store", None)
        )
        self.scoring_pipeline = eff_pipeline or ProspectiveObservationScoringPipeline(
            worldline=worldline,
            ledger=ledger,
            scene_store=self.scene_store,
            reconstructor=reconstructor,
        )
        self.intervention_evaluator = intervention_evaluator or CausalInterventionEvaluator()
        self.scientific_learner = scientific_learner or ControlledScientificLearner()
        self.acquisition_adapter: ObservationAcquisitionAdapter = (
            acquisition_adapter if acquisition_adapter is not None else LocalSceneStoreDiscoveryAdapter()
        )
        self.acquisition_queue: Optional[Any] = (
            acquisition_queue
            if acquisition_queue is not None
            else getattr(self.acquisition_adapter, "acquisition_queue", None)
        )

    # ------------------------------------------------------------------
    # Stage 1: Discover
    # ------------------------------------------------------------------
    def _load_committed_scene_keys(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        namespace: str = "default",
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
    ) -> Set[Tuple[str, str]]:
        load_fn = self.worldline.load_all_events
        load_kwargs: Dict[str, Any] = {
            "plot_id": plot_id,
            "tenant_id": tenant_id,
            "namespace": namespace,
            "fail_on_corrupt": True,
        }
        if farm_id is not None and _supports_kwarg(load_fn, "farm_id"):
            load_kwargs["farm_id"] = farm_id
        if geometry_hash is not None and _supports_kwarg(load_fn, "geometry_hash"):
            load_kwargs["geometry_hash"] = geometry_hash
        existing_events = load_fn(**load_kwargs)
        committed_keys: Set[Tuple[str, str]] = set()
        for ev in existing_events:
            if str(ev.get("event_type") or "") != "OBSERVATION_QUALIFIED":
                continue
            oq = (ev.get("payload") or {}).get("observation_qualified") or {}
            ev_sid = str(oq.get("scene_id") or "").strip()
            ev_gh = str(oq.get("geometry_hash") or "").strip()
            if ev_sid and ev_gh:
                committed_keys.add((ev_sid, ev_gh))
        return committed_keys

    def discover_uncommitted_scenes(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        geometry_hash: str,
        namespace: str = "default",
        farm_id: Optional[str] = None,
        scene_store: Any = None,
        acquisition_adapter: Optional[ObservationAcquisitionAdapter] = None,
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Scan or query the configured ObservationAcquisitionAdapter for scenes not yet in CanonicalWorldlineService."""
        eff_store = scene_store if scene_store is not None else self.scene_store
        eff_adapter = acquisition_adapter if acquisition_adapter is not None else self.acquisition_adapter
        committed_keys = self._load_committed_scene_keys(
            plot_id=plot_id,
            tenant_id=tenant_id,
            namespace=namespace,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
        )
        acq_fn = eff_adapter.acquire_uncommitted_scenes
        acq_kwargs: Dict[str, Any] = {
            "plot_id": plot_id,
            "tenant_id": tenant_id,
            "geometry_hash": geometry_hash,
            "namespace": namespace,
            "scene_store": eff_store,
            "committed_keys": committed_keys,
        }
        if farm_id is not None and _supports_kwarg(acq_fn, "farm_id"):
            acq_kwargs["farm_id"] = farm_id
        if fencing_guard is not None and _supports_kwarg(acq_fn, "fencing_guard"):
            acq_kwargs["fencing_guard"] = fencing_guard
        if fencing_generation is not None and _supports_kwarg(acq_fn, "fencing_generation"):
            acq_kwargs["fencing_generation"] = fencing_generation
        if (fencing_guard is not None and "fencing_guard" not in acq_kwargs) or (
            fencing_generation is not None and "fencing_generation" not in acq_kwargs
        ):
            resolve_and_validate_fencing_generation(
                fencing_guard=fencing_guard,
                fencing_generation=fencing_generation,
                expected_scope_hash=_compute_expected_scope_hash(
                    tenant_id=tenant_id,
                    farm_id=farm_id,
                    plot_id=plot_id,
                    geometry_hash=geometry_hash,
                    namespace=namespace,
                ),
            )
        acq_res = acq_fn(**acq_kwargs)
        return list(acq_res.get("scenes") or [])

    # ------------------------------------------------------------------
    # Stage 2: Admit (Single Canonical Delegation -> V4-P1-02)
    # ------------------------------------------------------------------
    def admit_discovered_scenes(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        geometry_hash: str,
        discovered_scenes: Sequence[Mapping[str, Any]],
        polygon_geojson: Optional[Dict[str, Any]] = None,
        namespace: str = "default",
        farm_id: Optional[str] = None,
        scene_store: Any = None,
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Validate on-disk scenes & commit OBSERVATION_QUALIFIED events via the single canonical admission pipeline."""
        eff_store = scene_store if scene_store is not None else self.scene_store
        if eff_store is None or not hasattr(eff_store, "raster_store"):
            raise ObservationQualificationError("scene_store_with_raster_store_required_for_admission")

        p_id = str(plot_id or "").strip()
        t_id = str(tenant_id or "").strip()
        f_id = str(farm_id or "").strip() or None
        g_hash = str(geometry_hash or "").strip()
        expected_scope_hash = _compute_expected_scope_hash(
            tenant_id=t_id,
            farm_id=f_id,
            plot_id=p_id,
            geometry_hash=g_hash,
            namespace=namespace,
        )

        admitted_events: List[Dict[str, Any]] = []
        already_committed: List[Dict[str, Any]] = []
        rejected_scenes: List[Dict[str, Any]] = []

        admit_fn = self.scoring_pipeline.admit_verified_scene_to_worldline
        admit_accepts_farm = _supports_kwarg(admit_fn, "farm_id")
        admit_accepts_fence = _supports_kwarg(admit_fn, "fencing_guard")
        admit_accepts_gen = _supports_kwarg(admit_fn, "fencing_generation")

        for item in discovered_scenes or ():
            scene_id = str(item.get("scene_id") or "").strip()
            scene_dir = Path(str(item.get("scene_dir") or ""))
            meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
            try:
                qual_scene_req: Dict[str, Any] = {
                    "scene_id": scene_id or scene_dir.name,
                    "scene_dir": str(scene_dir),
                    "provider_product_id": meta.get("provider_product_id") or scene_dir.name,
                    "catalog_item_id": meta.get("catalog_item_id"),
                }
                if item.get("source"):
                    qual_scene_req["source"] = str(item.get("source"))
                if item.get("acquisition_time"):
                    qual_scene_req["acquisition_time"] = str(item.get("acquisition_time"))

                admit_kwargs: Dict[str, Any] = {
                    "plot_id": p_id,
                    "tenant_id": t_id,
                    "geometry_hash": g_hash,
                    "qualified_scene": qual_scene_req,
                    "polygon_geojson": polygon_geojson,
                    "namespace": namespace,
                    "scene_store": eff_store,
                }
                if f_id is not None and admit_accepts_farm:
                    admit_kwargs["farm_id"] = f_id
                if fencing_guard is not None and admit_accepts_fence:
                    admit_kwargs["fencing_guard"] = fencing_guard
                if fencing_generation is not None and admit_accepts_gen:
                    admit_kwargs["fencing_generation"] = fencing_generation
                if (fencing_guard is not None and not admit_accepts_fence) or (
                    fencing_generation is not None and not admit_accepts_gen
                ):
                    resolve_and_validate_fencing_generation(
                        fencing_guard=fencing_guard,
                        fencing_generation=fencing_generation,
                        expected_scope_hash=expected_scope_hash,
                    )

                res = admit_fn(**admit_kwargs)
                if res["already_committed"]:
                    already_committed.append({
                        "event_id": res["event_id"],
                        "scene_id": res["scene_id"],
                        "source_content_hash": res["source_content_hash"],
                    })
                else:
                    admitted_events.append({
                        "event_id": res["event_id"],
                        "scene_id": res["scene_id"],
                        "source": res["source"],
                        "acquisition_time": res["acquisition_time"],
                        "committed_at": res["committed_at"],
                        "source_content_hash": res["source_content_hash"],
                        "extracted_channels": res["extracted_channels"],
                    })
            except Exception as exc:
                if isinstance(exc, SharedLeaseLostError) or exc.__class__.__name__ in (
                    "LeaseLostError",
                    "StaleFencingGenerationError",
                ):
                    raise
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
            "fencing_generation": fencing_generation,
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
        geometry_hash: Optional[str] = None,
        farm_id: Optional[str] = None,
    ) -> Optional[str]:
        idx_fn = self.reconstructor.load_checkpoint_index
        idx_kwargs: Dict[str, Any] = {}
        if geometry_hash and _supports_kwarg(idx_fn, "geometry_hash"):
            idx_kwargs["geometry_hash"] = geometry_hash
        if farm_id is not None and _supports_kwarg(idx_fn, "farm_id"):
            idx_kwargs["farm_id"] = farm_id
        idx = idx_fn(plot_id, tenant_id, namespace, **idx_kwargs)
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

    @staticmethod
    def _invoke_projection_builder(
        owner: Any,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: str,
        geometry_hash: str,
        valid_time_T: str,
        knowledge_cutoff_K: str,
        as_of_time: str,
    ) -> Optional[List[Dict[str, Any]]]:
        fn = getattr(owner, "build_verified_learning_projections", None)
        if not callable(fn):
            return None
        candidate_kwargs: Dict[str, Any] = {
            "plot_id": plot_id,
            "tenant_id": tenant_id,
            "farm_id": farm_id,
            "geometry_hash": geometry_hash,
            "valid_time_T": valid_time_T,
            "knowledge_cutoff_K": knowledge_cutoff_K,
            "as_of_time": as_of_time,
        }
        try:
            sig = inspect.signature(fn)
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            call_kwargs = (
                candidate_kwargs
                if has_var_kw
                else {k: v for k, v in candidate_kwargs.items() if k in sig.parameters}
            )
        except (TypeError, ValueError):
            call_kwargs = candidate_kwargs

        raw = fn(**call_kwargs)
        if isinstance(raw, Mapping):
            items = (
                raw.get("projections")
                if raw.get("projections") is not None
                else (
                    raw.get("learning_projections")
                    if raw.get("learning_projections") is not None
                    else raw.get("records")
                )
            )
            if isinstance(items, (list, tuple)):
                return [
                    r.to_dict() if hasattr(r, "to_dict") else dict(r)
                    for r in items
                    if hasattr(r, "to_dict") or isinstance(r, Mapping)
                ]
            return []
        if isinstance(raw, (list, tuple)):
            return [
                r.to_dict() if hasattr(r, "to_dict") else dict(r)
                for r in raw
                if hasattr(r, "to_dict") or isinstance(r, Mapping)
            ]
        return []

    def _build_verified_learning_projections(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: str,
        geometry_hash: str,
        valid_time_T: str,
        knowledge_cutoff_K: str,
        as_of_time: str,
        issuances_pre: Sequence[Mapping[str, Any]],
        all_scores_pre: Sequence[Mapping[str, Any]],
        scored_now_fallback: Sequence[Mapping[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Join verified ledger scores with immutable issuances for strict affirmative learning admission."""
        from_pipeline = self._invoke_projection_builder(
            self.scoring_pipeline,
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            valid_time_T=valid_time_T,
            knowledge_cutoff_K=knowledge_cutoff_K,
            as_of_time=as_of_time,
        )
        if from_pipeline is not None:
            return from_pipeline

        from_ledger = self._invoke_projection_builder(
            self.ledger,
            plot_id=plot_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
            geometry_hash=geometry_hash,
            valid_time_T=valid_time_T,
            knowledge_cutoff_K=knowledge_cutoff_K,
            as_of_time=as_of_time,
        )
        if from_ledger is not None:
            return from_ledger

        raw_scores = list(all_scores_pre) if all_scores_pre else list(scored_now_fallback)
        if not issuances_pre:
            return [
                r.to_dict() if hasattr(r, "to_dict") else dict(r)
                for r in raw_scores
                if hasattr(r, "to_dict") or isinstance(r, Mapping)
            ]

        iss_by_id = {str(r.get("forecast_id") or ""): dict(r) for r in issuances_pre if isinstance(r, Mapping)}
        projected: List[Dict[str, Any]] = []
        for raw_s in raw_scores:
            scr = raw_s.to_dict() if hasattr(raw_s, "to_dict") else (dict(raw_s) if isinstance(raw_s, Mapping) else None)
            if scr is None:
                continue
            fid = str(scr.get("forecast_id") or "")
            iss = iss_by_id.get(fid)
            if iss is not None:
                for key in (
                    "model_version",
                    "calibration_version",
                    "issuance_authority_mode",
                    "prospective_qualification_eligible",
                    "issued_at",
                    "horizon_days",
                    "bma_weights",
                ):
                    if key not in scr or scr.get(key) is None:
                        if key in iss:
                            scr[key] = iss[key]
            projected.append(scr)
        return projected

    def _load_production_grid_and_frozen_checkpoints(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        namespace: str,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        polygon_geojson: Optional[Dict[str, Any]],
        recon_out: Mapping[str, Any],
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        """Resolve real canonical parcel grid + frozen prior spatial checkpoints from reconstructor."""
        eff_grid: Optional[Dict[str, Any]] = (
            build_canonical_parcel_grid(polygon_geojson) if polygon_geojson else None
        )
        recon_grid = recon_out.get("canonical_grid")
        if isinstance(recon_grid, Mapping):
            if eff_grid is None:
                eff_grid = dict(recon_grid)
            else:
                merged = dict(eff_grid)
                for k, v in recon_grid.items():
                    if v is not None and (k != "inside_mask" or merged.get("inside_mask") is None):
                        merged[k] = v
                eff_grid = merged

        eff_geom = str(geometry_hash or "").strip()
        frozen_checkpoints: List[Dict[str, Any]] = []
        if hasattr(self.reconstructor, "load_checkpoint_index") and hasattr(self.reconstructor, "load_checkpoint"):
            idx_fn = self.reconstructor.load_checkpoint_index
            cp_fn = self.reconstructor.load_checkpoint
            idx_kwargs: Dict[str, Any] = {}
            if eff_geom and _supports_kwarg(idx_fn, "geometry_hash"):
                idx_kwargs["geometry_hash"] = eff_geom
            if farm_id is not None and _supports_kwarg(idx_fn, "farm_id"):
                idx_kwargs["farm_id"] = farm_id
            try:
                cp_idx = idx_fn(plot_id, tenant_id, namespace, **idx_kwargs)
            except Exception:
                cp_idx = {}
            cp_kwargs: Dict[str, Any] = {}
            if eff_geom and _supports_kwarg(cp_fn, "geometry_hash"):
                cp_kwargs["geometry_hash"] = eff_geom
            if farm_id is not None and _supports_kwarg(cp_fn, "farm_id"):
                cp_kwargs["farm_id"] = farm_id
            for cp_id in list((cp_idx or {}).get("active_chain") or ()):
                try:
                    cp = cp_fn(plot_id, str(cp_id), tenant_id, namespace, **cp_kwargs)
                except Exception:
                    cp = None
                if cp is None:
                    continue
                cp_geom = str(
                    cp.get("geometry_hash") if isinstance(cp, Mapping) else (getattr(cp, "geometry_hash", None) or "")
                ).strip()
                if eff_geom and cp_geom and cp_geom != eff_geom:
                    continue
                comm_at: Optional[str] = None
                seg = getattr(cp, "trajectory_segment", None) or ()
                if seg:
                    last_seg = seg[-1]
                    if isinstance(last_seg, Mapping):
                        raw_c = (
                            last_seg.get("committed_at")
                            if last_seg.get("committed_at") is not None
                            else last_seg.get("knowledge_committed_at")
                        )
                        if raw_c is not None and str(raw_c).strip():
                            comm_at = str(raw_c)
                cp_entry: Dict[str, Any] = {
                    "checkpoint_id": getattr(cp, "checkpoint_id", str(cp_id)),
                    "geometry_hash": cp_geom or eff_geom or None,
                    "cutoff_valid_time": getattr(cp, "cutoff_valid_time", None),
                    "last_obs_time": getattr(cp, "last_obs_time", None),
                    "knowledge_cutoff_time": getattr(cp, "knowledge_cutoff_time", None),
                    "committed_at": comm_at,
                    "input_manifest_hash": getattr(cp, "input_manifest_hash", None),
                    "model_version": getattr(cp, "model_version", None),
                    "model_config_id": getattr(cp, "model_version", None),
                    "last_obs_event_id": getattr(cp, "last_obs_event_id", None),
                    "state_means": dict(getattr(cp, "state_means", None) or {}),
                    "state_stds": dict(getattr(cp, "state_stds", None) or {}),
                    "state_covariance": getattr(cp, "state_covariance", None),
                    "per_node_means": dict(getattr(cp, "per_node_means", None) or {}),
                    "per_node_stds": dict(getattr(cp, "per_node_stds", None) or {}),
                    "trajectory_segment": list(seg),
                }
                if hasattr(self.reconstructor, "_load_spatial_arrays"):
                    try:
                        sp_fn = self.reconstructor._load_spatial_arrays
                        if farm_id is not None and _supports_kwarg(sp_fn, "farm_id"):
                            sp_arrs = sp_fn(cp, farm_id=farm_id)
                        else:
                            sp_arrs = sp_fn(cp)
                    except Exception:
                        sp_arrs = None
                    if isinstance(sp_arrs, Mapping):
                        for arr_k in ("spatial_delta", "spatial_var", "spatial_obs_count", "inside_mask"):
                            if arr_k in sp_arrs:
                                cp_entry[arr_k] = sp_arrs[arr_k]
                frozen_checkpoints.append(cp_entry)

        return eff_grid, frozen_checkpoints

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
        discover_from_scene_store: bool = True,
        acquisition_adapter: Optional[ObservationAcquisitionAdapter] = None,
        issue_next_forecasts: bool = True,
        forecast_horizons_days: Sequence[int] = (7, 14, 30),
        emit_worldline_posterior: bool = False,
        crop_identity_verified: Optional[bool] = None,
        crop_confirmed_at: Optional[str] = None,
        current_bma_weights: Optional[Mapping[str, float]] = None,
        current_q_scale: float = 1.0,
        current_r_scale: float = 1.0,
        historical_walkforward_residuals: Sequence[Any] = (),
        min_verified_samples: int = 15,
        max_relative_step: float = 0.15,
        heldout_validation_fraction: float = 0.30,
        enforce_weather_publication_lag: bool = True,
        strict_weather_availability: bool = True,
        execution_authority_mode: str = "LIVE_PROSPECTIVE_QUALIFYING",
        previously_used_validation_obs_ids: Sequence[str] = (),
        candidate_model_executor: Optional[Any] = None,
        stage_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        fencing_guard: Optional[Callable[[], Any]] = None,
        fencing_generation: Optional[int] = None,
        prior_event_history: Sequence[Mapping[str, Any]] = (),
        refresh_weather: Optional[bool] = None,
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

        # V41-P1-04: Server-Authoritative Strict Weather & Issuance Authority Policy
        eff_authority_mode = str(execution_authority_mode or "").strip().upper()
        if eff_authority_mode not in EXECUTION_AUTHORITY_MODES:
            raise ValueError(
                f"invalid_execution_authority_mode:{execution_authority_mode!r}:allowed={EXECUTION_AUTHORITY_MODES}"
            )
        if eff_authority_mode == "LIVE_PROSPECTIVE_QUALIFYING":
            if (not bool(strict_weather_availability)) or (not bool(enforce_weather_publication_lag)):
                raise ProspectiveLedgerError("live_prospective_cycle_forbids_relaxed_weather_authority")
        elif eff_authority_mode == "DIAGNOSTIC_NON_QUALIFYING":
            if bool(issue_next_forecasts):
                raise ProspectiveLedgerError(
                    "diagnostic_non_qualifying_cycle_forbids_live_prospective_issuance"
                )

        eff_store = scene_store if scene_store is not None else self.scene_store
        eff_adapter = acquisition_adapter if acquisition_adapter is not None else self.acquisition_adapter
        eff_ns = str(namespace or "default").strip() or "default"
        eff_daily_weather: Optional[Dict[str, Dict[str, Any]]] = (
            dict(daily_weather) if isinstance(daily_weather, Mapping) else daily_weather
        )
        executed_dt = datetime.now(timezone.utc)
        executed_iso = executed_dt.isoformat()

        expected_scope_hash = _compute_expected_scope_hash(
            tenant_id=t_id,
            farm_id=f_id,
            plot_id=p_id,
            geometry_hash=g_hash,
            namespace=eff_ns,
        )
        eff_fencing_generation = fencing_generation
        if fencing_guard is not None or fencing_generation is not None:
            eff_fencing_generation = resolve_and_validate_fencing_generation(
                fencing_guard=fencing_guard,
                fencing_generation=fencing_generation,
                expected_scope_hash=expected_scope_hash,
            )

        if eff_fencing_generation is not None:
            seen_comp_ids: Set[int] = set()
            for comp in (
                self.worldline,
                self.reconstructor,
                self.ledger,
                getattr(self, "acquisition_queue", None),
                eff_adapter,
                getattr(eff_adapter, "acquisition_queue", None),
                getattr(self, "scoring_pipeline", None),
            ):
                if comp is None or id(comp) in seen_comp_ids:
                    continue
                seen_comp_ids.add(id(comp))
                _advance_component_fencing_watermark(
                    comp,
                    plot_id=p_id,
                    tenant_id=t_id,
                    farm_id=f_id,
                    geometry_hash=g_hash,
                    namespace=eff_ns,
                    fencing_generation=eff_fencing_generation,
                    fencing_guard=fencing_guard,
                )

        # ---------------- Stage 1: Discover ----------------
        discovery_skipped_reason: Optional[str] = None
        acquisition_mode = str(getattr(eff_adapter, "acquisition_mode", "local_scene_store_scan"))
        external_download_performed = bool(getattr(eff_adapter, "external_satellite_download_performed", False))
        weather_refreshed = False
        if discover_from_scene_store:
            committed_keys = self._load_committed_scene_keys(
                plot_id=p_id,
                tenant_id=t_id,
                namespace=eff_ns,
                farm_id=f_id,
                geometry_hash=g_hash,
            )
            acq_fn = eff_adapter.acquire_uncommitted_scenes
            acq_kwargs: Dict[str, Any] = {
                "plot_id": p_id,
                "tenant_id": t_id,
                "geometry_hash": g_hash,
                "namespace": eff_ns,
                "scene_store": eff_store,
                "committed_keys": committed_keys,
            }
            if _supports_kwarg(acq_fn, "farm_id"):
                acq_kwargs["farm_id"] = f_id
            if fencing_guard is not None and _supports_kwarg(acq_fn, "fencing_guard"):
                acq_kwargs["fencing_guard"] = fencing_guard
            if eff_fencing_generation is not None and _supports_kwarg(acq_fn, "fencing_generation"):
                acq_kwargs["fencing_generation"] = eff_fencing_generation
            if (fencing_guard is not None and "fencing_guard" not in acq_kwargs) or (
                eff_fencing_generation is not None and "fencing_generation" not in acq_kwargs
            ):
                resolve_and_validate_fencing_generation(
                    fencing_guard=fencing_guard,
                    fencing_generation=eff_fencing_generation,
                    expected_scope_hash=expected_scope_hash,
                )
            if polygon_geojson is not None and _supports_kwarg(acq_fn, "polygon_geojson"):
                acq_kwargs["polygon_geojson"] = polygon_geojson
            if refresh_weather is not None and _supports_kwarg(acq_fn, "refresh_weather"):
                acq_kwargs["refresh_weather"] = bool(refresh_weather)

            acq_res = acq_fn(**acq_kwargs)
            if isinstance(acq_res, Mapping):
                discovered = list(acq_res.get("scenes") or [])
                if acq_res.get("acquisition_mode"):
                    acquisition_mode = str(acq_res["acquisition_mode"])
                if "external_satellite_download_performed" in acq_res:
                    external_download_performed = bool(acq_res["external_satellite_download_performed"])
                if "weather_refreshed" in acq_res:
                    weather_refreshed = bool(acq_res["weather_refreshed"])
                refreshed_wx = (
                    acq_res.get("refreshed_weather")
                    if isinstance(acq_res.get("refreshed_weather"), Mapping)
                    else (
                        acq_res.get("daily_weather")
                        if isinstance(acq_res.get("daily_weather"), Mapping)
                        else (
                            (acq_res.get("weather_refresh_result") or {}).get("daily_weather")
                            if isinstance(acq_res.get("weather_refresh_result"), Mapping)
                            and isinstance((acq_res.get("weather_refresh_result") or {}).get("daily_weather"), Mapping)
                            else None
                        )
                    )
                )
                if isinstance(refreshed_wx, Mapping) and refreshed_wx:
                    merged_wx = dict(eff_daily_weather or {})
                    for k_day, v_row in refreshed_wx.items():
                        if isinstance(v_row, Mapping):
                            merged_wx[str(k_day)[:10]] = dict(v_row)
                    eff_daily_weather = merged_wx
                    weather_refreshed = True
            else:
                discovered = []
        else:
            discovered = []
            discovery_skipped_reason = "discover_from_scene_store_disabled"
            external_download_performed = False

        stage1_discover = {
            "discovered_count": len(discovered),
            "scene_ids": [d["scene_id"] for d in discovered],
            "discover_from_scene_store": bool(discover_from_scene_store),
            "discovery_skipped_reason": discovery_skipped_reason,
            "acquisition_mode": acquisition_mode,
            "external_satellite_download_performed": external_download_performed,
            "weather_refreshed": weather_refreshed,
            "fencing_generation": eff_fencing_generation,
        }
        if stage_callback is not None:
            stage_callback("discover", dict(stage1_discover))

        # ---------------- Stage 2: Admit ----------------
        if discovered:
            admit_out = self.admit_discovered_scenes(
                plot_id=p_id,
                tenant_id=t_id,
                geometry_hash=g_hash,
                discovered_scenes=discovered,
                polygon_geojson=polygon_geojson,
                namespace=eff_ns,
                farm_id=f_id,
                scene_store=eff_store,
                fencing_guard=fencing_guard,
                fencing_generation=eff_fencing_generation,
            )
        else:
            admit_out = {
                "admitted_count": 0,
                "already_committed_count": 0,
                "rejected_count": 0,
                "admitted_events": [],
                "already_committed": [],
                "rejected_scenes": [],
                "fencing_generation": eff_fencing_generation,
            }
        if stage_callback is not None:
            stage_callback("admit", dict(admit_out))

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
            plot_id=p_id, tenant_id=t_id, namespace=eff_ns, geometry_hash=g_hash, farm_id=f_id
        )

        reconcile_fn = self.ledger.reconcile_with_worldline
        reconcile_kwargs: Dict[str, Any] = {
            "plot_id": p_id,
            "tenant_id": t_id,
            "farm_id": f_id,
            "geometry_hash": g_hash,
            "worldline": self.worldline,
            "namespace": eff_ns,
            "scene_store": eff_store,
            "polygon_geojson": polygon_geojson,
            "as_of_time": eff_as_of_iso,
            "prediction_source": prediction_source,
        }
        reconcile_accepts_guard = _supports_kwarg(reconcile_fn, "fencing_guard")
        reconcile_accepts_gen = _supports_kwarg(reconcile_fn, "fencing_generation")
        if fencing_guard is not None and reconcile_accepts_guard:
            reconcile_kwargs["fencing_guard"] = fencing_guard
        if eff_fencing_generation is not None and reconcile_accepts_gen:
            reconcile_kwargs["fencing_generation"] = eff_fencing_generation
        if (fencing_guard is not None and not reconcile_accepts_guard) or (
            eff_fencing_generation is not None and not reconcile_accepts_gen
        ):
            resolve_and_validate_fencing_generation(
                fencing_guard=fencing_guard,
                fencing_generation=eff_fencing_generation,
                expected_scope_hash=expected_scope_hash,
            )
        rec_out = reconcile_fn(**reconcile_kwargs)

        post_score_checkpoint_id = self._current_tail_checkpoint_id(
            plot_id=p_id, tenant_id=t_id, namespace=eff_ns, geometry_hash=g_hash, farm_id=f_id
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
            "fencing_generation": eff_fencing_generation,
        }
        if stage_callback is not None:
            stage_callback("pre_assimilation_scoring", dict(stage3_scoring))

        # ---------------- Stage 4: Incremental Causal Assimilation ----------------
        recon_fn = self.reconstructor.reconstruct
        recon_kwargs: Dict[str, Any] = {
            "plot_id": p_id,
            "geometry_hash": g_hash,
            "tenant_id": t_id,
            "namespace": eff_ns,
            "valid_time_T": eff_as_of_iso,
            "knowledge_cutoff_K": eff_as_of_iso,
            "daily_weather": eff_daily_weather,
            "crop_context": crop_context,
            "soil_context": soil_context,
            "management_events": management_events,
            "polygon_geojson": polygon_geojson,
            "emit_worldline_posterior": emit_worldline_posterior,
            "crop_fusion": crop_fusion,
            "domain_chronology": domain_chronology,
            "enforce_weather_publication_lag": enforce_weather_publication_lag,
            "strict_weather_availability": strict_weather_availability,
        }
        if _supports_kwarg(recon_fn, "farm_id"):
            recon_kwargs["farm_id"] = f_id
        recon_accepts_guard = _supports_kwarg(recon_fn, "fencing_guard")
        recon_accepts_gen = _supports_kwarg(recon_fn, "fencing_generation")
        if fencing_guard is not None and recon_accepts_guard:
            recon_kwargs["fencing_guard"] = fencing_guard
        if eff_fencing_generation is not None and recon_accepts_gen:
            recon_kwargs["fencing_generation"] = eff_fencing_generation
        if (fencing_guard is not None and not recon_accepts_guard) or (
            eff_fencing_generation is not None and not recon_accepts_gen
        ):
            resolve_and_validate_fencing_generation(
                fencing_guard=fencing_guard,
                fencing_generation=eff_fencing_generation,
                expected_scope_hash=expected_scope_hash,
            )
        recon_out = recon_fn(**recon_kwargs)
        post_assimilation_checkpoint_id = (
            str(recon_out.get("tail_checkpoint_id"))
            if recon_out.get("tail_checkpoint_id")
            else self._current_tail_checkpoint_id(
                plot_id=p_id, tenant_id=t_id, namespace=eff_ns, geometry_hash=g_hash, farm_id=f_id
            )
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
            "strict_weather_availability": bool(strict_weather_availability),
            "fencing_generation": eff_fencing_generation,
            "state_means": dict(recon_out.get("state_means") or {}),
            "state_stds": dict(recon_out.get("state_stds") or {}),
        }
        if stage_callback is not None:
            stage_callback("assimilation", dict(stage4_assimilation))

        # ---------------- Stage 5: Next-Cycle Live Forecast Issuance (Single Canonical Delegation -> V4-P1-03) ----------------
        next_cycle_ids: List[str] = []
        next_cycle_duplicate_ids: List[str] = []
        next_cycle_issued_at: Optional[str] = None
        next_cycle_cycle_id: Optional[str] = None
        next_cycle_weather_prov: Dict[str, Any] = {}
        next_cycle_domain_ctx: Dict[str, Any] = {}
        issuance_skipped_reason: Optional[str] = None
        if issue_next_forecasts:
            if int(recon_out.get("observation_count") or 0) <= 0:
                issuance_skipped_reason = "no_qualified_observations_assimilated"
            else:
                issue_fn = self.scoring_pipeline.issue_canonical_prospective_forecasts
                issue_kwargs: Dict[str, Any] = {
                    "tenant_id": t_id,
                    "farm_id": f_id,
                    "plot_id": p_id,
                    "geometry_hash": g_hash,
                    "namespace": eff_ns,
                    "forecast_horizons_days": forecast_horizons_days,
                    "polygon_geojson": polygon_geojson,
                    "daily_weather": eff_daily_weather,
                    "crop_context": crop_context,
                    "soil_context": soil_context,
                    "management_events": management_events,
                    "crop_fusion": crop_fusion,
                    "domain_chronology": domain_chronology,
                    "reconstructor": self.reconstructor,
                    "strict_weather_availability": strict_weather_availability,
                    "enforce_weather_publication_lag": enforce_weather_publication_lag,
                    "forecast_id_prefix": "auto",
                    "skip_reconstruct_if_fresh": True,
                }
                issue_accepts_guard = _supports_kwarg(issue_fn, "fencing_guard")
                issue_accepts_gen = _supports_kwarg(issue_fn, "fencing_generation")
                if fencing_guard is not None and issue_accepts_guard:
                    issue_kwargs["fencing_guard"] = fencing_guard
                if eff_fencing_generation is not None and issue_accepts_gen:
                    issue_kwargs["fencing_generation"] = eff_fencing_generation
                if (fencing_guard is not None and not issue_accepts_guard) or (
                    eff_fencing_generation is not None and not issue_accepts_gen
                ):
                    resolve_and_validate_fencing_generation(
                        fencing_guard=fencing_guard,
                        fencing_generation=eff_fencing_generation,
                        expected_scope_hash=expected_scope_hash,
                    )
                issue_out = issue_fn(**issue_kwargs)
                next_cycle_issued_at = issue_out.get("issued_at")
                next_cycle_cycle_id = issue_out.get("issuance_cycle_id")
                next_cycle_ids = list(issue_out.get("issued_forecast_ids") or [])
                next_cycle_duplicate_ids = list(issue_out.get("duplicate_skipped_ids") or [])
                next_cycle_weather_prov = dict(issue_out.get("weather_provenance_summary") or {})
                next_cycle_domain_ctx = dict(issue_out.get("domain_context_summary") or {})
        else:
            issuance_skipped_reason = "issue_next_forecasts_disabled"

        stage5_issuance = {
            "enabled": bool(issue_next_forecasts),
            "issued_at_server_utc": next_cycle_issued_at,
            "issuance_cycle_id": next_cycle_cycle_id,
            "issued_count": len(next_cycle_ids),
            "next_cycle_issuances": next_cycle_ids,
            "duplicate_skipped_ids": next_cycle_duplicate_ids,
            "weather_provenance_summary": next_cycle_weather_prov,
            "domain_context_summary": next_cycle_domain_ctx,
            "strict_weather_availability": bool(strict_weather_availability),
            "skipped_reason": issuance_skipped_reason,
            "legacy_pre_v3_preserved": True,
            "fencing_generation": eff_fencing_generation,
        }
        if stage_callback is not None:
            stage_callback("next_cycle_issuance", dict(stage5_issuance))

        # ---------------- Stage 6: Intervention Intelligence, Learning & Qualification ----------------
        recon_trajectory = list(recon_out.get("trajectory") or [])
        eval_fn = self.intervention_evaluator.evaluate_interventions_and_events
        eval_kwargs: Dict[str, Any] = {
            "trajectory": recon_trajectory,
            "daily_weather": eff_daily_weather,
            "management_events": management_events,
            "valid_time_T": eff_as_of_iso,
            "knowledge_cutoff_K": eff_as_of_iso,
            "event_memory": recon_out.get("event_memory") or None,
            "soil_context": soil_context,
        }
        if _supports_kwarg(eval_fn, "prior_event_history"):
            eval_kwargs["prior_event_history"] = prior_event_history
        intervention_report = eval_fn(**eval_kwargs)

        qualification = self.scoring_pipeline.evaluate_continuous_qualification(
            plot_id=p_id,
            tenant_id=t_id,
            farm_id=f_id,
            geometry_hash=g_hash,
            crop_identity_verified=crop_identity_verified,
            crop_confirmed_at=crop_confirmed_at,
            as_of_time=eff_as_of_iso,
        )

        bma_w = dict(current_bma_weights) if current_bma_weights else dict(_DEFAULT_BMA_WEIGHTS)
        projected_learning_scores = self._build_verified_learning_projections(
            plot_id=p_id,
            tenant_id=t_id,
            farm_id=f_id,
            geometry_hash=g_hash,
            valid_time_T=eff_as_of_iso,
            knowledge_cutoff_K=eff_as_of_iso,
            as_of_time=eff_as_of_iso,
            issuances_pre=issuances_pre,
            all_scores_pre=all_scores_pre,
            scored_now_fallback=list(rec_out.get("scored_receipts") or []),
        )

        if candidate_model_executor is None and recon_trajectory:
            eff_canonical_grid, frozen_checkpoints = self._load_production_grid_and_frozen_checkpoints(
                plot_id=p_id,
                tenant_id=t_id,
                namespace=eff_ns,
                farm_id=f_id,
                geometry_hash=g_hash,
                polygon_geojson=polygon_geojson,
                recon_out=recon_out,
            )
            if eff_canonical_grid is not None or polygon_geojson is not None:
                eff_candidate_executor: Optional[Any] = ASMAEProductionGridCandidateModelExecutor(
                    canonical_grid=eff_canonical_grid,
                    frozen_checkpoints=frozen_checkpoints,
                    polygon_geojson=polygon_geojson,
                    trajectory=recon_trajectory,
                    daily_weather=eff_daily_weather,
                    crop_context=crop_context,
                    soil_context=soil_context,
                    management_events=management_events,
                    learning_replay_mode=LEARNING_MODE_CAUSAL_FORECASTING_REPLAY,
                )
            else:
                eff_candidate_executor = ASMAESpatialCandidateModelExecutor(
                    trajectory=recon_trajectory,
                    daily_weather=eff_daily_weather,
                    crop_context=crop_context,
                    soil_context=soil_context,
                    management_events=management_events,
                    polygon_geojson=polygon_geojson,
                    learning_replay_mode=LEARNING_MODE_CAUSAL_FORECASTING_REPLAY,
                )
        else:
            eff_candidate_executor = candidate_model_executor

        learn_fn = self.scientific_learner.propose_controlled_update
        learn_kwargs: Dict[str, Any] = {
            "current_bma_weights": bma_w,
            "current_q_scale": current_q_scale,
            "current_r_scale": current_r_scale,
            "prospective_score_receipts": projected_learning_scores,
            "historical_walkforward_residuals": historical_walkforward_residuals,
            "min_verified_samples": min_verified_samples,
            "max_relative_step": max_relative_step,
            "heldout_validation_fraction": heldout_validation_fraction,
            "plot_qualified": bool(qualification.get("qualification_passed")),
            "as_of_time": eff_as_of_iso,
            "knowledge_cutoff_K": eff_as_of_iso,
            "previously_used_validation_obs_ids": previously_used_validation_obs_ids,
            "candidate_model_executor": eff_candidate_executor,
        }
        if _supports_kwarg(learn_fn, "require_tier3_spatial_qualification"):
            learn_kwargs["require_tier3_spatial_qualification"] = True
        if _supports_kwarg(learn_fn, "require_production_grid_qualification"):
            learn_kwargs["require_production_grid_qualification"] = True
        learning_proposal = learn_fn(**learn_kwargs)

        learning_projection_count = len(projected_learning_scores)
        learning_execution_mode = str(learning_proposal.get("execution_mode") or "WITHHELD_NOT_EXECUTED")
        stage6_intel = {
            "intervention_contract_version": intervention_report.get("contract_version"),
            "learning_status": learning_proposal.get("status"),
            "learning_execution_mode": learning_execution_mode,
            "learning_tier": int(learning_proposal.get("learning_tier") or 0),
            "learning_projection_count": learning_projection_count,
            "execution_authority_mode": eff_authority_mode,
            "fencing_generation": eff_fencing_generation,
            "qualification_status": qualification.get("qualification_status"),
            "qualification_passed": bool(qualification.get("qualification_passed")),
        }
        if fencing_guard is not None or eff_fencing_generation is not None:
            resolve_and_validate_fencing_generation(
                fencing_guard=fencing_guard,
                fencing_generation=eff_fencing_generation,
                expected_scope_hash=expected_scope_hash,
            )
        if stage_callback is not None:
            stage_callback("intelligence_and_learning", dict(stage6_intel))

        stages = {
            "discover": stage1_discover,
            "admit": admit_out,
            "pre_assimilation_scoring": stage3_scoring,
            "assimilation": stage4_assimilation,
            "next_cycle_issuance": stage5_issuance,
            "intelligence_and_learning": stage6_intel,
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
            "namespace": eff_ns,
            "execution_authority_mode": eff_authority_mode,
            "learning_projection_count": learning_projection_count,
            "learning_execution_mode": learning_execution_mode,
            "fencing_generation": eff_fencing_generation,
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
    "EXECUTION_AUTHORITY_MODES",
    "LocalSceneStoreDiscoveryAdapter",
    "ObservationAcquisitionAdapter",
]

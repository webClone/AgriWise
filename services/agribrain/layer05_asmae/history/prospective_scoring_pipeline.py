"""Real-Time Prospective Observation-to-Score Pipeline & Continuous Qualification Tracker (V3.1-B).

Bridges live physical satellite/sensor arrivals in ``SceneProductStore`` and
``CanonicalWorldlineService`` to the immutable V3 ``ProspectiveForecastLedger``:
  1. Authoritative observation ingestion (cryptographic SHA-256 verification over
     on-disk ``.npz`` band arrays, zero trust for caller-supplied ``y_obs`` scalars
     or retroactive ``committed_at`` timestamps, idempotent worldline commit).
  2. Automatic 4-part scoped forecast matching, scalar + aligned 2D pixel spatial
     verification, duplicate-delivery idempotency, and optional next-cycle forward
     issuance (``+7d``, ``+14d``, ``+30d``).
  3. Continuous scientific qualification gate evaluation strictly over worldline-verified
     scores with frozen-at-issuance persistence baselines.
"""

from __future__ import annotations

import hashlib
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import numpy as np

from services.agribrain.geometry_contract import compute_geometry_hash
from services.agribrain.world_model.canonical_worldline import (
    CanonicalWorldlineService,
    WorldlineEventProposal,
    _parse_utc_iso,
)

from .historical_state_reconstructor import (
    HistoricalStateReconstructor,
    _load_scene_raster_observations,
    _resolve_safe_dir,
    build_canonical_parcel_grid,
)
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


def _strip_sha256_prefix(digest: str) -> str:
    clean = str(digest or "").strip().lower()
    if clean.startswith("sha256:"):
        return clean[len("sha256:") :]
    return clean


def _is_valid_sha256_hex(hex_str: str) -> bool:
    return len(hex_str) == 64 and all(ch in "0123456789abcdef" for ch in hex_str)


class ProspectiveObservationScoringPipeline:
    """End-to-end prospective observation ingestion, scoring, and qualification pipeline."""

    def __init__(
        self,
        *,
        worldline: CanonicalWorldlineService,
        ledger: Optional[ProspectiveForecastLedger] = None,
        ledger_root: Optional[Path] = None,
        scene_store: Any = None,
        reconstructor: Optional[HistoricalStateReconstructor] = None,
    ) -> None:
        if worldline is None:
            raise ValueError("worldline is required for ProspectiveObservationScoringPipeline")
        self.worldline = worldline
        if ledger is not None:
            if not bool(ledger.require_worldline_proof):
                raise ObservationQualificationError(
                    "ProspectiveObservationScoringPipeline requires ledger.require_worldline_proof=True"
                )
            self.ledger = ledger
        else:
            eff_root = Path(ledger_root) if ledger_root is not None else (self.worldline.root.parent / "prospective_forecast_ledger")
            self.ledger = ProspectiveForecastLedger(eff_root, require_worldline_proof=True)
        self.scene_store = scene_store
        self.reconstructor = reconstructor

    @staticmethod
    def _validate_physical_source_and_quality(
        meta: Mapping[str, Any],
        *,
        authority_fallback: str = "",
    ) -> Tuple[str, Optional[float], Optional[float], Optional[float]]:
        source_raw = str(meta.get("source") or authority_fallback or "").strip().lower()
        role_raw = str(meta.get("observation_role") or "").strip().lower()
        if not source_raw:
            raise ObservationQualificationError("missing_physical_observation_source")
        if any(bad in source_raw for bad in _DISALLOWED_SYNTHETIC_SOURCES) or any(
            bad in role_raw for bad in _DISALLOWED_SYNTHETIC_SOURCES
        ):
            raise ObservationQualificationError(f"synthetic_or_disallowed_source:{source_raw}")
        if not any(src in source_raw for src in _ADMITTED_PHYSICAL_SOURCES):
            raise ObservationQualificationError(f"unrecognized_physical_source:{source_raw}")

        is_probe = any(k in source_raw for k in ("probe", "sensor"))
        cloud = _finite_float_or_none(meta.get("cloud_score"))
        valid_frac = _finite_float_or_none(meta.get("valid_pixel_fraction"))
        qual = _finite_float_or_none(meta.get("quality_score"))
        if not is_probe:
            if cloud is not None and cloud > 0.35:
                raise ObservationQualificationError(f"cloud_score_exceeded:{cloud}")
            if valid_frac is not None and valid_frac < 0.50:
                raise ObservationQualificationError(f"valid_pixel_fraction_too_low:{valid_frac}")
            if qual is not None and qual < 0.40:
                raise ObservationQualificationError(f"quality_score_below_gate:{qual}")
        return source_raw, cloud, valid_frac, qual

    @staticmethod
    def _verify_and_hash_scene_rasters(
        *,
        qualified_scene: Mapping[str, Any],
        scene_store: Any,
        plot_id: str,
        source_raw: str,
    ) -> Tuple[str, Path]:
        """Compute canonical sha256:<hex> directly over decoded .npz raster band arrays on disk."""
        if scene_store is None or not hasattr(scene_store, "base_dir") or not hasattr(scene_store, "raster_store"):
            raise ObservationQualificationError("scene_store_with_raster_store_required_for_qualified_scene")

        scene_id = str(qualified_scene.get("scene_id") or "").strip()
        if not scene_id:
            raise ObservationQualificationError("qualified_scene_missing_scene_id")

        caller_hash_raw = str(
            qualified_scene.get("source_content_hash")
            or qualified_scene.get("content_hash")
            or ""
        ).strip()
        if caller_hash_raw:
            lower_h = caller_hash_raw.lower()
            if lower_h in {"hash_mock", "mock", "unverified"} or "mock" in lower_h:
                raise ObservationQualificationError(f"rejected_mock_source_content_hash:{caller_hash_raw}")
            if not _is_valid_sha256_hex(_strip_sha256_prefix(caller_hash_raw)):
                raise ObservationQualificationError(f"malformed_source_content_hash:{caller_hash_raw}")

        store_base = Path(str(scene_store.base_dir))
        safe_dir = _resolve_safe_dir(store_base, plot_id, dict(qualified_scene))
        if safe_dir is None or not safe_dir.is_dir() or not (safe_dir / "metadata.json").is_file():
            raise ObservationQualificationError(
                f"missing_scene_raster_directory_or_metadata:{plot_id}:{scene_id}"
            )

        if "s2" in source_raw or "sentinel2" in source_raw or "sentinel-2" in source_raw:
            if not (safe_dir / "B04.npz").is_file() or not (safe_dir / "B08.npz").is_file():
                raise ObservationQualificationError(f"missing_required_s2_npz_bands:{scene_id}")
        elif "s1" in source_raw or "sentinel1" in source_raw or "sentinel-1" in source_raw:
            if not (safe_dir / "VV.npz").is_file():
                raise ObservationQualificationError(f"missing_required_s1_vv_npz_band:{scene_id}")

        npz_files = sorted(safe_dir.glob("*.npz"), key=lambda p: p.name)
        if not npz_files:
            raise ObservationQualificationError(f"no_npz_band_files_found_in_scene_store:{scene_id}")

        hasher = hashlib.sha256()
        for npz_path in npz_files:
            try:
                band_arr = np.asarray(scene_store.raster_store.load_band(str(npz_path)), dtype=np.float64)
            except Exception as exc:
                raise ObservationQualificationError(
                    f"corrupt_or_unreadable_npz_band:{npz_path.name}:{exc}"
                ) from exc
            if band_arr.size == 0 or not np.any(np.isfinite(band_arr)):
                raise ObservationQualificationError(f"empty_or_all_nan_npz_band:{npz_path.name}")
            canon = np.ascontiguousarray(band_arr, dtype="<f8")
            hasher.update(f"{npz_path.name}:{canon.shape}:{canon.dtype}".encode("utf-8"))
            hasher.update(canon.tobytes())

        computed_hex = hasher.hexdigest()
        computed_hash = f"sha256:{computed_hex}"

        if caller_hash_raw and _strip_sha256_prefix(caller_hash_raw) != computed_hex:
            raise ObservationQualificationError(
                f"source_content_hash_mismatch_against_on_disk_rasters:{caller_hash_raw}!={computed_hash}"
            )
        return computed_hash, safe_dir

    def ingest_and_score_observation(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: str,
        geometry_hash: str,
        polygon_geojson: Optional[Dict[str, Any]] = None,
        namespace: str = "default",
        observation_event_id: Optional[str] = None,
        qualified_scene: Optional[Mapping[str, Any]] = None,
        scene_store: Any = None,
        as_of_time: Optional[str] = None,
        prediction_source: str = "calibrated",
        issue_next_forecasts: bool = False,
        reconstructor: Optional[HistoricalStateReconstructor] = None,
        daily_weather: Optional[Dict[str, Dict[str, Any]]] = None,
        crop_context: Optional[Dict[str, Any]] = None,
        soil_context: Optional[Dict[str, Any]] = None,
        management_events: Optional[List[Any]] = None,
        crop_fusion: Optional[Dict[str, Any]] = None,
        domain_chronology: Optional[Any] = None,
        forecast_horizons_days: Sequence[int] = (7, 14, 30),
        crop_identity_verified: Optional[bool] = None,
        **extra_kwargs: Any,
    ) -> Dict[str, Any]:
        """Authoritatively ingest/verify a physical observation, score matching forecasts, and update qualification."""
        forbidden_caller_keys = {"y_obs", "forged_y_obs", "obs_committed_at", "committed_at"}
        bad_extra = forbidden_caller_keys.intersection(extra_kwargs.keys())
        if bad_extra:
            raise ObservationQualificationError(
                f"caller_forged_observation_fields_rejected:{sorted(bad_extra)}"
            )
        if extra_kwargs:
            raise TypeError(f"Unexpected keyword arguments: {sorted(extra_kwargs.keys())}")

        p_id = str(plot_id or "").strip()
        t_id = str(tenant_id or "").strip()
        f_id = str(farm_id or "").strip()
        g_hash = str(geometry_hash or "").strip()
        if not p_id or not t_id or not f_id or not g_hash:
            raise ProspectiveLedgerError(
                f"complete_4part_scope_required:tenant_id={t_id},farm_id={f_id},plot_id={p_id},geometry_hash={g_hash}"
            )

        if polygon_geojson is not None and g_hash.startswith("sha256:") and _is_valid_sha256_hex(g_hash[7:]):
            computed_geom = compute_geometry_hash(polygon_geojson)
            if computed_geom != g_hash:
                raise ObservationQualificationError(
                    f"polygon_geojson_hash_mismatch:{computed_geom}!={g_hash}"
                )

        if (observation_event_id is None and qualified_scene is None) or (
            observation_event_id is not None and qualified_scene is not None
        ):
            raise ObservationQualificationError(
                "provide_exactly_one_of_observation_event_id_or_qualified_scene"
            )

        eff_scene_store = scene_store if scene_store is not None else self.scene_store
        if eff_scene_store is None and self.reconstructor is not None:
            eff_scene_store = self.reconstructor.scene_store

        already_committed = False
        extracted_channels: Dict[str, float] = {}

        if qualified_scene is not None:
            if not isinstance(qualified_scene, Mapping):
                raise ObservationQualificationError("qualified_scene_must_be_mapping")
            bad_scene_keys = forbidden_caller_keys.intersection(qualified_scene.keys())
            if bad_scene_keys:
                raise ObservationQualificationError(
                    f"caller_forged_y_obs_or_commit_time_rejected:{sorted(bad_scene_keys)}"
                )

            sc_geom = str(qualified_scene.get("geometry_hash") or "").strip()
            if sc_geom and sc_geom != g_hash:
                raise ObservationQualificationError(
                    f"geometry_hash_mismatch:{sc_geom}!={g_hash}"
                )

            source_raw, cloud, valid_frac, qual = self._validate_physical_source_and_quality(qualified_scene)
            acq_dt = _norm_utc_iso(
                qualified_scene.get("acquisition_time") or qualified_scene.get("acquisition_datetime"),
                field_name="qualified_scene.acquisition_time",
            )
            acq_iso = acq_dt.isoformat()
            scene_id = str(qualified_scene.get("scene_id") or "").strip()

            computed_hash, _ = self._verify_and_hash_scene_rasters(
                qualified_scene=qualified_scene,
                scene_store=eff_scene_store,
                plot_id=p_id,
                source_raw=source_raw,
            )

            can_grid = build_canonical_parcel_grid(polygon_geojson) if polygon_geojson else None
            # Strip any caller-supplied scalar metrics so extraction comes 100% from on-disk .npz rasters
            raster_probe_record = {
                "scene_id": scene_id,
                "provider_product_id": qualified_scene.get("provider_product_id"),
                "catalog_item_id": qualified_scene.get("catalog_item_id"),
                "source": source_raw,
                "acquisition_time": acq_iso,
                "source_content_hash": computed_hash,
                "metrics": {},
            }
            extracted_raw, _ = _load_scene_raster_observations(
                raster_probe_record,
                eff_scene_store,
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

            existing_events = self.worldline.load_all_events(
                plot_id=p_id,
                tenant_id=t_id,
                namespace=namespace,
                fail_on_corrupt=True,
            )
            matched_existing: Optional[Dict[str, Any]] = None
            for ev in existing_events:
                if str(ev.get("event_type") or "") != "OBSERVATION_QUALIFIED":
                    continue
                oq_ev = (ev.get("payload") or {}).get("observation_qualified") or {}
                ev_sid = str(oq_ev.get("scene_id") or "").strip()
                ev_gh = str(oq_ev.get("geometry_hash") or "").strip()
                ev_ch = _strip_sha256_prefix(str(oq_ev.get("source_content_hash") or ""))
                if ev_sid == scene_id and ev_gh == g_hash and ev_ch == _strip_sha256_prefix(computed_hash):
                    matched_existing = ev
                    break

            if matched_existing is not None:
                already_committed = True
                committed_event = matched_existing
            else:
                res_m = _finite_float_or_none(
                    qualified_scene.get("resolution_m") or qualified_scene.get("raw_resolution_m")
                )
                if res_m is None:
                    res_m = 10.0 if ("s2" in source_raw or "sentinel2" in source_raw) else 20.0
                verified_metrics = {f"{ch}_mean": round(val, 6) for ch, val in sorted(extracted_channels.items())}
                oq_payload = {
                    "schema_version": "observation_qualified_v1",
                    "observation_role": "qualified_satellite_observation",
                    "geometry_hash": g_hash,
                    "scene_id": scene_id,
                    "source": source_raw,
                    "product_level": str(
                        qualified_scene.get("product_level")
                        or ("L2A" if ("s2" in source_raw or "sentinel2" in source_raw) else "GRD")
                    ),
                    "acquisition_time": acq_iso,
                    "cloud_score": float(cloud if cloud is not None else 0.0),
                    "quality_score": float(qual if qual is not None else 1.0),
                    "valid_pixel_fraction": float(valid_frac if valid_frac is not None else 1.0),
                    "raw_resolution_m": float(res_m),
                    "crs": str(qualified_scene.get("crs") or "EPSG:4326"),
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
                    authority_contract_version="auth_prospective_pipeline_v3",
                    authority_ref=f"verified_scene_store:{source_raw}",
                    state_schema_version="observation_qualified_v1",
                    observation_or_valid_time=acq_iso,
                )
                committed_event = self.worldline.commit_proposal(
                    plot_id=p_id,
                    proposal=proposal,
                    tenant_id=t_id,
                    namespace=namespace,
                    effective_at=acq_iso,
                )
            content_hash_out = computed_hash
        else:
            ev_id_clean = str(observation_event_id or "").strip()
            if not ev_id_clean:
                raise ObservationQualificationError("empty_observation_event_id")
            all_events = self.worldline.load_all_events(
                plot_id=p_id,
                tenant_id=t_id,
                namespace=namespace,
                fail_on_corrupt=True,
            )
            found_ev = next((e for e in all_events if str(e.get("event_id") or "") == ev_id_clean), None)
            if found_ev is None:
                raise ObservationQualificationError(f"unknown_worldline_observation_event_id:{ev_id_clean}")
            if str(found_ev.get("event_type") or "") != "OBSERVATION_QUALIFIED":
                raise ObservationQualificationError(f"non_observation_worldline_event:{ev_id_clean}")
            oq_ev = (found_ev.get("payload") or {}).get("observation_qualified") or {}
            if str(oq_ev.get("geometry_hash") or "").strip() != g_hash:
                raise ObservationQualificationError(
                    f"geometry_hash_mismatch:{oq_ev.get('geometry_hash')}!={g_hash}"
                )
            self._validate_physical_source_and_quality(
                oq_ev, authority_fallback=str(found_ev.get("authority_ref") or "")
            )
            content_hash_out = str(
                oq_ev.get("source_content_hash") or found_ev.get("evidence_set_hash") or ""
            ).strip()
            if not content_hash_out or "mock" in content_hash_out.lower():
                raise ObservationQualificationError("missing_or_mock_observation_content_hash")
            already_committed = True
            committed_event = found_ev
            can_grid = build_canonical_parcel_grid(polygon_geojson) if polygon_geojson else None
            ext_ev, _ = _load_scene_raster_observations(
                dict(oq_ev),
                eff_scene_store,
                p_id,
                polygon_geojson,
                canonical_grid=can_grid,
                return_grids=True,
            )
            extracted_channels = {
                str(k): float(v) for k, v in (ext_ev or {}).items() if _finite_float_or_none(v) is not None
            }

        comm_dt = _norm_utc_iso(committed_event.get("committed_at"), field_name="committed_at")
        obs_valid_dt = _norm_utc_iso(
            committed_event.get("observation_or_valid_time") or committed_event.get("effective_at"),
            field_name="observation_or_valid_time",
        )
        default_as_of = max(comm_dt, obs_valid_dt, datetime.now(timezone.utc)).isoformat()
        eff_as_of = as_of_time or default_as_of

        reconcile_out = self.reconcile_plot_prospective_scores(
            plot_id=p_id,
            tenant_id=t_id,
            farm_id=f_id,
            geometry_hash=g_hash,
            polygon_geojson=polygon_geojson,
            namespace=namespace,
            scene_store=eff_scene_store,
            as_of_time=eff_as_of,
            prediction_source=prediction_source,
            issue_next_forecasts=issue_next_forecasts,
            reconstructor=reconstructor,
            daily_weather=daily_weather,
            crop_context=crop_context,
            soil_context=soil_context,
            management_events=management_events,
            crop_fusion=crop_fusion,
            domain_chronology=domain_chronology,
            forecast_horizons_days=forecast_horizons_days,
        )

        qualification = self.evaluate_continuous_qualification(
            plot_id=p_id,
            tenant_id=t_id,
            farm_id=f_id,
            geometry_hash=g_hash,
            crop_identity_verified=crop_identity_verified,
            as_of_time=eff_as_of,
        )

        return {
            "observation_event_id": str(committed_event.get("event_id") or ""),
            "observation_committed_at": str(committed_event.get("committed_at") or ""),
            "observation_already_committed": already_committed,
            "source_content_hash": content_hash_out,
            "extracted_channels": extracted_channels,
            "scored_now_count": int(reconcile_out["scored_now_count"]),
            "already_scored_skipped": int(reconcile_out["already_scored_skipped"]),
            "scored_receipts": reconcile_out["scored_receipts"],
            "window_dispositions": reconcile_out["window_dispositions"],
            "next_cycle_issuances": reconcile_out.get("next_cycle_issuances", []),
            "reconciliation": reconcile_out,
            "qualification": qualification,
        }

    def reconcile_plot_prospective_scores(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        farm_id: str,
        geometry_hash: str,
        polygon_geojson: Optional[Dict[str, Any]] = None,
        namespace: str = "default",
        scene_store: Any = None,
        as_of_time: Optional[str] = None,
        prediction_source: str = "calibrated",
        issue_next_forecasts: bool = False,
        reconstructor: Optional[HistoricalStateReconstructor] = None,
        daily_weather: Optional[Dict[str, Dict[str, Any]]] = None,
        crop_context: Optional[Dict[str, Any]] = None,
        soil_context: Optional[Dict[str, Any]] = None,
        management_events: Optional[List[Any]] = None,
        crop_fusion: Optional[Dict[str, Any]] = None,
        domain_chronology: Optional[Any] = None,
        forecast_horizons_days: Sequence[int] = (7, 14, 30),
    ) -> Dict[str, Any]:
        """Idempotently match & score pending forecasts in the 4-part scope, optionally issuing the next cycle."""
        p_id = str(plot_id or "").strip()
        t_id = str(tenant_id or "").strip()
        f_id = str(farm_id or "").strip()
        g_hash = str(geometry_hash or "").strip()
        if not p_id or not t_id or not f_id or not g_hash:
            raise ProspectiveLedgerError(
                f"complete_4part_scope_required:tenant_id={t_id},farm_id={f_id},plot_id={p_id},geometry_hash={g_hash}"
            )

        eff_scene_store = scene_store if scene_store is not None else self.scene_store
        if eff_scene_store is None and (reconstructor or self.reconstructor) is not None:
            eff_scene_store = (reconstructor or self.reconstructor).scene_store

        rec = self.ledger.reconcile_with_worldline(
            plot_id=p_id,
            tenant_id=t_id,
            farm_id=f_id,
            geometry_hash=g_hash,
            worldline=self.worldline,
            namespace=namespace,
            scene_store=eff_scene_store,
            polygon_geojson=polygon_geojson,
            as_of_time=as_of_time,
            prediction_source=prediction_source,
        )

        next_cycle_ids: List[str] = []
        if issue_next_forecasts:
            eff_recon = reconstructor or self.reconstructor
            if eff_recon is None:
                raise ProspectiveLedgerError("reconstructor_required_when_issue_next_forecasts_is_true")
            issue_dt = _norm_utc_iso(as_of_time, field_name="as_of_time") if as_of_time else datetime.now(timezone.utc)
            issue_iso = issue_dt.isoformat()
            eff_recon.reconstruct(
                plot_id=p_id,
                geometry_hash=g_hash,
                tenant_id=t_id,
                namespace=namespace,
                valid_time_T=issue_iso,
                knowledge_cutoff_K=issue_iso,
                daily_weather=daily_weather,
                crop_context=crop_context,
                soil_context=soil_context,
                management_events=management_events,
                polygon_geojson=polygon_geojson,
                emit_worldline_posterior=False,
                crop_fusion=crop_fusion,
                domain_chronology=domain_chronology,
            )
            q_out = eff_recon.query_as_of(
                plot_id=p_id,
                geometry_hash=g_hash,
                valid_time_T=issue_iso,
                knowledge_cutoff_K=issue_iso,
                tenant_id=t_id,
                namespace=namespace,
                daily_weather=daily_weather,
                crop_context=crop_context,
                soil_context=soil_context,
                management_events=management_events,
                polygon_geojson=polygon_geojson,
                forecast_horizons_days=forecast_horizons_days,
                crop_fusion=crop_fusion,
                domain_chronology=domain_chronology,
            )
            cycle_id = f"{p_id}_{issue_dt.strftime('%Y%m%dT%H%M%SZ')}"
            for fc_entry in q_out.get("causal_forecasts") or []:
                h_days = int(fc_entry.get("horizon_days") or 0)
                target_iso = str(fc_entry.get("target_valid_time") or "")
                if h_days < 1 or not target_iso:
                    continue
                fid = f"prosp_{p_id}_{issue_dt.strftime('%Y%m%dT%H%M%SZ')}_h{h_days}"
                try:
                    self.ledger.record_forecast_issuance(
                        forecast_id=fid,
                        plot_id=p_id,
                        tenant_id=t_id,
                        farm_id=f_id,
                        geometry_hash=g_hash,
                        issued_at=issue_iso,
                        knowledge_cutoff_time=str(q_out.get("knowledge_cutoff_K") or issue_iso),
                        target_valid_time=target_iso,
                        target_window_start=fc_entry.get("target_window_start"),
                        target_window_end=fc_entry.get("target_window_end"),
                        issuance_cycle_id=cycle_id,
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

        return {
            **rec,
            "next_cycle_issuances": next_cycle_ids,
        }

    def evaluate_continuous_qualification(
        self,
        *,
        plot_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        plot_scopes: Optional[Sequence[Mapping[str, Any]]] = None,
        crop_identity_verified: Optional[bool] = None,
        as_of_time: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Evaluate scientific world-model qualification strictly over verified frozen-baseline prospective scores."""
        scopes_list: List[Dict[str, Any]] = []
        if plot_scopes is not None:
            for sc in plot_scopes:
                if sc.get("plot_id") and sc.get("tenant_id"):
                    scopes_list.append(dict(sc))
        elif plot_id and tenant_id:
            scopes_list.append({
                "plot_id": plot_id,
                "tenant_id": tenant_id,
                "farm_id": farm_id,
                "geometry_hash": geometry_hash,
            })
        else:
            raise ProspectiveLedgerError("Either (plot_id, tenant_id) or plot_scopes must be provided")

        qualifying_receipts: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = []
        legacy_preserved_readonly_count = 0
        all_chains_valid = True

        for sc in scopes_list:
            pid = str(sc["plot_id"])
            tid = str(sc["tenant_id"])
            fid = str(sc["farm_id"]) if sc.get("farm_id") else None
            gh = str(sc["geometry_hash"]) if sc.get("geometry_hash") else None

            resolved = self.ledger._resolve_scope(
                plot_id=pid,
                tenant_id=tid,
                farm_id=fid,
                geometry_hash=gh,
                allow_legacy_readonly=True,
            )
            if resolved.is_legacy or not resolved.scope_dir.exists():
                chain_info = self.ledger._verify_chain_unlocked(resolved)
            else:
                with _LedgerProcessLock(self.ledger._lock_path(resolved)):
                    chain_info = self.ledger._verify_chain_unlocked(resolved)

            all_chains_valid = all_chains_valid and bool(chain_info.get("chain_valid"))
            issuances = chain_info.get("issuances") or []
            scores = chain_info.get("scores") or []

            if resolved.is_legacy:
                legacy_preserved_readonly_count += len(issuances)
                continue

            for iss_r in issuances:
                if str(iss_r.get("ledger_schema_version") or "") == "asmae_prospective_issuance_v1":
                    legacy_preserved_readonly_count += 1

            iss_by_id = {str(r.get("forecast_id")): r for r in issuances}
            scope_prefix = f"{tid}:{fid or ''}:{pid}:{gh or ''}"
            for s in scores:
                if not bool(s.get("worldline_verified")):
                    continue
                frozen_flag = s.get("baseline_frozen_at_issuance")
                has_frozen_pers = (
                    bool(frozen_flag) if frozen_flag is not None else (s.get("y_pers") is not None)
                )
                if not has_frozen_pers or s.get("persistence_squared_error") is None:
                    continue
                iss_match = iss_by_id.get(str(s.get("forecast_id") or "")) or {}
                qualifying_receipts.append((scope_prefix, s, iss_match))

        verified_score_count = len(qualifying_receipts)
        cycle_keys: Set[str] = set()
        horizons_with_verified_scores: Dict[str, int] = {}
        sq_errors: List[float] = []
        pers_sq_errors: List[float] = []
        clim_pairs: List[Tuple[float, float]] = []
        cov1_hits = 0
        cov2_hits = 0
        spatial_rmses: List[float] = []
        inferred_crop_verified_flags: List[bool] = []

        for scope_prefix, s, iss_match in qualifying_receipts:
            cyc = str(
                s.get("issuance_cycle_id")
                or iss_match.get("issuance_cycle_id")
                or f"{s.get('plot_id')}_{str(iss_match.get('issued_at') or s.get('observed_at') or '')[:10]}"
            )
            cycle_keys.add(f"{scope_prefix}:{cyc}")

            h = int(iss_match.get("horizon_days") or 0)
            bucket = (
                "short_1_7d" if h <= 7
                else "medium_8_16d" if h <= 16
                else "extended_17_35d" if h <= 35
                else "exploratory_gt35d"
            )
            horizons_with_verified_scores[bucket] = horizons_with_verified_scores.get(bucket, 0) + 1

            sq_e = float(s["squared_error"])
            sq_errors.append(sq_e)
            pers_sq_errors.append(float(s["persistence_squared_error"]))
            if s.get("clim_squared_error") is not None:
                clim_pairs.append((sq_e, float(s["clim_squared_error"])))
            if bool(s.get("within_1sigma")):
                cov1_hits += 1
            if bool(s.get("within_2sigma")):
                cov2_hits += 1

            sp_ver = s.get("spatial_verification")
            if isinstance(sp_ver, Mapping) and bool(sp_ver.get("evaluated")) and sp_ver.get("spatial_rmse") is not None:
                rm_v = _finite_float_or_none(sp_ver.get("spatial_rmse"))
                if rm_v is not None:
                    spatial_rmses.append(rm_v)

            crop_post = iss_match.get("crop_posterior") or {}
            inferred_crop_verified_flags.append(bool(crop_post.get("crop_identity_verified")))

        eff_cycle_count = len(cycle_keys)
        mse_skill_pers: Optional[float] = None
        if sq_errors and pers_sq_errors:
            mse_skill_pers = round(1.0 - (sum(sq_errors) / max(1e-12, sum(pers_sq_errors))), 6)

        mse_skill_clim: Optional[float] = None
        if clim_pairs:
            mse_skill_clim = round(
                1.0 - (sum(p[0] for p in clim_pairs) / max(1e-12, sum(p[1] for p in clim_pairs))),
                6,
            )

        coverage_1sigma = round(cov1_hits / verified_score_count, 4) if verified_score_count > 0 else None
        coverage_2sigma = round(cov2_hits / verified_score_count, 4) if verified_score_count > 0 else None
        spatial_verified_score_count = len(spatial_rmses)
        mean_spatial_rmse = round(sum(spatial_rmses) / len(spatial_rmses), 6) if spatial_rmses else None

        if crop_identity_verified is not None:
            crop_verified_bool = bool(crop_identity_verified)
        else:
            crop_verified_bool = bool(inferred_crop_verified_flags) and all(inferred_crop_verified_flags)

        deep_horizon_buckets = [b for b, cnt in horizons_with_verified_scores.items() if cnt >= 5]
        block_reasons: List[str] = []

        if not all_chains_valid:
            block_reasons.append("ledger_chain_integrity_invalid")
        if verified_score_count == 0:
            block_reasons.append("no_worldline_verified_prospective_scores")
        if eff_cycle_count < 12:
            block_reasons.append(f"insufficient_independent_cycles:{eff_cycle_count}<12")
        if len(deep_horizon_buckets) < 2:
            block_reasons.append(
                f"insufficient_multi_horizon_depth:{len(deep_horizon_buckets)}<2_buckets_with_5_scores"
            )
        if mse_skill_pers is None or mse_skill_pers <= 0.0:
            block_reasons.append(f"mse_skill_vs_frozen_persistence_not_positive:{mse_skill_pers}")
        if coverage_1sigma is None or not (0.50 <= coverage_1sigma <= 0.90):
            block_reasons.append(f"coverage_1sigma_outside_0.50_0.90:{coverage_1sigma}")
        if coverage_2sigma is None or coverage_2sigma < 0.80:
            block_reasons.append(f"coverage_2sigma_below_0.80:{coverage_2sigma}")
        if not crop_verified_bool:
            block_reasons.append("unverified_crop_identity")

        qualification_passed = len(block_reasons) == 0
        if qualification_passed:
            qualification_status = "QUALIFIED_PROSPECTIVE_WORLD_MODEL"
        elif not all_chains_valid:
            qualification_status = "HOLD_LEDGER_INTEGRITY_ERROR"
        elif verified_score_count == 0:
            qualification_status = "HOLD_AWAITING_PROSPECTIVE_OBSERVATIONS"
        elif eff_cycle_count < 12 or len(deep_horizon_buckets) < 2:
            qualification_status = "HOLD_INSUFFICIENT_INDEPENDENT_CYCLES"
        elif mse_skill_pers is None or mse_skill_pers <= 0.0:
            qualification_status = "HOLD_SKILL_BELOW_FROZEN_PERSISTENCE"
        elif (
            coverage_1sigma is None
            or not (0.50 <= coverage_1sigma <= 0.90)
            or coverage_2sigma is None
            or coverage_2sigma < 0.80
        ):
            qualification_status = "HOLD_MISCALIBRATED_UNCERTAINTY"
        elif not crop_verified_bool:
            qualification_status = "HOLD_UNVERIFIED_CROP_IDENTITY"
        else:
            qualification_status = "HOLD_QUALIFICATION_GATES_UNMET"

        return {
            "qualification_passed": qualification_passed,
            "qualification_status": qualification_status,
            "block_reasons": block_reasons,
            "verified_score_count": verified_score_count,
            "effective_independent_cycle_count": eff_cycle_count,
            "horizons_with_verified_scores": dict(sorted(horizons_with_verified_scores.items())),
            "mse_skill_vs_frozen_persistence": mse_skill_pers,
            "mse_skill_vs_frozen_climatology": mse_skill_clim,
            "coverage_1sigma": coverage_1sigma,
            "coverage_2sigma": coverage_2sigma,
            "crop_identity_verified": crop_verified_bool,
            "spatial_verified_score_count": spatial_verified_score_count,
            "mean_spatial_rmse": mean_spatial_rmse,
            "legacy_preserved_readonly_count": legacy_preserved_readonly_count,
        }


__all__ = [
    "ProspectiveObservationScoringPipeline",
]

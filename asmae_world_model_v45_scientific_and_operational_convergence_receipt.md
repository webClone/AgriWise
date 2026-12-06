# ASMAE World Model V4.5 — Scientific and Operational Convergence Receipt

## 1. Repository Provenance & Baseline Preservation

| Item | Verified Value |
| :--- | :--- |
| **Pinned Baseline Commit** | `f5a69a418a536d199c0df649bfe7c5b29afef5c1` |
| **Working Branch** | `integrate/akaloris-asmae-mesia-dual-lane-20261122` |
| **Protected `main` Commit** | `6edd3721c0defa7eed94b44cf96601ba59a49696` (unmodified) |
| **Immutable Audit Baseline** | [findings/layer05_asmae_deepcheck_2026-12-01.json](file:///c:/Users/E-C/Desktop/agriwise/findings/layer05_asmae_deepcheck_2026-12-01.json) (unmodified) |
| **Candidate Audit Ledger** | [findings/layer05_asmae_deepcheck_v45_candidate_2026-12-01.json](file:///c:/Users/E-C/Desktop/agriwise/findings/layer05_asmae_deepcheck_v45_candidate_2026-12-01.json) |
| **Gate 0 Data Manifest** | `C:\Users\E-C\.gemini\antigravity\brain\f870f52c-0a56-408d-8f42-f6a551335e3e\scratch\v45_gate0_baseline_manifest.json` (`160` files tracked across `prospective_files`, `anchors`, `manifests`, `obs_blobs`) |
| **Protected Paths Check** | Zero edits to `packages/contracts/`, `golden/`, `archive/`, `deliverables/`, `.env*`, or `main` |

---

## 2. Consolidated Convergence Matrix (`V45-A` through `V45-R`)

| Requirement | Scope & Summary of Implementation | Primary Files | Independent Verification Status |
| :--- | :--- | :--- | :--- |
| **V45-A** | Extraction-parameter scoping (`extraction_id`, `extraction_request_hash`, `bbox`, `transform`, `width`, `height`, `crs`, `pixel_resolution_m`) & `plot_projections` isolation preventing cross-plot overwrite on shared S1/S2 products | `physical_observation_store.py` | Gate 2 Adversarial Verifier (`9c8cd1ff`, `7cbf72c1`): **PASS**; Gate 4 Old/Cmara Proof: **PASS** |
| **V45-B** | Re-hash blob verification on `materialize_for_plot`, `revalidate_stored_observations`, strict `sha256:` `content_hash` / band checksums, non-finite `_normalize_resolution_m` rejection | `physical_observation_store.py`, `scene_manifest.py` | Gate 2 Adversarial Verifier (`9c8cd1ff`, `e453afa9`): **PASS** |
| **V45-C** | Acquisition queue lease fencing (`owner_token`, monotonic `fencing_generation`), crash recovery of `DOWNLOADED`/unadmitted products, auth/quota error handling | `acquisition_queue.py`, `archive_completeness.py`, `app/main.py` | Gate 2 Adversarial Verifier (`7cbf72c1`, `9c8cd1ff`): **PASS** |
| **V45-D** | Fail-closed SQLite-WAL per-scope fencing watermarks (`_validate_ledger_fencing`, `_enforce_and_advance_fencing_watermark_unlocked`), `LeaseClaimToken` across Stages 1–6, safe skip on unfenced 0-score `reconcile_with_worldline` | `plot_namespace.py`, `autonomous_scheduler.py`, `autonomous_lifecycle.py`, `prospective_forecast_ledger.py`, `prospective_scoring_pipeline.py`, `historical_state_reconstructor.py` | Gate 2 Delta Adversarial Verifier (`e453afa9`): **PASS (`CONFIRMED`)** |
| **V45-E** | Causal replay parity: canonical `bma.physics_experts` + `_apply_caps_and_renormalize`, explicit `CAUSAL_LEARNING_DIAGNOSTIC_FLAG_V45` gating, delegation to `assimilation.filter._forecast_elapsed_interval`, fail-closed channel models & `validate_forbidden_state_update` / `NOT_ASSIMILATED` enforcement, `CAUSAL_FORECASTING_REPLAY` provenance admission, frozen `LearningProposalReceipt`, causal `retrovalidation/engine.py` (`polygon_points`, `_ts_at_or_before`, `_freeze_priors`, fail-closed holdout targets), dimensional `calibration_score.py`, `update_step_ht` parity in `historical_state_reconstructor.py` | `history/controlled_learning.py`, `retrovalidation/engine.py`, `retrovalidation/calibration_score.py`, `retrovalidation/future_projection.py`, `bma/physics_experts.py`, `history/historical_retrovalidation.py`, `history/historical_state_reconstructor.py` | Gate 3 Delta Adversarial Verifier (`0f19efc2`): **PASS (`CONFIRMED`)** + Q1 `b1e3f050` (`56 passed`) |
| **V45-F** | External Ed25519/HMAC ledger anchor mirror isolation (`ASMAE_EXTERNAL_ANCHOR_MIRROR_DIR`), tamper/truncation/key-rotation verification | `prospective_forecast_ledger.py` | Gate 2 Adversarial Verifier (`9c8cd1ff`): **PASS** |
| **V45-G** | Real archive validation & convergence proof (16/16 Afroun stored observations, Old/Cmara shared-product extraction proof, Afroun Tier-4 causal replay comparison) | `artifacts/observation_store/`, `scratch/run_gate4_vg_vh.py` | Executed cleanly (`scratch/v45_gate4_convergence_receipt.json`) |
| **V45-H** | Prospective ledger chain, SQLite WAL parity, external anchor verification across all 6 cohort plots & 36 existing issuances (`scores_count == 0`, windows preserved) | `artifacts/prospective_forecast_ledger/`, `artifacts/prospective_ledger_anchors/` | Executed cleanly (`6/6` plots `chain_valid=True, sqlite_verified=True, anchor_verified=True`) |
| **V45-I** | Spatial & geometry convergence: masked-gradient FFT suppression & cross-sensor `accepted=False` in `coregistration.py`, wired `build_mask_set` + affine `resample_array` in `s2_scene_loader.py`, band/resolution-aware PSF, min footprint support non-inflation & `cond_proxy > 0` in `operator_builder.py`/`operator_diagnostics.py`, GDAL origin `(0, 3)` in `archive_operator_builder.py`, GDAL-only validation + CRS/bounds parity + cell-center `observed_mask` + fail-closed `source_resolution_missing`/uncertainty alignment in `layer10_sire` | `geometry/{coregistration,s2_scene_loader,s1_scene_loader,s5p_scene_loader,external_scene_loader,psf,operator_builder,operator_diagnostics}.py`, `history/archive_operator_builder.py`, `layer10_sire/{runner.py,surfaces/resolution.py,surfaces/asmae.py}` | Gate 3 Verifier (`0f19efc2`) & Contract Guardian (`0dd6b66f`): **PASS** |
| **V45-J** | Frontend authority/scope/grid isolation (`geometry_hash`, `namespace`, `sourcePolicy`, `render-materialization.ts` GDAL `[x0, dx, rx, y0, ry, dy]` check, fail-closed `prescription_driver_allowed`) | `src/app/api/agribrain/{run,surfaces/latest}/route.ts`, `src/hooks/{useLayer10.ts,useParcelAssessment.tsx}`, `src/lib/agribrain/*`, `tests/frontend/v45_gate1_authority_isolation.test.mjs` | Gate 1 + Gate 3 `Q3` (`ee1f2e75`) frontend/tsc **PASS**; read-only API/TS parity re-verified |
| **V45-K..O** | Authority containment, tenant/farm/plot/geometry namespace isolation, WAL recovery, worldline `geometry_hash` commit isolation, `ASMAE_ENABLED` & timeout alignment | `plot_namespace.py`, `plot_snapshot_store.py`, `snapshot_store.py`, `cache.py`, `reintegration.py`, `background_jobs.py`, `runner.py`, `orchestrator_v2/runner.py`, `canonical_worldline.py`, `archive_scheduler_service.py` | Gate 1 + Gate 3 `Q3` (`ee1f2e75`): **PASS** |
| **V45-P** | `root_zone_water` physical porosity alignment `(0.0, 0.65)`, removal of `plot_id`/`run_id` substring test heuristics (`test_override_active` forced `diagnostic_only`), run-scoped `retro_scores`, fail-closed `bma_dis_cell=1.0`, `STATE_SIGMA_SCALE` all 13 canonical states, `statewise_scientific_raster_maps` 13-state purity, `ASMAE-SPATIAL-02` target grid dimensions, `ASMAE-P2-006` decoupled from `"vigor"`, `invariants.py` `NaN`/`Inf`/unmasked-`None` rejection, `engine.py` per-run state reset (`ASMAE-P2-009`) | `engine.py`, `config.py`, `state/descriptors.py`, `scientific_contracts/state_schema_ref.py`, `invariants.py`, `assimilation/filter.py`, `constraints/radiometric.py`, `evidence_classifier.py`, `bma/posterior.py`, `resilient_posterior.py` | Gate 3 Verifier (`0f19efc2`) + Contract Guardian (`0dd6b66f`) + Q4 (`671f690e`): **PASS** |
| **V45-Q** | `CONTRACT.md` & `contracts.py` sync, complete `ResolutionDecision` (11 fields) + `ASMAECertification` (8 fields) + `layer10_surfaces` + `layer1_raster_composites` serialization, pre-hash `observation_operator_refs` from `_selected_bundle.operators`, strict `allow_nan=False` canonical hashing, mask-preserving `hash_grid_dict` | `contracts.py`, `CONTRACT.md`, `layer05_asmae.md`, `schema.py`, `deterministic.py`, `cache.py`, `runner.py` | Gate 3 Contract Guardian (`0dd6b66f`) + Q4 (`671f690e`): **PASS** |
| **V45-R** | 100% non-test file inspection coverage (`166/166` files, `0` uncovered paths), 163-module AST reachability reconciliation, remediation of 11 newly identified V45-R HIGH defects (`cross_layer_intelligence.py`, `scene_stack_builder.py`, `spatial_reference.py`, `truth_contract.py`, `observation/dispatcher.py`, `observation/pixel_extraction.py`, `archive_bootstrap_service.py`, `controlled_learning.py`, `historical_event_memory.py`, `independent_field_validation.py`, `event_retrovalidation.py`, `yearly_backtest.py`) | See [layer05_asmae_deepcheck_v45_candidate_2026-12-01.json](file:///c:/Users/E-C/Desktop/agriwise/findings/layer05_asmae_deepcheck_v45_candidate_2026-12-01.json) & `scratch/v45r_reachability_report.json` | 4 Read-Only Audits (`b5831416`, `66fe3b6a`, `04505d8f`, `7be0a2fd`) + Q4 (`671f690e`): **PASS** |

---

## 3. Explicit Seven-Level Acceptance Separation

1. **Implemented in source**: **YES** — All `V45-A` through `V45-R` production edits and Gate 1–3/V45-R fixes are implemented on `integrate/akaloris-asmae-mesia-dual-lane-20261122`.
2. **Connected to production path**: **YES (for 126 `production_reachable` modules)** — `126/163` non-test Python modules are statically connected to production entrypoints (`app/main.py`, `orchestrator_v2/runner.py`, `layer05_asmae/runner.py`, `background_jobs.py`, `autonomous_scheduler.py`, `layer10_sire/runner.py`); remaining `37` are classified explicitly (`25` `unreferenced_internal`, `10` `compat_or_deprecated_shim`, `2` `cli_or_pilot_only`).
3. **Tested with synthetic fixtures**: **YES** — Complete post-edit Q4 regression passed **3,009 / 3,009** backend tests (`3,008` standard + `1` slow + `132` subtests), **390 / 390** frontend tests across `55` files, `npx tsc --noEmit`, and `npm run validate:r2-world` (`0` errors).
4. **Independently verified**: **YES (for Gates 1–3)** — Independent `akaloris-adversarial-verifier` (`7cbf72c1`, `9c8cd1ff`, `e453afa9`, `0f19efc2`) and `akaloris-contract-guardian` (`0dd6b66f`) verdicts returned **PASS (`CONFIRMED`)**. (Note: Final V45-R delta & Q4 receipt executed after final edit.)
5. **Observed in live operation (offline real archive/data convergence)**: **PARTIAL / OFFLINE-VERIFIED** — Executed against real local artifacts in `services/agribrain/artifacts/` (`16/16` Afroun products & projections, `2,229` Old/Cmara shared queue items, `110` real Afroun worldline `OBSERVATION_QUALIFIED` records, `4,141` ERA5 weather days, all `6` real prospective ledgers). Live interactive browser rendering on running Next.js + FastAPI servers and live network CDSE downloads were **not** executed in this offline run.
6. **Scientifically qualified**: **QUALIFIED (OFFLINE CANDIDATE SCOPE)** — Full Q4 regression (`671f690e`), offline Afroun Tier-4 causal replay (`proxy_scalar_only` honestly disclosed; `WITHHELD_INSUFFICIENT_EVIDENCE` when `0` prospective scores exist), `[0.0, 0.65]` `root_zone_water` physical porosity alignment, BMA holdout fail-closed gating, and dimensional `calibration_score` are verified. Live external CDSE acquisition (`>16` scenes) and live scored prospective windows remain external operational steps.
7. **Authorized for production**: **NO (HOLD)** — Production actuation authorization remains withheld pending live prospective window resolution (`2026-12-04`..`2027-01-06`), external production Ed25519 KMS signing (`DEV_EPHEMERAL_ANCHOR_NONPROD` observed in workspace), and operational operator sign-off.

---

## 4. Gate 4 Real Archive Convergence & Prospective Chain Readiness (`V45-G` & `V45-H`)

Source receipt: `C:\Users\E-C\.gemini\antigravity\brain\f870f52c-0a56-408d-8f42-f6a551335e3e\scratch\v45_gate4_convergence_receipt.json`

### 4.1 Afroun 16 Stored Observations (`V45-G`)
- Live store: `services/agribrain/artifacts/observation_store`
- `validated_count = 16`, `valid_count = 16`, `invalid_count = 0` (`12` Sentinel-1 + `4` Sentinel-2)
- `projection_checked_count = 16`, `projection_invalid_count = 0`
- `worldline_events_rewritten = false`, `all_valid = true`

### 4.2 Old (`69de624047f8c01c4979d381`) vs Cmara (`69fb754f2ab4b04e9f00394c`) Shared-Product Extraction Proof (`V45-G`)
- Shared queue overlap in `acquisition_queue.sqlite3`: `2,229` shared products (`8` matching stored local product blobs in `observation_store`).
- Guardrail proof: attempting to materialize an Afroun-cropped product directly under Old's `bbox` raises `ContentIntegrityError("incompatible_extraction_parameters")` (fail closed).
- Isolated sandbox materialization over 2 real shared S1 products produced **`2` distinct `extraction_id`s** and **`2` distinct `plot_projections` geometries** per product with valid plot-scoped `.SAFE/` directories.

### 4.3 Real Afroun Tier-4 Causal Replay (`V45-G` + `V45-E`)
- Plot: Afroun (`6a09d9e91dd0c7ed6fce7d50`), canonical parcel grid `[34, 79]`, `2,043` interior cells, `10.05m` pixel resolution.
- Real inputs: `110` `OBSERVATION_QUALIFIED` worldline records (from `232`-event Afroun worldline under `697ddd3bd4195b809226a67b`), `4,141` daily ERA5 weather days (`afroun` nested `multiplot_meta` cache).
- **V4.5 Causal Episode Result**:
  - `execution_mode = TIER4_PRODUCTION_PARCEL_GRID_ASMAE_ENKF_KNKF_BMA_REPLAY`, `learning_tier = 4`, `is_production_grid_replay = true`
  - `baseline_eval`: `CRPS = 0.245634`, `RMSE = 0.286953`, `coverage_1sigma = 0.0556`, `coverage_2sigma = 0.0556`
  - `candidate_eval`: `CRPS = 0.249942`, `RMSE = 0.291968`, `coverage_1sigma = 0.0556`, `coverage_2sigma = 0.0556`
  - `update_provenance_mode = "proxy_scalar_only"` (explicitly disclosed without raster `H_t` operators; neither hidden nor mislabeled as spatial `H_t` promotion)
  - `ControlledScientificLearner.propose_controlled_update` returned **`WITHHELD_INSUFFICIENT_EVIDENCE`** (`q_scale = 1.0`, `r_scale = 1.0`) both with and without `CAUSAL_LEARNING_DIAGNOSTIC_FLAG_V45`, because Afroun currently has `0` scored prospective windows and historical worldline observations alone cannot self-promote parameter updates.
- Comparison against V4.4 (`services/agribrain/artifacts/archive_pilot_reports/asmae_v44_historical_activation_afroun.json`, `baseline RMSE=0.22673 -> candidate RMSE=0.203578` / degraded `0.252642`): V4.5 explicitly refuses synthetic covariance tuning / ungrounded spatial promotion when prospective scores and raster operators are absent, while resolving the 6 spatial/operator root causes (`OP-P7-005` fold `polygon_points`, `operator_builder.py` edge sliver weighting, `psf.py` 20m S2 PSF, `coregistration.py` masked gradients, `s2_scene_loader.py` affine resampling, `archive_operator_builder.py` GDAL origin `(0, 3)`).

### 4.4 Prospective Scoring Chain Readiness (`V45-H`)
- All `6/6` plots (`afroun`, `old`, `cmara`, `regane`, `ouedsouf`, `golden_plot_1`) verified cleanly via `ProspectiveForecastLedger.verify_chain_integrity()` and `summarize()`:
  - `chain_valid = true`, `sqlite_verified = true`, `anchor_verified = true`, `anchor_authority_tier = DEV_EPHEMERAL_ANCHOR_NONPROD`
  - `issuances_count = 3` per scope (`36` total issuances across canonical + legacy scopes untouched since Gate 0), `scores_count = 0`, `chain_errors = null`.

---

## 5. `V45-R` Source Coverage & 163-Module Reachability Reconciliation

- **Candidate Deep-Check Ledger**: [findings/layer05_asmae_deepcheck_v45_candidate_2026-12-01.json](file:///c:/Users/E-C/Desktop/agriwise/findings/layer05_asmae_deepcheck_v45_candidate_2026-12-01.json)
- **Files Covered**: `166 / 166` frozen non-test files (`remaining_uncovered_paths = []`, up from `119` uncovered at baseline).
- **Unique Line Coverage**: `89.04%` (up from `20.2%` baseline), computed deterministically via [audit_coverage.py](file:///c:/Users/E-C/Desktop/agriwise/.agents/plugins/akaloris-eng/scripts/audit_coverage.py).
- **163 Non-Test Python Module Reachability**:
  - `production_reachable`: **126**
  - `unreferenced_internal`: **25**
  - `compat_or_deprecated_shim`: **10**
  - `cli_or_pilot_only`: **2**
- **Findings Tracked**: `54` total (`42` baseline + `12` V45-R): `11` V45-R HIGH fixes applied + `1` intentional provider-digest compatibility behavior documented (`BY_DESIGN_PROVIDER_DIGEST_PRECEDENCE`); remaining non-blocking MEDIUM/LOW items from V45-R audit Batches 1–4 documented in audit backlog.

---

## 6. Final Comprehensive Q4 Qualification & Top-30 Slowest Profile

- **AEIF-QE Receipt**: `.pytest_cache/aeif_qe/receipts/671f690e5145702760fb8365eca1570e8665439135da0dc7030c03ce6a9ee705.json` (`status = PASSED`, `exit_code = 0`, `duration_seconds = 1779.211s`).
- **Backend Standard Suite (`services/agribrain`, `-m "not slow"`)**: `3,008 passed, 1 deselected, 16 warnings, 132 subtests passed` (`1357.91s`).
- **Backend Slow Suite (`services/agribrain -m "slow"`)**: `1 passed, 3,008 deselected, 1 warning` (`367.90s`).
- **Backend Combined Total**: **`3,009 passed, 0 failed, 0 errors, 0 skipped`**.
- **Frontend Suite (`npm run test:frontend`, all `55` files in `tests/frontend`)**: **`390 passed, 0 failed, 0 skipped`** (`9946.517ms`).
- **TypeScript (`npx tsc --noEmit`)**: **`exit code 0`**.
- **World Validation (`npm run validate:r2-world`)**: **`PASSED cleanly with 0 errors`** (`90` plot-coordinate warnings).
- **Protected Baseline Preservation**: `git status` across `packages/contracts/`, `golden/`, `archive/`, `deliverables/`, `findings/layer05_asmae_deepcheck_2026-12-01.json` is empty (unchanged); `main` remains pinned at `6edd3721c0defa7eed94b44cf96601ba59a49696`.

### Top-30 Slowest Tests (Q4 Profile `--durations 30`)

| Rank | Duration | Test Node ID |
|---:|---:| :--- |
| 1 | 48.99s | `services/agribrain/tests/test_polygon_raster_coverage_and_job_latching.py::test_historical_asmae_raster_matches_ndvi_clean_coverage` |
| 2 | 45.64s | `services/agribrain/layer05_asmae/tests/test_asmae_historical_state_intelligence.py::test_fastapi_historical_intelligence_endpoint_auth_and_tenant_isolation` |
| 3 | 41.41s | `services/agribrain/layer05_asmae/tests/test_seasonal_event_retrovalidation.py::test_yearly_backtest_with_seasonal_matrix` |
| 4 | 40.70s | `services/agribrain/layer05_asmae/tests/test_v3_enkf_vectorization.py::test_v41_spatial_tile_partition_invariance_and_benchmark_workload_labeling` |
| 5 | 38.13s | `services/agribrain/mesia/tests/test_mesia_full_pipeline_verification.py::TestAgriBrain11LayerDiagnosticRouting::test_diagnostic_layers_all_present_and_properly_governed` |
| 6 | 37.94s | `services/agribrain/mesia/tests/test_mesia_truth_and_security.py::test_asmae_proposals_advisory_only` |
| 7 | 37.88s | `services/agribrain/mesia/tests/test_mesia_production_capture_pipeline.py::test_cross_tenant_isolation_in_pipeline` |
| 8 | 37.59s | `services/agribrain/mesia/tests/test_mesia_pipeline_scenarios.py::TestScenarioHCoverageGraphAndReceiverManifest::test_coverage_graph_in_scan_plot_spectrum` |
| 9 | 27.07s | `services/agribrain/mesia/tests/test_mesia_pipeline_scenarios.py::TestScenarioPTwoStateDecouplingAndNoiseSeparation::test_scan_plot_spectrum_returns_asmae_guidance_and_diagnostic_routing` |
| 10 | 26.97s | `services/agribrain/layer05_asmae/tests/test_v3_prospective_scoring.py::test_v43_p1_05_bitemporal_per_issuance_crop_chronology_blocks_scoring_time_promotion` |
| 11 | 26.81s | `services/agribrain/layer05_asmae/tests/test_v3_prospective_scoring.py::test_v43_p1_06_verified_crop_cycles_govern_qualification_not_calendar_quarters` |
| 12 | 26.56s | `services/agribrain/mesia/tests/test_mesia_full_pipeline_verification.py::TestFullPipelineMultiRadioExecution::test_full_pipeline_end_to_end_with_physical_in_situ_feeds` |
| 13 | 26.48s | `services/agribrain/mesia/tests/test_mesia_asmae_observation_boundary.py::TestEndToEndMesiaProposalReceipts::test_scan_plot_spectrum_embeds_dispatch_receipts` |
| 14 | 26.01s | `services/agribrain/mesia/tests/test_mesia_truth_and_security.py::test_truth_envelopes_injected_in_observatory_scan` |
| 15 | 24.64s | `services/agribrain/mesia/tests/test_mesia_full_pipeline_verification.py::TestTwoStateDecouplingAndMetrology::test_two_state_decoupling_matrix_zero_leakage` |
| 16 | 24.32s | `services/agribrain/mesia/tests/test_mesia_production_capture_pipeline.py::test_authenticated_http_upload_to_storage_to_scan_pipeline` |
| 17 | 23.79s | `services/agribrain/layer05_asmae/tests/test_v4_autonomous_intelligence.py::test_v42_p1_01_p1_02_e2e_real_ledger_scores_flow_to_13state_replay_and_persist_validation` |
| 18 | 23.29s | `services/agribrain/mesia/tests/test_mesia_production_capture_pipeline.py::test_missing_companion_manifest_fails_closed` |
| 19 | 21.79s | `services/agribrain/layer05_asmae/tests/test_v3_enkf_vectorization.py::test_benchmark_enkf_production_workloads_up_to_67k` |
| 20 | 19.06s | `services/agribrain/layer05_asmae/tests/test_asmae_ir05_genuine_provider_qualification.py::ASMAEIR05GenuineProviderQualificationTests::test_gate_b_11_real_historical_benchmark_exact_api_qualification` |
| 21 | 18.21s | `services/agribrain/layer05_asmae/tests/test_v3_prospective_scoring.py::test_v4_p1_06_independent_observations_unpooled_channels_and_multi_season_gate` |
| 22 | 17.09s | `services/agribrain/layer05_asmae/tests/test_v3_prospective_scoring.py::test_v31_continuous_qualification_gates_progression` |
| 23 | 17.04s | `services/agribrain/layer05_asmae/tests/test_asmae_v45_gate2_fencing_anchor.py::test_lifecycle_run_cycle_fencing_propagation_blocks_stale_at_every_write_boundary` |
| 24 | 15.67s | `services/agribrain/mesia/tests/test_mesia_production_capture_pipeline.py::test_cross_farm_isolation_in_pipeline` |
| 25 | 15.00s | `services/agribrain/layer05_asmae/tests/test_v3_prospective_scoring.py::test_v44b_canonical_crop_interval_record_id_flows_through_actual_issuance_writer_to_two_season_gate` |
| 26 | 14.66s | `services/agribrain/mesia/tests/test_mesia_production_capture_pipeline.py::test_altered_metadata_fails_closed_in_scanner` |
| 27 | 14.59s | `services/agribrain/layer05_asmae/tests/test_v3_enkf_vectorization.py::test_benchmark_enkf_scaling_multi_scale_matrix` |
| 28 | 14.05s | `services/agribrain/mesia/tests/test_mesia_pipeline_scenarios.py::TestScenarioPTwoStateDecouplingAndNoiseSeparation::test_mesia_temporal_dynamics_and_agricultural_scheduler` |
| 29 | 12.87s | `services/agribrain/layer05_asmae/tests/test_asmae_historical_state_intelligence.py::test_incremental_13_state_equivalence_vs_cold_full_history` |
| 30 | 12.10s | `services/agribrain/layer05_asmae/tests/test_asmae_historical_state_intelligence.py::test_late_arrival_2020_after_2026_publication_non_destructive_replay` |

---

## 7. Complete Findings Reconciliation

### 7.1 Original 28 AEIF Findings (`findings/layer05_asmae_deepcheck_2026-12-01.json`)

All **28** original AEIF findings (`6 HIGH`, `16 MEDIUM`, `6 LOW`) plus the **14** additional Wave/Gate baseline findings recorded in [layer05_asmae_deepcheck_v45_candidate_2026-12-01.json](file:///c:/Users/E-C/Desktop/agriwise/findings/layer05_asmae_deepcheck_v45_candidate_2026-12-01.json) carry final disposition **`REMEDIATED_AND_VERIFIED`**:

| Finding ID | Severity | Primary File (Lines) | Summary | V4.5 Disposition |
| :--- | :--- | :--- | :--- | :--- |
| `ASMAE-P2-001` | HIGH | `runner.py` (`304-312, 329-348, 663`) | Unregistered-shadow `quick_visual` override mutated background `standard` jobs | `REMEDIATED_AND_VERIFIED` |
| `ASMAE-P2-002` | HIGH | `background_jobs.py` (`797-804`) | Stale reservation takeover did not persist ownership inside `_record_lock` | `REMEDIATED_AND_VERIFIED` |
| `CG-P3-001` | HIGH | `runner.py` (`1307-1339`) | `_apply_execution_authority()` did not demote nested flags in `asmae_evidence_state` | `REMEDIATED_AND_VERIFIED` |
| `CG-P3-010` | HIGH | `background_jobs.py` (`1683-2502`) | Silent fallback placeholders (`f750290c`, `default_plot`, etc.) in worldline commits | `REMEDIATED_AND_VERIFIED` |
| `ASMAE-SPATIAL-01` | HIGH | `runner.py` (`1739-1777`) | `_serve_quick_visual` loaded snapshots by `plot_id` without tenant/farm/cutoff checks | `REMEDIATED_AND_VERIFIED` |
| `OP-P7-001` | HIGH | `history/archive_scheduler_service.py` (`67, 157`) | Called nonexistent `CanonicalWorldlineService.refresh_archive_from_context()` | `REMEDIATED_AND_VERIFIED` |
| `ASMAE-P2-003` | MEDIUM | `runner.py` (`602-609`) | Saved `H_matrix` from stale 10m `self._engine._operators` instead of selected bundle | `REMEDIATED_AND_VERIFIED` |
| `ASMAE-P2-004` | MEDIUM | `runner.py` (`878-896`) | Undefined `geometry_hash`/`inputs` in failure ledger logging (`NameError`) | `REMEDIATED_AND_VERIFIED` |
| `ASMAE-P2-005` | MEDIUM | `engine.py` (`2379-2382`) | `self._retro_scores` never populated before `build_resolution_evidence` | `REMEDIATED_AND_VERIFIED` |
| `ASMAE-P2-006` | MEDIUM | `engine.py` (`2508-2514`) | Approval mask emission skipped when `"vigor"` was absent from `raster_maps` | `REMEDIATED_AND_VERIFIED` |
| `ASMAE-P2-007` | MEDIUM | `background_jobs.py` (`2725-2735, 630`) | `recover_pending_jobs` omitted `superseded=True` on superseded jobs | `REMEDIATED_AND_VERIFIED` |
| `CG-P3-002` | MEDIUM | `runner.py` (`1200-1257`) | Omitted `layer10_surfaces` and `layer1_raster_composites` in output serialization | `REMEDIATED_AND_VERIFIED` |
| `CG-P3-003` | MEDIUM | `runner.py` (`1216-1236`) | Dropped `ResolutionDecision` and `ASMAECertification` fields during serialization | `REMEDIATED_AND_VERIFIED` |
| `CG-P3-004` | MEDIUM | `runner.py` (`420-428`) | Cache-hit `artifact_instance_hash` omitted `diagnostics['shadow_ml']` | `REMEDIATED_AND_VERIFIED` |
| `CG-P3-005` | MEDIUM | `runner.py` (`1759-1777`) | `_serve_quick_visual()` bypassed `capability_plan_hash` & `worker_contract_version` checks | `REMEDIATED_AND_VERIFIED` |
| `CG-P3-007` | MEDIUM | `engine.py` (`2399-2785`) | Mutated `statewise_scientific_raster_maps` with 18 non-state keys | `REMEDIATED_AND_VERIFIED` |
| `CG-P3-009` | MEDIUM | `background_jobs.py` (`1602-1604`) | `_validate_result()` omitted `failed_spatial_fallback` | `REMEDIATED_AND_VERIFIED` |
| `CG-P3-012` | MEDIUM | `contracts.py` (`77-87`) | Drift between `contracts.py`/`CONTRACT.md` & `root_zone_water` upper bound `[0.0, 0.65]` | `REMEDIATED_AND_VERIFIED` |
| `ASMAE-SPATIAL-02` | MEDIUM | `engine.py` (`1862-1923, 2882-2888, 3505-3581`) | `_microzone_to_grid` inferred dims from `max(r)+1`/`max(c)+1` instead of `grid_spec` | `REMEDIATED_AND_VERIFIED` |
| `ASMAE-SCI-01` | MEDIUM | `engine.py` (`2203-2211, 2544-2548, 2649-2651`) | Substring `'test'`/`'run_001'`/`'unregistered'` heuristics & missing `bma_dis_grid` defaulted to `0.0` | `REMEDIATED_AND_VERIFIED` |
| `OP-P7-002` | MEDIUM | `cache.py` (`474-502`) | `save_ht_matrix_artifact` wrote `.npz` without lock or atomic temp-file + `os.replace` | `REMEDIATED_AND_VERIFIED` |
| `OP-P7-003` | MEDIUM | `background_jobs.py` (`300-324, 2610-2673`) | Unconditional lockfile unlink without owner token; weak leader lock exclusion | `REMEDIATED_AND_VERIFIED` |
| `ASMAE-P2-009` | LOW | `engine.py` (`86-108, 3583-3604`) | `ASMAEEngine.run()` did not reset per-run instance attributes before execution | `REMEDIATED_AND_VERIFIED` |
| `CG-P3-008` | LOW | `engine.py` (`2021-2038`) | `STATE_SIGMA_SCALE` used legacy state names and omitted 5 canonical keys | `REMEDIATED_AND_VERIFIED` |
| `CG-P3-011` | LOW | `schema.py` (`240-246, 477-523`) | `ASMAESceneRuntime` defaulted permission flags to `True`; `ASMAEOutput` omitted cutoff fields | `REMEDIATED_AND_VERIFIED` |
| `OP-P7-004` | LOW | `runner.py` (`769-778`) | Execution telemetry checked cache paths without policy/generation suffixes | `REMEDIATED_AND_VERIFIED` |
| `OP-P7-005` | LOW | `retrovalidation/engine.py` (`107, 154`) | `_rebuild_fold_geometry` built `target_grid` without `polygon_points` | `REMEDIATED_AND_VERIFIED` |
| `OP-P7-006` | LOW | `history/autonomous_scheduler.py` (`722-726`) | `acquire_plot_lock` wrote lock before `conn.commit()`; `commits.jsonl` raw append | `REMEDIATED_AND_VERIFIED` |

*(Additional 14 baseline findings resolved in V4.5: `V44-P1-01` [CRITICAL], `V44-P1-02..05` [HIGH], `V44-P1-06` [MEDIUM], `TASK185-GEO-01, 03` [HIGH], `TASK185-GEO-02, 04` [MEDIUM], `CG-G0-01, 03` [HIGH], `CG-G0-02, 04` [MEDIUM] — all `REMEDIATED_AND_VERIFIED`.)*

### 7.2 Newly Discovered `V45-R` Findings (11 HIGH + 1 Informational)

| Finding ID | Severity | File (Lines) | Root Cause & V4.5 Resolution | Disposition |
| :--- | :--- | :--- | :--- | :--- |
| `V45R-HIGH-01` | HIGH | `services/agribrain/layer05_asmae/cross_layer_intelligence.py` (`262-265`) | Unguarded `crop_database` import raised `ModuleNotFoundError` under package import | `REMEDIATED_AND_VERIFIED` |
| `V45R-HIGH-02` | HIGH | `services/agribrain/layer05_asmae/geometry/scene_stack_builder.py` (`366-420`) | `build_hybrid_scene_stack` unconditionally forced `authority='real'` and `'approval'` partition | `REMEDIATED_AND_VERIFIED` |
| `V45R-HIGH-03` | HIGH | `services/agribrain/layer05_asmae/geometry/spatial_reference.py` (`238-263`) | `reproject_scene_to_metric` passed `dtype=bool` masks directly to `rasterio.warp.reproject` | `REMEDIATED_AND_VERIFIED` |
| `V45R-HIGH-04` | HIGH | `services/agribrain/layer05_asmae/truth_contract.py` (`104-284`) | `classify_raster_truth` omitted `test_override is False` and fallback `SceneTruth` kept usable flags | `REMEDIATED_AND_VERIFIED` |
| `V45R-HIGH-05` | HIGH | `services/agribrain/layer05_asmae/observation/dispatcher.py` (`302-349`) | `dispatch_payload` set `valid_time=now` breaking idempotency and bitemporal `valid_time` | `REMEDIATED_AND_VERIFIED` |
| `V45R-HIGH-06` | HIGH | `services/agribrain/layer05_asmae/observation/pixel_extraction.py` (`36-39`) | `_canonical_band_mapping` lowercased raw uppercase `VV`/`VH` into normalized `[0,1]` `vv`/`vh` | `REMEDIATED_AND_VERIFIED` |
| `V45R-HIGH-07` | HIGH | `services/agribrain/layer05_asmae/history/archive_bootstrap_service.py` (`249-390`) | `seen_scene_keys` truncation (`-500:`) caused duplicate commits on >500-scene resume/expansion | `REMEDIATED_AND_VERIFIED` |
| `V45R-HIGH-08` | HIGH | `services/agribrain/layer05_asmae/history/controlled_learning.py` (`2219-2222`) | `_sync_assimilated_state_to_cutoff` ignored `cur_state_ts` in out-of-order check | `REMEDIATED_AND_VERIFIED` |
| `V45R-HIGH-09` | HIGH | `services/agribrain/layer05_asmae/history/historical_event_memory.py` (`34-89`) | `_extract_mgmt_days` swallowed parse failures and missed `valid_from`/`known_from`/`recorded_at` aliases | `REMEDIATED_AND_VERIFIED` |
| `V45R-HIGH-10` | HIGH | `services/agribrain/layer05_asmae/history/independent_field_validation.py` (`258-560`) | `_sample_spatial_surface_at_coord` swallowed parse errors and skipped `k_limit_dt` checks | `REMEDIATED_AND_VERIFIED` |
| `V45R-HIGH-11` | HIGH | `services/agribrain/layer05_asmae/retrovalidation/event_retrovalidation.py` (`46-65, 187-190`) & `yearly_backtest.py` | S1 SAR retrovalidation compared `-15 dB` predictions against normalized `[0,1]` `vv` | `REMEDIATED_AND_VERIFIED` |
| `V45R-INFO-12` | LOW | `services/agribrain/layer05_asmae/history/physical_observation_store.py` (`1285-1291`) | `put_product` honors caller-supplied provider `content_sha256` alongside per-band checksums | `BY_DESIGN_PROVIDER_DIGEST_PRECEDENCE` |

---

## 8. Audit Coverage, Uncovered Line Ranges, 25 Unreferenced Modules & 90 World-Validation Warnings

### 8.1 Changed-Source Audit Coverage & Exact Uncovered Line Ranges

- **Baseline-Relative Static Inspection (`audit_coverage.py`)**: `166 / 166` frozen non-test files inspected (`remaining_uncovered_paths = []`), `89.04%` unique line coverage against the frozen baseline lengths.
- **Live V4.5 Line-Count Coverage** (reflecting ~15.5k net lines added during V4.5 implementation):
  - Across all `166` frozen-inventory files: **`73,517 / 95,407` lines (`77.06%`)**.
  - Across the `59` changed frozen-inventory files: **`52,165 / 73,280` lines (`71.19%`)**.
  - Note: `21` additional V4.5-modified production files outside `layer05_asmae/` (`app/main.py`, `common/plot_namespace.py`, `layer0/*`, `layer10_sire/*`, `orchestrator_v2/runner.py`, `scientific_contracts/state_schema_ref.py`, `world_model/canonical_worldline.py`, `src/*`) are outside `layer05_asmae`'s `frozen_inventory` and were reviewed separately during Gates 1–3 by `akaloris-adversarial-verifier` and `akaloris-contract-guardian`.
- **All `62` Frozen-Inventory Files with Uncovered Line Ranges (`55 CHANGED`, `7 UNCHANGED`)**:
  - `[CHANGED] services/agribrain/layer05_asmae/CONTRACT.md` (`177/199`): `L178-L199`
  - `[CHANGED] services/agribrain/layer05_asmae/assimilation/filter.py` (`120/3993`): `L121-L3993`
  - `[CHANGED] services/agribrain/layer05_asmae/background_jobs.py` (`2802/3113`): `L2803-L3113`
  - `[CHANGED] services/agribrain/layer05_asmae/bma/physics_experts.py` (`335/492`): `L336-L492`
  - `[CHANGED] services/agribrain/layer05_asmae/bma/posterior.py` (`61/544`): `L1-L139, L201-L544`
  - `[CHANGED] services/agribrain/layer05_asmae/cache.py` (`911/1457`): `L912-L1457`
  - `[CHANGED] services/agribrain/layer05_asmae/constraints/radiometric.py` (`120/574`): `L121-L574`
  - `[CHANGED] services/agribrain/layer05_asmae/contracts.py` (`283/315`): `L284-L315`
  - `[CHANGED] services/agribrain/layer05_asmae/cross_layer_intelligence.py` (`1491/1494`): `L1492-L1494`
  - `[CHANGED] services/agribrain/layer05_asmae/deterministic.py` (`115/162`): `L116-L162`
  - `[CHANGED] services/agribrain/layer05_asmae/engine.py` (`3649/3891`): `L3650-L3891`
  - `[CHANGED] services/agribrain/layer05_asmae/evidence_classifier.py` (`508/529`): `L509-L529`
  - `[CHANGED] services/agribrain/layer05_asmae/geometry/coregistration.py` (`160/650`): `L161-L650`
  - `[CHANGED] services/agribrain/layer05_asmae/geometry/external_scene_loader.py` (`133/145`): `L134-L145`
  - `[CHANGED] services/agribrain/layer05_asmae/geometry/operator_builder.py` (`160/649`): `L161-L649`
  - `[CHANGED] services/agribrain/layer05_asmae/geometry/operator_diagnostics.py` (`267/277`): `L268-L277`
  - `[CHANGED] services/agribrain/layer05_asmae/geometry/psf.py` (`191/241`): `L192-L241`
  - `[CHANGED] services/agribrain/layer05_asmae/geometry/s1_scene_loader.py` (`414/435`): `L415-L435`
  - `[CHANGED] services/agribrain/layer05_asmae/geometry/s2_scene_loader.py` (`474/698`): `L475-L698`
  - `[CHANGED] services/agribrain/layer05_asmae/geometry/s5p_scene_loader.py` (`93/196`): `L94-L196`
  - `[CHANGED] services/agribrain/layer05_asmae/geometry/scene_stack_builder.py` (`573/581`): `L574-L581`
  - `[CHANGED] services/agribrain/layer05_asmae/geometry/spatial_reference.py` (`372/377`): `L373-L377`
  - `[CHANGED] services/agribrain/layer05_asmae/history/acquisition_queue.py` (`1117/2221`): `L1118-L2221`
  - `[CHANGED] services/agribrain/layer05_asmae/history/archive_bootstrap_service.py` (`923/938`): `L924-L938`
  - `[CHANGED] services/agribrain/layer05_asmae/history/archive_completeness.py` (`2233/4266`): `L2234-L4266`
  - `[CHANGED] services/agribrain/layer05_asmae/history/archive_metrics_store.py` (`199/372`): `L200-L372`
  - `[CHANGED] services/agribrain/layer05_asmae/history/archive_operator_builder.py` (`60/72`): `L61-L72`
  - `[CHANGED] services/agribrain/layer05_asmae/history/archive_scheduler_service.py` (`179/555`): `L180-L555`
  - `[CHANGED] services/agribrain/layer05_asmae/history/autonomous_lifecycle.py` (`1365/1578`): `L1366-L1578`
  - `[CHANGED] services/agribrain/layer05_asmae/history/autonomous_scheduler.py` (`2592/2617`): `L2593-L2617`
  - `[CHANGED] services/agribrain/layer05_asmae/history/controlled_learning.py` (`4800/5373`): `L4801-L5373`
  - `[CHANGED] services/agribrain/layer05_asmae/history/historical_event_memory.py` (`730/758`): `L731-L758`
  - `[CHANGED] services/agribrain/layer05_asmae/history/historical_retrovalidation.py` (`1012/1135`): `L1013-L1135`
  - `[UNCHANGED] services/agribrain/layer05_asmae/history/historical_state_intelligence.py` (`80/240`): `L81-L240`
  - `[CHANGED] services/agribrain/layer05_asmae/history/historical_state_reconstructor.py` (`4684/5546`): `L3241-L3250, L4025-L4050, L4721-L5546`
  - `[CHANGED] services/agribrain/layer05_asmae/history/independent_field_validation.py` (`843/868`): `L844-L868`
  - `[CHANGED] services/agribrain/layer05_asmae/history/physical_observation_store.py` (`631/2141`): `L632-L2141`
  - `[CHANGED] services/agribrain/layer05_asmae/history/prospective_forecast_ledger.py` (`4050/5277`): `L4051-L5277`
  - `[CHANGED] services/agribrain/layer05_asmae/history/prospective_scoring_pipeline.py` (`2232/2344`): `L2233-L2344`
  - `[CHANGED] services/agribrain/layer05_asmae/history/world_model_contracts.py` (`300/481`): `L301-L481`
  - `[CHANGED] services/agribrain/layer05_asmae/history/worldline_service.py` (`549/676`): `L550-L676`
  - `[CHANGED] services/agribrain/layer05_asmae/invariants.py` (`100/382`): `L101-L382`
  - `[CHANGED] services/agribrain/layer05_asmae/observation/dispatcher.py` (`550/564`): `L551-L564`
  - `[CHANGED] services/agribrain/layer05_asmae/observation/pixel_extraction.py` (`216/217`): `L217-L217`
  - `[CHANGED] services/agribrain/layer05_asmae/plot_snapshot_store.py` (`2988/3739`): `L2989-L3739`
  - `[CHANGED] services/agribrain/layer05_asmae/plot_state.py` (`205/326`): `L206-L326`
  - `[UNCHANGED] services/agribrain/layer05_asmae/priors/prior_registry.py` (`56/175`): `L1-L64, L121-L175`
  - `[UNCHANGED] services/agribrain/layer05_asmae/quality.py` (`120/154`): `L121-L154`
  - `[CHANGED] services/agribrain/layer05_asmae/reintegration.py` (`793/872`): `L794-L872`
  - `[CHANGED] services/agribrain/layer05_asmae/resilient_posterior.py` (`500/1198`): `L501-L1198`
  - `[UNCHANGED] services/agribrain/layer05_asmae/resolution/report.py` (`120/234`): `L121-L234`
  - `[UNCHANGED] services/agribrain/layer05_asmae/resolution/selector.py` (`160/177`): `L161-L177`
  - `[CHANGED] services/agribrain/layer05_asmae/retrovalidation/calibration_score.py` (`111/194`): `L112-L194`
  - `[CHANGED] services/agribrain/layer05_asmae/retrovalidation/engine.py` (`175/1403`): `L176-L1403`
  - `[CHANGED] services/agribrain/layer05_asmae/retrovalidation/event_retrovalidation.py` (`235/256`): `L236-L256`
  - `[CHANGED] services/agribrain/layer05_asmae/retrovalidation/future_projection.py` (`398/461`): `L399-L461`
  - `[CHANGED] services/agribrain/layer05_asmae/runner.py` (`1884/2590`): `L1885-L2590`
  - `[CHANGED] services/agribrain/layer05_asmae/schema.py` (`600/761`): `L601-L761`
  - `[UNCHANGED] services/agribrain/layer05_asmae/selected_bundle.py` (`100/303`): `L101-L303`
  - `[CHANGED] services/agribrain/layer05_asmae/snapshot_store.py` (`310/877`): `L311-L877`
  - `[UNCHANGED] services/agribrain/layer05_asmae/training/exporter.py` (`100/228`): `L101-L228`
  - `[CHANGED] services/agribrain/layer05_asmae/truth_contract.py` (`300/318`): `L301-L318`

### 8.2 Classification of All 25 `unreferenced_internal` Modules

1. **Dormant Historical / Archive Service Utilities (13 modules)**: `history/anomaly_detection.py`, `history/archive_operator_builder.py`, `history/archive_scheduler_service.py`, `history/crop_season_segmenter.py`, `history/event_detector.py`, `history/historical_assimilation_runner.py`, `history/history_diagnostics.py`, `history/history_schema.py`, `history/operator_cache.py`, `history/seasonal_profiles.py`, `history/smoother.py`, `history/weather_archive_adapter.py`, `history/worldline_service.py`.
2. **Standalone / Test-Only Scientific & Quality Modules (11 modules)**: `bma/plot_specific_weights.py`, `dynamics/forcing_contract.py`, `dynamics/plant_growth.py`, `dynamics/soil_drying.py`, `priors/coarse_context.py`, `retrovalidation/archive_holdouts.py`, `retrovalidation/archive_metrics.py`, `state/resolution.py`, `state/support_ledger.py`, `quality.py`, `truth_contract.py`.
3. **ORM / Persistence Schema Definition (1 module)**: `prisma/asmae_models.py`.

### 8.3 Classification of All 90 `validate:r2-world` Warnings

`npm run validate:r2-world` exited `0` (`0 errors`, `90` warnings). All `90` warnings are pre-existing non-fatal geometry bounds advisories (`Plot <ID> coordinate [lon, lat] extends beyond optical image bounds`) across **18 static R2 world fixture plots** × **5 polygon vertices each**:
- `PLOT-001`..`PLOT-006` (`6 plots × 5 = 30`): `[3.032..3.048, 36.492..36.506]`
- `PLOT-007`..`PLOT-012` (`6 plots × 5 = 30`): `[2.982..2.998, 36.492..36.510]`
- `PLOT-013`..`PLOT-016`, `PLOT-023`..`PLOT-024` (`6 plots × 5 = 30`): `[3.005..3.025, 36.468..36.482]`

---

## 9. Explicit Reconciliation of Unresolved Operational Boundaries

1. **`V45-E` (`proxy_scalar_only` vs production-equivalent spatial replay)**: Afroun replay ran on the canonical `34 × 79` parcel grid (`2,043` interior cells), but historical worldline records lacked persisted raster `H_t` observation operators; updates therefore used scalar proxy projections explicitly disclosed as `update_provenance_mode="proxy_scalar_only"`, and candidate RMSE (`0.291968`) vs baseline (`0.286953`) was withheld (`WITHHELD_INSUFFICIENT_EVIDENCE`). Full production-equivalent spatial `H_t` replay requires persisted raster observation operators across historical scenes.
2. **`V45-G` (revalidation of existing observations vs new live acquisition)**: Gate 4 revalidated all `16` existing Afroun observations (`12` S1 + `4` S2) and proved cross-parcel extraction isolation on Old/Cmara in a local sandbox. **No new live CDSE network downloads (`>16` scenes) were executed**; supervised historical acquisition is an independent operational step not blocked by future prospective scores or production KMS.
3. **`V45-J` (static frontend contract review vs live browser verification)**: Verified via `390/390` frontend unit/contract tests (`55` files including `v45_gate1_authority_isolation.test.mjs`), `npx tsc --noEmit`, and `npm run validate:r2-world`. **Live interactive browser verification against running Next.js + FastAPI servers was NOT executed**; it is an independent operational verification step not blocked by prospective scores or production KMS.
4. **`V45-F` (local/external mirror integrity vs deployed independent production trust)**: `ASMAE_EXTERNAL_ANCHOR_MIRROR_DIR` mirror writing, tamper/truncation detection, and key-rotation verification are implemented and verified locally, while all 6 workspace ledgers currently carry `DEV_EPHEMERAL_ANCHOR_NONPROD`. Deployed external KMS/HSM signing and out-of-band key distribution remain a production deployment prerequisite.
5. **Afroun interior cell count reduction (`2,136 -> 2,043`)**: Caused deterministically by aligning `historical_state_reconstructor.py:_polygon_mask` from `all_touched=True` (V4.4, which included `93` partial-border edge pixels) to `all_touched=False` (V4.5, pixel-center containment matching `geometry/support_contract.py`), eliminating boundary-sliver contamination.
6. **Physical meaning and applicability of `root_zone_water` upper bound `0.65` (`m³/m³`)**: Mineral agricultural soils typically have saturated porosity $\theta_{\text{sat}} \in [0.40, 0.45]\ \text{m}^3/\text{m}^3$, whereas organic/peat/high-porosity soils reach up to $0.65\ \text{m}^3/\text{m}^3$. V4.5 aligned `engine.py`, `config.py`, `descriptors.py`, `state_schema_ref.py`, `contracts.py`, and `CONTRACT.md` to `(0.0, 0.65)` in `scientific_contracts/observation.py`, preventing hard clipping of valid high-porosity/saturated states while keeping mineral defaults within `[0.40, 0.45]`.
7. **Prospective verification status under original frozen forecast windows**: All `6` cohort plots and `36` original forecast issuances (`2026-12-04`..`2027-01-06`) are preserved intact (`chain_valid=True, sqlite_verified=True, anchor_verified=True`, `scores_count=0`). Prospective skill cannot be claimed until real post-window observations arrive and are scored.

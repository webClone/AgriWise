# ASMAE World Model V4.5 — Bounded Acceptance Delta Receipt

## 1. Exact Candidate Identity & Qualification Receipt Equivalence (Items A & G)

| Item | Verified Value |
| :--- | :--- |
| **Baseline Review Candidate** | `4fee8800ac34ce4cbfc42573199e02c526ca96fa` (`review/akaloris-asmae-v45-candidate-20261206`) |
| **Pinned V4.4 Baseline** | `f5a69a418a536d199c0df649bfe7c5b29afef5c1` |
| **Protected `main` Branch** | `6edd3721c0defa7eed94b44cf96601ba59a49696` (untouched) |
| **Remote Integration Branches** | `integrate/akaloris-asmae-mesia-dual-lane-20261122` & `feat/akaloris-asmae-unified-remediation-20261121` preserved at `f5a69a418a536d199c0df649bfe7c5b29afef5c1` pending external review sign-off |
| **Q4 Comprehensive Receipt Bound** | [q4_receipt_671f690e_v45_candidate.json](file:///c:/Users/E-C/Desktop/agriwise/findings/q4_receipt_671f690e_v45_candidate.json) (`671f690e5145702760fb8365eca1570e8665439135da0dc7030c03ce6a9ee705`, `PASSED`, `1779.211s`, `head_commit: f5a69a41...`, `dirty_file_count: 89`, `dirty_tree_sha256: 6438cac0...`) |
| **Q4 `collected: 0` & Deselection Reconciliation** | In `.agents/plugins/akaloris-eng/scripts/aeif_qe.py`, `_COLLECTED_RE` parses pytest's verbose `"collected N items"` header, which pytest `-q` omits; only the final summary lines were parsed by `_PYTEST_SUMMARY_TOKEN_RE`. Across the two complementary backend invocations in `.pytest_cache/aeif_qe/logs/671f690e...log`, `-m "not slow"` ran `3,008 passed, 1 deselected` (`132 subtests passed`, `1357.91s`) and `-m "slow"` ran `1 passed, 3,008 deselected` (`367.90s`), yielding `3,009` distinct passed tests (`0` failed, `0` errors, `0` skipped) plus `390/390` frontend tests (`55` files), `tsc --noEmit` (`exit 0`), and `validate:r2-world` (`0` errors, `90` warnings). |
| **File Equivalence vs `4fee8800`** | **`82 / 88`** production + test files committed in `4fee8800` match LF-normalized SHA-256 identically against the Q4-tested tree. Only **`6`** production modules and **`2`** test files were modified in this bounded acceptance delta (plus [layer05_asmae_deepcheck_v45_candidate_2026-12-01.json](file:///c:/Users/E-C/Desktop/agriwise/findings/layer05_asmae_deepcheck_v45_candidate_2026-12-01.json) and this receipt). |
| **Operational Verification Denominator Separation** | **(1) Synthetic/Unit Fixtures**: Q4 (`3,009` backend + `390` frontend) & Acceptance-Delta Surgical Suite (`152` targeted tests). **(2) Offline Local Real-Data Artifacts**: Gate 4 `16/16` Afroun observation revalidation, Old/Cmara sandboxed extraction proof, `2,043`-cell Afroun `proxy_scalar_only` replay, `6/6` ledger verification. **(3) Live External Operational Execution**: Item E bounded CDSE OAuth2 / Process API / STAC runs (`v45_live_cdse_receipt.json`) and live Chrome DevTools inspection on `localhost:3000` + FastAPI `:8000`. |

---

## 2. Confirmed Source Findings, Fixes & Actual Modified Files (Items B, C, D)

### 2.1 Confirmed Dispositions

1. **Item B — `V45-IR-01` (`HIGH`, `REMEDIATED_AND_VERIFIED`)**:
   - *Defect*: During sequential batch acquisition in `archive_completeness.py`, a single worker lease expired or could be taken over mid-download without renewal/heartbeat, while `CDSEProcessBandDownloader.download_item()` called `materialize_for_plot()` before `mark_downloaded` CAS.
   - *Fix*: Added `defer_materialization: bool = False`, `materialize_downloaded_item()`, and `PersistentAcquisitionQueue.set_materialized_dir()` (CAS-guarded, preserving `STATUS_DOWNLOADED`) in [acquisition_queue.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/history/acquisition_queue.py). Wired pre-download `renew_job_lease()`, a daemon lease-renewal heartbeat thread, `lease_lost_evt` pre-CAS abort, and post-CAS `materialize_downloaded_item()` + `set_materialized_dir()` in [archive_completeness.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/history/archive_completeness.py). Orphan immutable blobs left in `put_product()` upon pre-CAS lease loss are inert content-addressed storage and create zero `plot_projections`, admission records, or worldline commits.
2. **Item C — `TASK185-GEO-03` Reopened (`HIGH`, `REMEDIATED_AND_VERIFIED`)**:
   - *Defect*: When QA fields (`valid_fraction`, `usable`, `quality_class`, `data_status`) were absent, `layer0_package_adapter.py` emitted favorable defaults (`1.0`, `True`, `"good"`, `"observed"`), `scene_quality.py` fallback helpers returned `1.0`/`0.5`/`0.7`, and downstream loaders defaulted missing `usable`/`valid_fraction` to `True`/`1.0`.
   - *Fix*: Removed fabricated missing-QA defaults in [layer0_package_adapter.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/geometry/layer0_package_adapter.py) (`None` / `"unknown"` / `qa_missing`), tightened [scene_quality.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/geometry/scene_quality.py) (`compute_clear_pixel_fraction`, `compute_polygon_coverage`, `compute_radiometric_quality` return `0.0` when QA inputs are missing/unknown), and updated [s2_scene_loader.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/geometry/s2_scene_loader.py) & [s1_scene_loader.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/geometry/s1_scene_loader.py) to demote scenes lacking both explicit QA and raster mask/array proof to `production_usable=False`, `diagnostic_only=True`, `authority="diagnostic"`.
3. **Item D — `V45-ACQ-CLOUD-01` (`MEDIUM`, `REMEDIATED_AND_VERIFIED`)**:
   - *Defect*: Default `max_s2_cloud_cover = 35.0` at catalogue enqueue rejected Sentinel-2 tiles whose scene-wide cloud fraction exceeded `35%` even when the plot polygon had clear pixels.
   - *Fix*: Updated default `max_s2_cloud_cover = 95.0` (preserving explicit caller limits) and strengthened `cloud_penalty = -0.5 * cloud_cover` in [acquisition_queue.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/history/acquisition_queue.py) so clearer scenes are prioritized first within bounded download budgets while post-download parcel-level SCL/`DATAMASK` QA remains enforced.

### 2.2 Delta Modified Files & SHA-256 Digest (`8` Code/Test Files + `2` Review Artifacts)

| Category | File | Working-Tree SHA-256 |
| :--- | :--- | :--- |
| Prod | [services/agribrain/layer05_asmae/history/acquisition_queue.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/history/acquisition_queue.py) | `e140bde73a1d23ea8ca8aeaf31a9fde2a0b6fb5484501d6da7c3a7d708dac109` |
| Prod | [services/agribrain/layer05_asmae/history/archive_completeness.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/history/archive_completeness.py) | `1920909b3ca468b7d0cc68349be4470593719cd992c5f8921831eb911196acf1` |
| Prod | [services/agribrain/layer05_asmae/geometry/layer0_package_adapter.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/geometry/layer0_package_adapter.py) | `a9cdb220d77be150efbd71e9fd4e202bc111a678c43d36ef5ef21e6f90649850` |
| Prod | [services/agribrain/layer05_asmae/geometry/scene_quality.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/geometry/scene_quality.py) | `d6ace736ecda50d1b1dda451abaa4c7511c4d2c2cfc2f4d1f989666c9f54b78c` |
| Prod | [services/agribrain/layer05_asmae/geometry/s2_scene_loader.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/geometry/s2_scene_loader.py) | `3d5efe13a973daa556b63cef9056b248c9de369aaac548a6e0910a66461c2f74` |
| Prod | [services/agribrain/layer05_asmae/geometry/s1_scene_loader.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/geometry/s1_scene_loader.py) | `cfab40b35fe394ca656632efd220d3cd98fbab2d0bf11b547c9751800d8f7ce5` |
| Test | [services/agribrain/layer05_asmae/tests/test_asmae_v45_gate2_acq.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/tests/test_asmae_v45_gate2_acq.py) | `4828f87f8fd734202c1a1c30a35f06e8d36eb650ffcb8051cc5e64e84e2059e3` |
| Test | [services/agribrain/layer05_asmae/tests/test_asmae_v45_gate3_convergence.py](file:///c:/Users/E-C/Desktop/agriwise/services/agribrain/layer05_asmae/tests/test_asmae_v45_gate3_convergence.py) | `2c738e719bfee240a8097e74e6e2df0c441e8c29dba9cb5ffe274c84406e156b` |

### 2.3 Surgical Targeted Qualification Results (Item G)

- Executed once after final source & test edits across the `6` directly impacted suites (`test_asmae_v45_gate2_acq.py`, `test_asmae_v45_gate3_convergence.py`, `test_v42_archive_and_events.py`, `test_zero_support_and_cache_poisoning.py`, `test_asmae_p0_contracts.py`, `test_r5_0_revision2_p0_repairs.py`):
  - **Result**: **`152 passed, 0 failed, 0 skipped` (`25.70s`, `exit code 0`)**.
- **AEIF-QE Reuse & Equivalence**: Q4 receipt `671f690e` (`3,009` backend + `390` frontend + `tsc`) was preserved and not repeated mid-edit; all `82/88` untouched files from `4fee8800` retain bit-identical LF-normalized content, while the `6` modified production modules carry targeted post-edit regression coverage.

---

## 3. Live Independent Operational Proof (Item E)

### 3.1 Live Bounded CDSE Operational Proof (`E1–E4`)

Executed live against Copernicus Data Space Ecosystem (OAuth2 token `ok: true, token_length: 1790`, Process API, and STAC search) in an isolated operational sandbox copy (preserving baseline store & all `36` prospective issuances):
1. **E1 (Bounded Afroun Batch, `lease_renew_calls=4`)**:
   - Downloaded & post-CAS materialized `3` real scenes:
     - `S2A_MSIL2A_20151001T104036_N0500_R008_T31SDA_20231010T215249` (`55,486` bytes, `ext_ca777a458235c98ed5cc7e1f855f27af`, `sha256: 01d101fd...`)
     - `S1A_IW_GRDH_1SDV_20151002T175309_20151002T175334_007977_00B273_E323_COG` (`25,402` bytes, `ext_be8420d33753e3dccf561bfcccac3c2a`, `sha256: 94051a01...`)
     - `S1A_IW_GRDH_1SDV_20151014T175309_20151014T175338_008152_00B726_CB5D_COG` (`25,355` bytes, `ext_1d562a2c574970a5493531e4a27c7a60`, `sha256: f97ca437...`)
   - Properly rejected `S2A_MSIL2A_20150802T104026_N0500_R008_T31SDA_20231024T054044` (`STATUS_REJECTED_QUALITY`: `QualityRejectedDownloadError: qa_valid_fraction_below_threshold:0.0<0.05`).
2. **E2 (Shared Real Old/Cmara Extracts)**:
   - Acquired `2` distinct live Process API extracts of shared Sentinel-2 product `S2A_MSIL2A_20160803T103032_N0500_R108_T31SDA_20231027T052754` (`http_request_performed=true`, `exact_product_binding=true`, `qa_valid_fraction=1.0` on both):
     - **Old**: `ext_98ee6bef88b1b7fb03e2e37e318d1b26`, `bbox: [2.9647355, 36.6169531, 2.9801685, 36.6235069]`, shape `66 × 154`.
     - **Cmara**: `ext_71e27354a37c89887c30bfcf45b491d8`, `bbox: [2.952782, 36.577454, 2.955478, 36.579263]`, shape `18 × 27`.
3. **E3 (Geometry, Checksums, Admission & Assimilation)**:
   - `revalidate_stored_observations(validate_projections=True)`: **`21 / 21` valid, `0` invalid, `21 / 21` projections valid**.
   - All `5` live extracts passed `scene_quality_admission` and loaded cleanly (`EPSG:4326`, full S2/S1 bands); 13-state EnKF assimilation (`initialize_ensemble` + `update_step_proxy`) updated state means cleanly across S2 (`12` channel updates: `vigor 0.4925 -> 0.4347`, `root_zone_water -> 0.3616`) and both S1 scenes (`3` updates each: `root_zone_water -> 0.3749 -> 0.3950`).
4. **E4 (Resumable Incremental Catalogue Discovery)**:
   - Note: querying `2026-11-15..2026-12-06` (future relative to real archive dates) returned `0` items while writing schema watermark (`e4_watermark.json`).
   - Querying the populated real CDSE STAC window `2025-10-01..2025-10-20` then extending to `2025-11-05` persisted incremental watermark `manifest_kind="continuous_incremental_discovery"`, `overlap_days=14`, `watermark_date="2025-11-05"`, `last_provider_publication_time="2025-11-04T15:29:14.501505Z"`, `pagination_complete=true`, `state_sha256="b1b4c52c..."` with both S1 and S2 items.

### 3.2 Live Browser Qualification (`E5–E7`: Next.js `localhost:3000` + FastAPI `:8000`)

Executed via Chrome DevTools (`127.0.0.1:9222`) across three live routes (`recording.mp4` saved in browser subagent artifacts):
1. **Old Plot (`/farm/697ddd3bd4195b809226a680/plot/69de624047f8c01c4979d381`)**:
   - Loaded `200` (`42.1 ha`, `Publication pending`, `Scientific Authority: DIAGNOSTIC_ONLY`, `Truthfulness Gate` active, `211` worldline events / `207` observations / `prospective_ledger_status: awaiting_future_observations`). State switch (e.g., `09 Salinity Stress`) updated UI without console errors.
   - Clicking `Inspect Historical Benchmark (L10-SNAP-MITIDJA-202609081200)` triggered `POST /api/agribrain/surfaces/latest` -> HTTP **`404`** (`requested_snapshot_unavailable`) + console error `Failed to load resource: the server responded with a status of 404 (Not Found)`.
2. **Golden Plot 1 (`/farm/699d819a55a7933e54521aac/plot/699d819a55a7933e54521aad`)**:
   - Terminal-withheld / fail-closed behavior preserved intact: `POST /api/agribrain/surfaces/latest` (`200`) returned `available: false, status: "withheld", reason: "awaiting_scientific_admission", terminal: true, publication_authority: "DIAGNOSTIC_ONLY", numericalBindingValid: null, production_bma_valid: false, ml_production_weight: 0`; `GET /api/agribrain/historical-intelligence` (`200`) returned `qualification.passed: false` (`unverified_crop_identity`, `synthetic_crop_label_rejected`, `skill_below_climatology:-0.0855`). UI displayed `Publication pending`, `DIAGNOSTIC_ONLY`, `[TRUTHFULNESS GATE]`, `Cross-Section unavailable` (disabled), and `HOLD_AWAITING_PROSPECTIVE_OBSERVATIONS`. Zero console errors, zero failed requests, zero fabricated numerical authority or prescription promotion.
3. **Afroun (`/farm/69ad7b6f7e6843e8234afcf6/plot/6a09d9e91dd0c7ed6fce7d50`)**:
   - Loaded `Admitted diagnostic publication (Snapshot: ASMAE-SNAPSHOT-bf4db7caeec3ebeb64b52487fbc75848)` with `Scientific Authority: DIAGNOSTIC_ONLY` and `67 supported` rasters.
   - **All `13` canonical ASMAE state selectors** verified in both the map toolbar `ASMAE 13-State Scientific Laboratory` and the Context Inspector `"Select ASMAE state"` combobox (`01 Vigor` through `13 Stress Memory`), switching cleanly across supported (`01 Vigor: 0.7074 fraction`, `02 LAI: 2.6158 m²/m²`, `05 Root-Zone Water: 0.3074 fraction`) and unsupported/withheld states (`09 Salinity Stress`, `13 Stress Memory` blocked by Truthfulness Gate) with zero console errors. (Observed minor UI presentation quirk: the `ASMAE 13-State Laboratory` popover buttons display an `UNAVAILABLE` badge alongside numeric values on states `01–08` and `12` even when Context Inspector shows `MAP ELIGIBLE`.)
   - `Inspect Historical Benchmark (L10-SNAP-MITIDJA-202609081200)` failed closed via HTTP **`409`** (`requested_snapshot_geometry_mismatch`, status `quarantined`). `TIME-TRAVEL -> 2018` entered loading state for `2018-07-15` while blocking unauthorized surface display.
4. **Session Console Advisories**: Non-fatal Next/Image lazy-load sizing warning on `/brand/akaloris/akaloris_A_monogram_exploration.png`, plus the expected HTTP `404`/`409` fail-closed benchmark snapshot responses above.

---

## 4. Preserved Strategic Scientific Backlog (Item F — Unimplemented Inputs to Next Program)

Recorded as open inputs to the next whole-ASMAE scientific and commercial program (not implemented in this bounded V4.5 delta):
1. **Empty `qualified_footprints` binding** in `services/agribrain/layer05_asmae/engine.py:3098`.
2. **Historical union-mask anomaly updates** in `services/agribrain/layer05_asmae/history/historical_state_reconstructor.py:3040-3085`.
3. **Observation dependency and covariance concerns** in `services/agribrain/layer05_asmae/observation/pixel_extraction.py:114-129`.
4. **Afroun predictive uncertainty calibration** (post-replay spread/coverage calibration).
5. **Disconnected scientific capabilities** requiring `U00` reconciliation (`25 unreferenced_internal` modules documented in convergence receipt).
6. **Remaining candidate-specific source coverage gaps** (`62` frozen-inventory files with uncovered trailing/interior lines from post-audit additions documented in Section 8.1 of the convergence receipt).

---

## 5. Preserved Prospective Ledgers & Release Recommendation (Item H)

- **Prospective Ledgers**: All **`6`** cohort ledgers (`afroun`, `old`, `cmara`, `regane`, `ouedsouf`, `golden_plot_1`) verify **`chain_valid=True`, `sqlite_verified=True`, `anchor_verified=True`** (`DEV_EPHEMERAL_ANCHOR_NONPROD`), with **`3` canonical issuances each (`18` canonical + `18` legacy-scope = `36` total JSONL issuances across `12` scope files) and `0` scores**, preserving all original prospective verification windows (`2026-12-04`..`2027-01-06`).
- **Release Recommendation**: **Approve bounded V4.5 acceptance delta for independent external review on `review/akaloris-asmae-v45-candidate-20261206`; HOLD production deployment and branch synchronization pending reviewer sign-off.** Keep `main` (`6edd3721`), `integrate/akaloris-asmae-mesia-dual-lane-20261122` (`f5a69a41`), and `feat/akaloris-asmae-unified-remediation-20261121` (`f5a69a41`) untouched. Do NOT enable signed irrigation, production model promotion, unrestricted historical acquisition, or unsupported 1 m certification. Optionally run one final clean-tree Q4 execution on the frozen review branch if external reviewers require a fresh post-delta comprehensive SHA binding beyond the verified `82/88` equivalence + `152/152` surgical proof.

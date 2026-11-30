import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  buildPhysicalDiagnosticExplanations,
  detectIncrementalWorldlineUpdate,
  summarizeSpatialCoverageAndUncertainty,
  summarizeWorldModelV1View,
} from "../../src/lib/agribrain/historical-world-model-view.mjs";

test("World Model V1 UI summary preserves unverified crop identity, synthetic rejection, and exploratory tag", () => {
  const unverifiedView = summarizeWorldModelV1View({
    domain_identity: {
      resolved_crop_code: "unknown",
      crop_identity_verified: false,
      tenant_identity_verified: false,
      synthetic_label_rejected: true,
      soil_texture: "sandy",
    },
    crop_context_as_of: {
      crop: "unknown",
      crop_identity_verified: false,
      physical_regime: "UNVERIFIED_CROP_REGIME",
      unknown_probability: 0.72,
    },
    crop_identity_timeline: [{ top_group: "cereal", unknown_probability: 0.72 }],
    retrovalidation_summary: {
      exploratory_by_horizon: {
        exploratory_36_90d: { n: 24, skill_vs_persistence: 0.14, joint_forecast_rmse: 0.068 },
      },
      scientific_failure_diagnosis: {
        primary_cause: "unverified_domain_identity",
        recommended_evidence_to_unblock: ["Populate a verified non-synthetic CropCycle record."],
      },
    },
  });

  assert.equal(unverifiedView.cropVerified, false);
  assert.equal(unverifiedView.cropBadgeLabel, "Unverified Crop (EO Group Posterior Only)");
  assert.equal(unverifiedView.tenantLabel, "Isolated Dev Fixture");
  assert.equal(unverifiedView.syntheticRejected, true);
  assert.equal(unverifiedView.asOfCropLabel, "unknown / EO mixture");
  assert.equal(unverifiedView.unknownMassPct, 72);
  assert.equal(unverifiedView.exploratory36_90d?.exploratoryOnly, true);
  assert.equal(unverifiedView.primaryFailureCause, "unverified_domain_identity");

  const verifiedView = summarizeWorldModelV1View({
    domain_identity: {
      resolved_crop_code: "citrus",
      crop_identity_verified: true,
      tenant_identity_verified: true,
      synthetic_label_rejected: false,
    },
    crop_context_as_of: {
      crop: "citrus",
      crop_identity_verified: true,
      physical_regime: "ACTIVE_FRUITING",
      unknown_probability: 0.01,
    },
  });
  assert.equal(verifiedView.cropVerified, true);
  assert.equal(verifiedView.cropBadgeLabel, "Verified CropCycle: citrus");
  assert.equal(verifiedView.tenantLabel, "Verified");
  assert.equal(verifiedView.asOfCropLabel, "citrus");

  const v2RegView = summarizeWorldModelV1View({
    crop_chronology_hash: "abcdef0123456789",
    weather_lineage_hash: "9876543210fedcba",
    cross_layer_prior_version: "cross_layer_bridge_v3",
    withheld_reprocessed_after_k_count: 3,
    domain_identity: {
      resolved_crop_code: "wheat",
      crop_identity_verified: false,
      crop_declaration_authority: "REGISTRY_DECLARED",
      tenant_identity_verified: false,
      is_isolated_dev_fixture: false,
      tenant_ownership_source: "explicit_tenant_partition",
    },
    crop_context_as_of: {
      crop: "unknown",
      crop_identity_verified: false,
      crop_declaration_authority: "REGISTRY_DECLARED",
      physical_regime: "PRE_KNOWN_CYCLE_UNKNOWN",
      unknown_probability: 0.88,
    },
  });
  assert.equal(v2RegView.cropDeclarationAuthority, "REGISTRY_DECLARED");
  assert.equal(v2RegView.cropBadgeLabel, "Registry Declared (wheat · Unconfirmed)");
  assert.equal(v2RegView.tenantLabel, "Unverified Tenant Partition");
  assert.equal(v2RegView.preKnownCycleUnknown, true);
  assert.equal(v2RegView.withheldReprocessedAfterK, 3);
  assert.equal(v2RegView.cropChronologyHash, "abcdef0123456789");

  const v21CachedTenant = summarizeWorldModelV1View({
    observation_lineage_hash: "1122334455667788",
    input_manifest_hash: "8877665544332211",
    domain_identity: {
      resolved_crop_code: "citrus",
      crop_identity_verified: false,
      crop_declaration_authority: "REGISTRY_DECLARED",
      tenant_identity_verified: false,
      tenant_identity_fresh_db_verified: false,
      tenant_authority_tier: "CACHED_REGISTRY_IDENTITY_ONLY",
      tenant_ownership_source: "cached_farm_doc_user_id_offline_cache",
    },
    prospective_forecast_ledger: {
      status: "awaiting_future_observations",
      scope_partition_mode: "v3_4part_sqlite_wal",
      sqlite_verified: true,
      issuance_count: 3,
      scored_forecast_count: 0,
      worldline_verified_score_count: 0,
      expired_unobserved_count: 1,
      window_status_counts: {
        awaiting_future_observations: 1,
        awaiting_qualified_observation: 1,
        observation_rejected: 0,
        scored: 0,
        expired_unscored: 1,
        incomparable: 0,
      },
      worldline_verified_prospective_metrics: { effective_sample_count: 0 },
    },
    causal_integrity_gates: {
      domain_and_geometry_scoped: true,
      domain_cache_scope_verified: true,
      bitemporal_observation_version_isolation: true,
      weather_publication_lag_enforced: true,
    },
    epistemic_skill_separation: {
      doctrine: "reconstruction_skill != prospective_forecast_skill != causal_intervention_skill",
      causal_intervention_status: "withheld_untested",
    },
  });
  assert.equal(v21CachedTenant.tenantFreshDbVerified, false);
  assert.equal(v21CachedTenant.tenantLabel, "Cached Registry (Non-Live Cache)");
  assert.equal(v21CachedTenant.observationLineageHash, "1122334455667788");
  assert.equal(v21CachedTenant.inputManifestHash, "8877665544332211");
  assert.equal(v21CachedTenant.prospectiveLedgerStatus, "awaiting_future_observations");
  assert.equal(v21CachedTenant.prospectiveLedgerIssuances, 3);
  assert.equal(v21CachedTenant.prospectiveLedgerVerifiedScores, 0);
  assert.equal(v21CachedTenant.prospectiveLedgerExpiredUnobserved, 1);
  assert.equal(v21CachedTenant.prospectiveLedgerSqliteVerified, true);
  assert.equal(v21CachedTenant.prospectiveLedgerScopeMode, "v3_4part_sqlite_wal");
  assert.equal(v21CachedTenant.prospectiveLedgerWindowCounts?.awaiting_qualified_observation, 1);
  assert.equal(v21CachedTenant.causalIntegrityGates, true);
  assert.equal(v21CachedTenant.causalIntegrityGateDetails?.domain_cache_scope_verified, true);
  assert.equal(v21CachedTenant.causalInterventionStatus, "withheld_untested");
});

test("World Model V3.1 operational spatial intelligence: variable resolution, forecast maps with uncertainty, physical diagnostics, and incremental updates", () => {
  const payload = {
    available: true,
    plot_id: "6a09d9e91dd0c7ed6fce7d50",
    as_of_date: "2026-09-01",
    valid_time_T: "2026-09-01T23:59:59+00:00",
    knowledge_cutoff_K: "2026-09-01T23:59:59+00:00",
    archive_state_version: "wl=203:ev_203|wm=v3.1",
    assimilated_observation_count: 203,
    days_since_last_observation: 3,
    state_means: {
      vigor: 0.64,
      lai: 2.35,
      canopy_water: 0.48,
      root_zone_water: 0.245,
    },
    state_stds: {
      vigor: 0.041,
      lai: 0.18,
      canopy_water: 0.038,
      root_zone_water: 0.032,
    },
    domain_identity: {
      resolved_crop_code: "unknown",
      crop_identity_verified: false,
      soil_texture: "LOAM",
    },
    effective_resolution_by_state: {
      ASMAE_VIGOR: 10,
      ASMAE_ROOT_ZONE_WATER: 40,
    },
    resolution_summary_by_state: {
      ASMAE_VIGOR: {
        base_m: 10,
        min_m: 10,
        median_m: 10,
        max_m: 20,
        is_spatially_varying: true,
        edge_degraded_pixels: 6,
        low_support_pixels: 1,
        high_dispersion_pixels: 0,
      },
    },
    suppressed_spatial_states: {
      thermal_stress: { spatial_support: "unavailable", reason: "No calibrated TIR observation" },
    },
    spatial_surfaces: [
      {
        surface_type: "ASMAE_VIGOR",
        state_key: "vigor",
        effective_resolution_m: 10,
        values: [
          [0.61, 0.66, 0.68],
          [0.59, null, 0.65],
        ],
        uncertainty: [
          [0.035, 0.04, 0.042],
          [0.048, null, 0.039],
        ],
        local_resolution_map_m: [
          [20, 10, 20],
          [20, 20, 10],
        ],
      },
    ],
    causal_forecasts: [
      {
        horizon_days: 7,
        target_valid_time: "2026-09-08T23:59:59+00:00",
        predicted_states: { vigor: 0.62, root_zone_water: 0.228 },
        predicted_state_stds: { vigor: 0.058, root_zone_water: 0.044 },
        predicted_channels: {
          ndvi: { mean: 0.54, sigma: 0.052, y_pers: 0.56 },
          ndmi: { mean: 0.31, sigma: 0.048, y_pers: 0.33 },
        },
        spatial_forecast_surfaces: [
          {
            surface_type: "ASMAE_VIGOR",
            state_key: "vigor",
            horizon_days: 7,
            effective_resolution_m: 10,
            values: [
              [0.59, 0.64, 0.66],
              [0.57, null, 0.63],
            ],
            uncertainty: [
              [0.052, 0.056, 0.059],
              [0.064, null, 0.055],
            ],
            local_resolution_map_m: [
              [20, 10, 20],
              [20, 20, 10],
            ],
          },
        ],
      },
    ],
    cross_layer_intelligence: {
      cross_layer_agreement: "consistent",
      layers_refined: {
        layer3_water: { et0: 4.8, refined_water_stress_prob: 0.62 },
      },
      ranked_stress_mechanisms: [
        { mechanism: "water_deficit", weight: 0.68, verification_status: "model_hypothesis" },
        { mechanism: "salinity_accumulation", weight: 0.21, verification_status: "measured_soil_ec" },
      ],
      next_best_observation: {
        observation_type: "root_zone_soil_moisture_probe",
        voi_score: 0.84,
        rationale: "Disambiguates root-zone depletion from surface drying.",
      },
    },
    continuous_prospective_qualification: {
      qualification_passed: false,
      qualification_status: "HOLD_INSUFFICIENT_INDEPENDENT_CYCLES",
      verified_score_count: 2,
      effective_independent_cycle_count: 1,
      mse_skill_vs_frozen_persistence: 0.11,
      spatial_verified_score_count: 2,
      block_reasons: ["insufficient_independent_cycles:1<12"],
    },
  };

  // 1. State spatial map coverage & variable local resolution
  const stateMap = summarizeSpatialCoverageAndUncertainty(payload, "vigor", null, false);
  assert.equal(stateMap.mode, "current_state_map");
  assert.equal(stateMap.hasRasterGrid, true);
  assert.equal(stateMap.validCellCount, 5);
  assert.equal(stateMap.totalCellCount, 6);
  assert.equal(stateMap.coveragePct, 83);
  assert.equal(stateMap.localResolution.isSpatiallyVarying, true);
  assert.equal(stateMap.localResolution.minM, 10);
  assert.equal(stateMap.localResolution.maxM, 20);
  assert.equal(stateMap.previewCells.length, 2);

  // 2. Forecast spatial map (+7d) with inflated uncertainty
  const fcMap = summarizeSpatialCoverageAndUncertainty(payload, "vigor", 7, false);
  assert.equal(fcMap.mode, "forecast_map");
  assert.equal(fcMap.horizonDays, 7);
  assert.equal(fcMap.hasRasterGrid, true);
  assert.ok(fcMap.sigmaMean > stateMap.sigmaMean, "forecast sigma must exceed current state sigma");

  // 3. Physical agronomic explanations
  const diag = buildPhysicalDiagnosticExplanations(payload, "vigor");
  assert.ok(diag);
  assert.match(diag.headline, /water-limitation probability \(62%\)/i);
  assert.equal(diag.explanations.length, 4);
  assert.match(diag.explanations[0].summary, /LOAM soil/);
  assert.match(diag.explanations[1].summary, /10–20m/);
  assert.match(diag.explanations[2].summary, /measured/);
  assert.match(diag.explanations[3].summary, /root zone soil moisture probe/i);

  // 4. Summary view continuous qualification & forecast map horizons
  const wm = summarizeWorldModelV1View(payload);
  assert.equal(wm.availableForecastMapHorizons.length, 1);
  assert.equal(wm.availableForecastMapHorizons[0].hasSpatialSurfaces, true);
  assert.equal(wm.continuousQualification?.status, "HOLD_INSUFFICIENT_INDEPENDENT_CYCLES");
  assert.equal(wm.continuousQualification?.spatialVerifiedCount, 2);

  // 5. Incremental worldline update detection
  const noDiff = detectIncrementalWorldlineUpdate(
    { archive_state_version: "wl=203:ev_203|wm=v3.1", assimilated_observation_count: 203, prospective_scored_count: 0 },
    { archive_state_version: "wl=203:ev_203|wm=v3.1", assimilated_observation_count: 203, prospective_scored_count: 0 },
  );
  assert.equal(noDiff.changed, false);

  const incDiff = detectIncrementalWorldlineUpdate(
    { archive_state_version: "wl=203:ev_203|wm=v3.1", assimilated_observation_count: 203, prospective_scored_count: 0 },
    { archive_state_version: "wl=204:ev_204|wm=v3.1", assimilated_observation_count: 204, prospective_scored_count: 2 },
  );
  assert.equal(incDiff.changed, true);
  assert.equal(incDiff.newObservationsDelta, 1);
  assert.equal(incDiff.newScoredForecastsDelta, 2);
  assert.match(incDiff.summaryMessage || "", /\+1 new qualified observation assimilated/);
  assert.match(incDiff.summaryMessage || "", /\+2 prospective forecasts scored/);

  // 6. UI component wiring contracts
  const panelSrc = readFileSync("src/components/farm/workspace/HistoricalIntelligencePanel.tsx", "utf8");
  const shellSrc = readFileSync("src/components/farm/workspace/PlotWorkspaceShell.tsx", "utf8");
  assert.match(panelSrc, /data-testid="hist-playback-bar"/);
  assert.match(panelSrc, /data-testid="hist-knowledge-cutoff-input"/);
  assert.match(panelSrc, /data-testid="hist-physical-diagnostics"/);
  assert.match(panelSrc, /data-testid="hist-spatial-coverage-card"/);
  assert.match(panelSrc, /data-testid="hist-forecast-map-controls"/);
  assert.match(panelSrc, /data-testid="hist-engineering-diagnostics"/);
  assert.match(panelSrc, /data-testid="hist-grid-lineage"/);
  assert.match(panelSrc, /data-testid="hist-intervention-intelligence"/);
  assert.match(panelSrc, /data-testid="hist-controlled-learning"/);
  assert.match(shellSrc, /detectIncrementalWorldlineUpdate/);
  assert.match(shellSrc, /spatial_forecast_surfaces/);

  // 7. V4 geographical grid lineage, intervention intelligence, controlled learning & independent qualification fields
  const v4View = summarizeWorldModelV1View({
    geographical_grid_lineage: {
      crs: "EPSG:4326",
      extent: [2.655, 36.507, 2.660, 36.511],
      resolution_m: 10,
      cell_footprint_area_m2: 100,
      grid_identity_hash: "sha256:grid1234567890",
      geometry_hash: "sha256:geom123",
    },
    intervention_intelligence: {
      evaluated_interventions: [{ event_id: "irr_1", event_type: "irrigation", hypothesis_verdict: "confounded_ambiguous", epistemic_classification: "confirmed" }],
      detected_anomalies: [{ event_type: "rapid_vigor_drop", epistemic_classification: "inferred" }],
      summary_counts: {
        structured_event_lifecycles_count: 2,
        by_epistemic_classification: { detected: 0, inferred: 1, consistent: 0, confirmed: 1, causally_validated: 0 },
      },
    },
    controlled_learning: {
      status: "CANDIDATE_SHADOW_ONLY",
      execution_mode: "FULL_COUPLED_13STATE_ENKF_KNKF_BMA_REPLAY",
      kalman_replay_diagnostics: { is_full_spatial_ensemble_replay: true },
      parameters_updated: false,
      production_promotion_blocked: true,
      eligible_sample_count: 18,
      candidate_parameters: { q_scale: 1.1, r_scale: 1.05, knkf_blend_weight: 0.12 },
      dataset_manifest_hash: "a".repeat(64),
      rollback_parameters: { q_scale: 1.0 },
    },
    continuous_prospective_qualification: {
      qualification_passed: false,
      qualification_status: "HOLD_INSUFFICIENT_INDEPENDENT_CYCLES",
      qualification_scope: "historical_as_of_cutoff",
      knowledge_cutoff_K: "2026-08-15T23:59:59+00:00",
      crop_confirmed_at: "2026-08-10T12:00:00+00:00",
      unique_observation_event_count: 3,
      effective_independent_observation_count: 2,
      distinct_seasons_evaluated: 1,
      distinct_verified_crop_seasons_evaluated: 1,
      distinct_plots_evaluated: 1,
    },
  });
  assert.equal(v4View.geographicalGridLineage?.crs, "EPSG:4326");
  assert.equal(v4View.geographicalGridLineage?.cellFootprintAreaM2, 100);
  assert.equal(v4View.interventionIntelligence?.evaluatedCount, 1);
  assert.equal(v4View.interventionIntelligence?.anomalyCount, 1);
  assert.equal(v4View.interventionIntelligence?.structuredEventLifecyclesCount, 2);
  assert.equal(v4View.interventionIntelligence?.byEpistemicClassification?.confirmed, 1);
  assert.equal(v4View.controlledLearning?.status, "CANDIDATE_SHADOW_ONLY");
  assert.equal(v4View.controlledLearning?.executionMode, "FULL_COUPLED_13STATE_ENKF_KNKF_BMA_REPLAY");
  assert.equal(v4View.controlledLearning?.isFullSpatialEnsembleReplay, true);
  assert.equal(v4View.controlledLearning?.knkfBlendWeight, 0.12);
  assert.equal(v4View.controlledLearning?.productionPromotionBlocked, true);
  assert.equal(v4View.controlledLearning?.rollbackAvailable, true);
  assert.equal(v4View.continuousQualification?.knowledgeCutoffK, "2026-08-15T23:59:59+00:00");
  assert.equal(v4View.continuousQualification?.cropConfirmedAt, "2026-08-10T12:00:00+00:00");
  assert.equal(v4View.continuousQualification?.effectiveIndependentObservations, 2);
  assert.equal(v4View.continuousQualification?.distinctSeasonsEvaluated, 1);
  assert.equal(v4View.continuousQualification?.distinctVerifiedCropSeasonsEvaluated, 1);
});

/**
 * Pure epistemic badge, operational spatial intelligence, physical diagnostic
 * explanation, and incremental worldline update helpers for ASMAE World Model UI.
 */

const STATE_KEY_TO_SURFACE_TYPE = {
  vigor: "ASMAE_VIGOR",
  lai: "ASMAE_LAI",
  chlorophyll: "ASMAE_CHLOROPHYLL",
  canopy_water: "ASMAE_CANOPY_WATER",
  root_zone_water: "ASMAE_ROOT_ZONE_WATER",
  surface_wetness_event: "ASMAE_SURFACE_WETNESS_EVENT",
  structure: "ASMAE_STRUCTURE",
  bare_soil_fraction: "ASMAE_BARE_SOIL_FRACTION",
  salinity_stress: "ASMAE_SALINITY_STRESS",
  thermal_stress: "ASMAE_THERMAL_STRESS",
  biotic_confounder_risk: "ASMAE_BIOTIC_CONFOUNDER_RISK",
  phenology_progress: "ASMAE_PHENOLOGY_PROGRESS",
  stress_memory: "ASMAE_STRESS_MEMORY",
};

function finiteNum(val) {
  return typeof val === "number" && Number.isFinite(val) ? val : null;
}

export function summarizeWorldModelV1View(payload) {
  const dom = payload?.domain_identity || null;
  const cropAsOf = payload?.crop_context_as_of || null;
  const timeline = Array.isArray(payload?.crop_identity_timeline) ? payload.crop_identity_timeline : [];
  const exploratory36_90 =
    payload?.retrovalidation_summary?.exploratory_by_horizon?.exploratory_36_90d ||
    payload?.exploratory_by_horizon?.exploratory_36_90d ||
    null;
  const failureDiag =
    payload?.retrovalidation_summary?.scientific_failure_diagnosis ||
    payload?.scientific_failure_diagnosis ||
    null;

  const cropVerified = Boolean(dom?.crop_identity_verified);
  const tenantVerified = Boolean(dom?.tenant_identity_verified);
  const tenantFreshDbVerified = Boolean(dom?.tenant_identity_fresh_db_verified);
  const tenantAuthorityTier = dom?.tenant_authority_tier || null;
  const syntheticRejected = Boolean(dom?.synthetic_label_rejected);
  const cropDeclarationAuthority =
    dom?.crop_declaration_authority || cropAsOf?.crop_declaration_authority || null;
  const tenantOwnershipSource = dom?.tenant_ownership_source || dom?.tenant_resolution_source || null;

  const cropBadgeLabel = dom
    ? cropVerified
      ? `Verified CropCycle: ${dom.resolved_crop_code || "unknown"}`
      : cropDeclarationAuthority === "REGISTRY_DECLARED"
        ? `Registry Declared (${dom.resolved_crop_code || "unconfirmed"} · Unconfirmed)`
        : "Unverified Crop (EO Group Posterior Only)"
    : null;

  const tenantLabel = dom
    ? tenantAuthorityTier === "CACHED_REGISTRY_IDENTITY_ONLY"
      ? "Cached Registry (Non-Live Cache)"
      : tenantVerified
        ? tenantFreshDbVerified
          ? "Verified (Live DB)"
          : "Verified"
        : dom.is_isolated_dev_fixture === false
          ? "Unverified Tenant Partition"
          : "Isolated Dev Fixture"
    : null;
  const latestSeason = timeline.length > 0 ? timeline[timeline.length - 1] : null;
  const latestEoGroup = latestSeason?.top_group || cropAsOf?.crop_group_posterior ? latestSeason?.top_group || "unknown" : null;
  const physicalRegime = cropAsOf?.physical_regime || null;

  const contQual = payload?.continuous_prospective_qualification || payload?.prospective_qualification || null;
  const rawForecasts = Array.isArray(payload?.causal_forecasts) ? payload.causal_forecasts : [];
  const availableForecastMapHorizons = rawForecasts.map((fc) => {
    const surfs = Array.isArray(fc?.spatial_forecast_surfaces) ? fc.spatial_forecast_surfaces : [];
    const ndvi = fc?.predicted_channels?.ndvi || null;
    const ndmi = fc?.predicted_channels?.ndmi || null;
    return {
      horizonDays: Number(fc?.horizon_days || 0),
      targetValidTime: fc?.target_valid_time ? String(fc.target_valid_time) : null,
      hasSpatialSurfaces: surfs.length > 0,
      surfaceCount: surfs.length,
      ndviMean: finiteNum(ndvi?.mean),
      ndviSigma: finiteNum(ndvi?.sigma),
      ndmiMean: finiteNum(ndmi?.mean),
      ndmiSigma: finiteNum(ndmi?.sigma),
    };
  });

  return {
    cropVerified,
    tenantVerified,
    tenantFreshDbVerified,
    tenantAuthorityTier,
    syntheticRejected,
    cropBadgeLabel,
    cropDeclarationAuthority,
    tenantLabel,
    tenantOwnershipSource,
    asOfCropLabel: cropAsOf ? (cropAsOf.crop_identity_verified ? cropAsOf.crop || "unknown" : "unknown / EO mixture") : null,
    physicalRegime,
    preKnownCycleUnknown: physicalRegime === "PRE_KNOWN_CYCLE_UNKNOWN",
    unknownMassPct: typeof cropAsOf?.unknown_probability === "number" ? Math.round(cropAsOf.unknown_probability * 100) : null,
    latestEoGroup,
    withheldReprocessedAfterK:
      typeof payload?.withheld_reprocessed_after_k_count === "number"
        ? payload.withheld_reprocessed_after_k_count
        : 0,
    cropChronologyHash: payload?.crop_chronology_hash || null,
    weatherLineageHash: payload?.weather_lineage_hash || null,
    observationLineageHash: payload?.observation_lineage_hash || null,
    inputManifestHash: payload?.input_manifest_hash || null,
    crossLayerPriorVersion: payload?.cross_layer_prior_version || null,
    prospectiveLedgerStatus: payload?.prospective_forecast_ledger?.status || null,
    prospectiveLedgerIssuances: Number(payload?.prospective_forecast_ledger?.issuance_count || 0),
    prospectiveLedgerScored: Number(payload?.prospective_forecast_ledger?.scored_forecast_count || 0),
    prospectiveLedgerVerifiedScores: Number(payload?.prospective_forecast_ledger?.worldline_verified_score_count || 0),
    prospectiveLedgerExpiredUnobserved: Number(payload?.prospective_forecast_ledger?.expired_unobserved_count || 0),
    prospectiveLedgerEffectiveCycles: Number(
      payload?.prospective_forecast_ledger?.worldline_verified_prospective_metrics?.effective_sample_count || 0
    ),
    prospectiveLedgerScopeMode: payload?.prospective_forecast_ledger?.scope_partition_mode || null,
    prospectiveLedgerSqliteVerified: Boolean(payload?.prospective_forecast_ledger?.sqlite_verified),
    prospectiveLedgerWindowCounts: payload?.prospective_forecast_ledger?.window_status_counts || null,
    continuousQualification: contQual
      ? {
          passed: Boolean(contQual.qualification_passed),
          status: contQual.qualification_status || null,
          qualificationScope: contQual.qualification_scope || null,
          knowledgeCutoffK: contQual.knowledge_cutoff_K ? String(contQual.knowledge_cutoff_K) : null,
          cropConfirmedAt: contQual.crop_confirmed_at ? String(contQual.crop_confirmed_at) : null,
          verifiedScoreCount: Number(contQual.verified_score_count || 0),
          effectiveCycles: Number(contQual.effective_independent_cycle_count || 0),
          uniqueObservationEvents: Number(contQual.unique_observation_event_count || 0),
          effectiveIndependentObservations: Number(contQual.effective_independent_observation_count || 0),
          distinctSeasonsEvaluated: Number(contQual.distinct_seasons_evaluated || 0),
          distinctVerifiedCropSeasonsEvaluated: Number(contQual.distinct_verified_crop_seasons_evaluated || 0),
          distinctPlotsEvaluated: Number(contQual.distinct_plots_evaluated || 0),
          skillVsFrozenPersistence: finiteNum(contQual.mse_skill_vs_frozen_persistence),
          spatialVerifiedCount: Number(contQual.spatial_verified_score_count || 0),
          byChannel: contQual.by_channel && typeof contQual.by_channel === "object" ? contQual.by_channel : null,
          blockReasons: Array.isArray(contQual.block_reasons) ? contQual.block_reasons : [],
        }
      : null,
    geographicalGridLineage: (() => {
      const gi =
        payload?.geographical_grid_lineage ||
        (Array.isArray(payload?.spatial_surfaces) ? payload.spatial_surfaces[0]?.grid_identity : null) ||
        null;
      if (!gi || typeof gi !== "object") return null;
      return {
        crs: gi.crs ? String(gi.crs) : null,
        extent: Array.isArray(gi.extent) ? gi.extent : null,
        resolutionM: finiteNum(gi.resolution_m),
        cellFootprintAreaM2: finiteNum(gi.cell_footprint_area_m2),
        gridIdentityHash: gi.grid_identity_hash ? String(gi.grid_identity_hash) : null,
        geometryHash: gi.geometry_hash ? String(gi.geometry_hash) : null,
      };
    })(),
    interventionIntelligence: (() => {
      const ii = payload?.intervention_intelligence || null;
      if (!ii || typeof ii !== "object") return null;
      const evaluated = Array.isArray(ii.evaluated_interventions) ? ii.evaluated_interventions : [];
      const anomalies = Array.isArray(ii.detected_anomalies) ? ii.detected_anomalies : [];
      const epTax =
        ii.summary_counts?.by_epistemic_classification &&
        typeof ii.summary_counts.by_epistemic_classification === "object"
          ? ii.summary_counts.by_epistemic_classification
          : null;
      return {
        evaluatedCount: evaluated.length,
        anomalyCount: anomalies.length,
        evaluatedInterventions: evaluated.slice(0, 6),
        detectedAnomalies: anomalies.slice(0, 4),
        structuredEventLifecyclesCount: Number(
          ii.summary_counts?.structured_event_lifecycles_count ??
            (Array.isArray(ii.structured_event_lifecycles) ? ii.structured_event_lifecycles.length : 0),
        ),
        byEpistemicClassification: epTax,
        epistemicDisclaimer: ii.epistemic_disclaimer || "Consistency is not standalone causal proof.",
      };
    })(),
    controlledLearning: (() => {
      const cl = payload?.controlled_learning || null;
      if (!cl || typeof cl !== "object") return null;
      return {
        status: cl.status ? String(cl.status) : null,
        executionMode: cl.execution_mode ? String(cl.execution_mode) : null,
        isFullSpatialEnsembleReplay: Boolean(cl.kalman_replay_diagnostics?.is_full_spatial_ensemble_replay),
        parametersUpdated: Boolean(cl.parameters_updated),
        productionPromotionBlocked: cl.production_promotion_blocked !== false,
        eligibleSampleCount: Number(cl.eligible_sample_count || 0),
        candidateCrps: finiteNum(cl.candidate_crps ?? cl.heldout_metrics?.candidate_crps),
        baselineCrps: finiteNum(cl.baseline_crps ?? cl.heldout_metrics?.baseline_crps),
        knkfBlendWeight: finiteNum(cl.candidate_parameters?.knkf_blend_weight ?? cl.effective_parameters?.knkf_blend_weight),
        datasetManifestHash: cl.dataset_manifest_hash ? String(cl.dataset_manifest_hash) : null,
        previousParameterHash: cl.previous_parameter_hash ? String(cl.previous_parameter_hash) : null,
        rollbackAvailable: Boolean(cl.rollback_parameters),
      };
    })(),
    availableForecastMapHorizons,
    causalIntegrityGates:
      typeof payload?.causal_integrity_gates === "boolean"
        ? payload.causal_integrity_gates
        : payload?.causal_integrity_gates && typeof payload.causal_integrity_gates === "object"
          ? Boolean(
              payload.causal_integrity_gates.domain_and_geometry_scoped &&
                payload.causal_integrity_gates.domain_cache_scope_verified &&
                payload.causal_integrity_gates.bitemporal_observation_version_isolation &&
                payload.causal_integrity_gates.weather_publication_lag_enforced
            )
          : null,
    causalIntegrityGateDetails:
      payload?.causal_integrity_gates && typeof payload.causal_integrity_gates === "object"
        ? payload.causal_integrity_gates
        : null,
    epistemicDoctrine: payload?.epistemic_skill_separation?.doctrine || null,
    causalInterventionStatus: payload?.epistemic_skill_separation?.causal_intervention_status || null,
    exploratory36_90d: exploratory36_90 && Number(exploratory36_90.n || 0) > 0
      ? {
          n: Number(exploratory36_90.n),
          skillVsPersistence: exploratory36_90.skill_vs_persistence ?? null,
          rmse: exploratory36_90.joint_forecast_rmse ?? null,
          exploratoryOnly: true,
        }
      : null,
    primaryFailureCause: failureDiag?.primary_cause || null,
    primaryFailureAction: Array.isArray(failureDiag?.recommended_evidence_to_unblock)
      ? failureDiag.recommended_evidence_to_unblock[0] || null
      : null,
  };
}

export function summarizeSpatialCoverageAndUncertainty(
  payload,
  activeStateKey = "vigor",
  activeForecastHorizonDays = null,
  isHistoricalActive = false,
) {
  if (!payload || !payload.available) {
    return null;
  }
  const stateKey = String(activeStateKey || "vigor");
  const surfaceType = STATE_KEY_TO_SURFACE_TYPE[stateKey] || `ASMAE_${stateKey.toUpperCase()}`;

  let surface = null;
  let mode = isHistoricalActive ? "historical_state_map" : "current_state_map";
  let targetValidTime = payload.valid_time_T || payload.as_of_date || null;

  if (typeof activeForecastHorizonDays === "number" && activeForecastHorizonDays > 0) {
    mode = "forecast_map";
    const fc = (Array.isArray(payload.causal_forecasts) ? payload.causal_forecasts : []).find(
      (item) => Number(item?.horizon_days) === activeForecastHorizonDays,
    );
    targetValidTime = fc?.target_valid_time || targetValidTime;
    const fcSurfaces = Array.isArray(fc?.spatial_forecast_surfaces) ? fc.spatial_forecast_surfaces : [];
    surface =
      fcSurfaces.find(
        (s) => s?.surface_type === surfaceType || s?.state_key === stateKey || s?.type === surfaceType,
      ) || fcSurfaces[0] || null;
  } else {
    const stateSurfaces = Array.isArray(payload.spatial_surfaces) ? payload.spatial_surfaces : [];
    surface =
      stateSurfaces.find(
        (s) => s?.surface_type === surfaceType || s?.state_key === stateKey || s?.type === surfaceType,
      ) || null;
  }

  const resSummary = payload.resolution_summary_by_state?.[surfaceType] || null;
  const effRes =
    finiteNum(surface?.effective_resolution_m) ??
    finiteNum(payload.effective_resolution_by_state?.[surfaceType]) ??
    finiteNum(payload.canonical_grid?.resolution_m);

  const rawValues = Array.isArray(surface?.values) ? surface.values : null;
  const rawUnc = Array.isArray(surface?.uncertainty) ? surface.uncertainty : null;
  const rawLocalRes = Array.isArray(surface?.local_resolution_map_m) ? surface.local_resolution_map_m : null;

  let rows = 0;
  let cols = 0;
  let validCellCount = 0;
  let totalCellCount = 0;
  let vSum = 0;
  let vMin = Infinity;
  let vMax = -Infinity;
  let sSum = 0;
  let sCount = 0;
  let sMax = -Infinity;
  let rMin = Infinity;
  let rMax = -Infinity;

  if (rawValues && rawValues.length > 0 && Array.isArray(rawValues[0])) {
    rows = rawValues.length;
    cols = rawValues[0].length;
    totalCellCount = rows * cols;
    for (let r = 0; r < rows; r += 1) {
      const rowArr = rawValues[r] || [];
      for (let c = 0; c < cols; c += 1) {
        const v = finiteNum(rowArr[c]);
        if (v !== null) {
          validCellCount += 1;
          vSum += v;
          if (v < vMin) vMin = v;
          if (v > vMax) vMax = v;
        }
        const sg = finiteNum(rawUnc?.[r]?.[c]);
        if (sg !== null) {
          sSum += sg;
          sCount += 1;
          if (sg > sMax) sMax = sg;
        }
        const lr = finiteNum(rawLocalRes?.[r]?.[c]);
        if (lr !== null) {
          if (lr < rMin) rMin = lr;
          if (lr > rMax) rMax = lr;
        }
      }
    }
  }

  const hasRasterGrid = validCellCount > 0;
  const coveragePct = totalCellCount > 0 ? Math.round((validCellCount / totalCellCount) * 100) : 0;
  const valueMean = hasRasterGrid
    ? Number((vSum / validCellCount).toFixed(4))
    : finiteNum(payload.state_means?.[stateKey]);
  const sigmaMean = sCount > 0
    ? Number((sSum / sCount).toFixed(4))
    : finiteNum(payload.state_stds?.[stateKey]);

  // Build compact interactive preview grid (up to 8x8 strided cells)
  const previewCells = [];
  if (hasRasterGrid && rows > 0 && cols > 0) {
    const maxDim = 8;
    const rStep = Math.max(1, Math.ceil(rows / maxDim));
    const cStep = Math.max(1, Math.ceil(cols / maxDim));
    const vSpan = vMax > vMin ? vMax - vMin : 1e-6;
    const sSpan = sMax > 0 ? sMax : 1e-6;
    for (let r = 0; r < rows; r += rStep) {
      const pRow = [];
      for (let c = 0; c < cols; c += cStep) {
        const v = finiteNum(rawValues[r]?.[c]);
        const sg = finiteNum(rawUnc?.[r]?.[c]);
        const lr = finiteNum(rawLocalRes?.[r]?.[c]) ?? effRes;
        pRow.push({
          row: r,
          col: c,
          value: v !== null ? Number(v.toFixed(4)) : null,
          sigma: sg !== null ? Number(sg.toFixed(4)) : null,
          localResM: lr !== null ? Number(lr.toFixed(1)) : null,
          normalizedValue: v !== null ? Math.max(0, Math.min(1, (v - vMin) / vSpan)) : null,
          normalizedSigma: sg !== null ? Math.max(0, Math.min(1, sg / sSpan)) : null,
        });
      }
      previewCells.push(pRow);
    }
  }

  const minM = finiteNum(resSummary?.min_m) ?? (Number.isFinite(rMin) ? rMin : effRes);
  const maxM = finiteNum(resSummary?.max_m) ?? (Number.isFinite(rMax) ? rMax : effRes);
  const medianM = finiteNum(resSummary?.median_m) ?? effRes;
  const isSpatiallyVarying =
    Boolean(resSummary?.is_spatially_varying) ||
    (minM !== null && maxM !== null && Math.abs(maxM - minM) >= 1.0);

  const suppressedReason = payload.suppressed_spatial_states?.[stateKey]?.reason || null;

  return {
    mode,
    stateKey,
    surfaceType,
    horizonDays: typeof activeForecastHorizonDays === "number" ? activeForecastHorizonDays : null,
    targetValidTime,
    hasRasterGrid,
    rows,
    cols,
    validCellCount,
    totalCellCount,
    coveragePct,
    assimilatedObservationCount: Number(payload.assimilated_observation_count || 0),
    daysSinceLastObservation: finiteNum(payload.days_since_last_observation),
    valueMean,
    valueMin: Number.isFinite(vMin) ? Number(vMin.toFixed(4)) : null,
    valueMax: Number.isFinite(vMax) ? Number(vMax.toFixed(4)) : null,
    sigmaMean,
    sigmaMax: Number.isFinite(sMax) ? Number(sMax.toFixed(4)) : null,
    localResolution: {
      effectiveM: effRes,
      minM,
      medianM,
      maxM,
      isSpatiallyVarying,
      edgeDegradedPixels: Number(resSummary?.edge_degraded_pixels || 0),
      lowSupportPixels: Number(resSummary?.low_support_pixels || 0),
      highDispersionPixels: Number(resSummary?.high_dispersion_pixels || 0),
    },
    suppressedReason,
    previewCells,
  };
}

export function buildPhysicalDiagnosticExplanations(payload, activeStateKey = "vigor") {
  if (!payload || !payload.available) {
    return null;
  }
  const means = payload.state_means || {};
  const stds = payload.state_stds || {};
  const cl = payload.cross_layer_intelligence || {};
  const refined = cl.layers_refined || {};
  const dom = payload.domain_identity || {};
  const voi = cl.next_best_observation || null;

  const rzw = finiteNum(means.root_zone_water);
  const rzwStd = finiteNum(stds.root_zone_water);
  const cw = finiteNum(means.canopy_water);
  const vigor = finiteNum(means.vigor);
  const lai = finiteNum(means.lai);
  const et0 = finiteNum(refined.layer3_water?.et0);
  const waterStressProb = finiteNum(refined.layer3_water?.refined_water_stress_prob);
  const daysSinceObs = finiteNum(payload.days_since_last_observation);
  const obsCount = Number(payload.assimilated_observation_count || 0);

  let headline = "Causal canopy and root-zone state reconstructed from qualified S1/S2 observations";
  if (waterStressProb !== null && waterStressProb >= 0.55) {
    headline = `Elevated water-limitation probability (${Math.round(waterStressProb * 100)}%) · Verify root-zone moisture before irrigating`;
  } else if (rzw !== null && vigor !== null) {
    headline = `Canopy vigor ${vigor.toFixed(2)} · Root-zone water ${rzw.toFixed(2)}${rzwStd !== null ? ` ± ${rzwStd.toFixed(2)}` : ""} m³/m³`;
  }

  const explanations = [];

  // 1. Hydrology & Canopy Coupling
  const hydroParts = [];
  if (rzw !== null) {
    hydroParts.push(
      `Root-zone water ${rzw.toFixed(3)}${rzwStd !== null ? ` ± ${rzwStd.toFixed(3)}` : ""} m³/m³ (${dom.soil_texture ? `${dom.soil_texture} soil` : "unverified soil texture"})`,
    );
  }
  if (cw !== null || vigor !== null) {
    hydroParts.push(
      `canopy water ${cw !== null ? cw.toFixed(2) : "—"} vs vigor ${vigor !== null ? vigor.toFixed(2) : "—"}${lai !== null ? ` (LAI ${lai.toFixed(2)})` : ""}`,
    );
  }
  if (et0 !== null || waterStressProb !== null) {
    hydroParts.push(
      `atmospheric demand ET0 ${et0 !== null ? `${et0} mm/d` : "—"}${waterStressProb !== null ? `, L3 water-stress risk ${Math.round(waterStressProb * 100)}%` : ""}`,
    );
  }
  if (hydroParts.length > 0) {
    explanations.push({
      domain: "Hydrology & Canopy",
      tone: waterStressProb !== null && waterStressProb >= 0.55 ? "warning" : "neutral",
      summary: hydroParts.join(" · "),
      evidenceBasis: "EnKF S1/S2 + causal ERA5 forcing",
    });
  }

  // 2. Spatial Support & Observation Coverage
  const varStates = Object.values(payload.resolution_summary_by_state || {});
  const minRes = varStates.length > 0 ? Math.min(...varStates.map((s) => finiteNum(s?.min_m) ?? 999)) : null;
  const maxRes = varStates.length > 0 ? Math.max(...varStates.map((s) => finiteNum(s?.max_m) ?? 0)) : null;
  const suppressedCount = Object.keys(payload.suppressed_spatial_states || {}).length;
  explanations.push({
    domain: "Observation Coverage & Support",
    tone: daysSinceObs !== null && daysSinceObs > 10 ? "warning" : "good",
    summary: `${obsCount} qualified S1/S2 passes assimilated${daysSinceObs !== null ? ` (latest ${daysSinceObs}d ago)` : ""}${
      minRes !== null && maxRes !== null && minRes < 999 && maxRes > 0
        ? ` · Adaptive cell support ${minRes}–${maxRes}m across interior vs parcel boundary`
        : ""
    }${suppressedCount > 0 ? ` · ${suppressedCount} unobservable states (e.g. thermal without TIR) honestly withheld` : ""}.`,
    evidenceBasis: `State lens: ${activeStateKey.replaceAll("_", " ")}`,
  });

  // 3. Competing Stress Mechanisms (Hypothesis vs Measured)
  const ranked = Array.isArray(cl.ranked_stress_mechanisms) ? cl.ranked_stress_mechanisms : [];
  if (ranked.length > 0) {
    const topItems = ranked
      .slice(0, 3)
      .map(
        (m) =>
          `${String(m.mechanism || "").replaceAll("_", " ")} (${Math.round(Number(m.weight || 0) * 100)}% · ${
            m.verification_status === "measured_soil_ec" ? "measured" : "model hypothesis"
          })`,
      )
      .join(", ");
    explanations.push({
      domain: "Stress Attribution",
      tone: "neutral",
      summary: `Competing mechanisms: ${topItems}. Consistency with satellite anomalies is not standalone causal proof.`,
      evidenceBasis: cl.cross_layer_agreement ? `L2–8 ${cl.cross_layer_agreement}` : "L2–8 coupling",
    });
  }

  // 4. Field Verification Guidance
  if (voi?.observation_type) {
    explanations.push({
      domain: "Next Field Observation",
      tone: "action",
      summary: `Collect ${String(voi.observation_type).replaceAll("_", " ")}${voi.rationale ? ` — ${voi.rationale}` : ""}`,
      evidenceBasis: `VoI score ${voi.voi_score ?? "—"}`,
    });
  }

  return {
    headline,
    explanations,
  };
}

export function detectIncrementalWorldlineUpdate(prevHead, nextHead) {
  if (!prevHead || !nextHead) {
    return {
      changed: false,
      newObservationsDelta: 0,
      newScoredForecastsDelta: 0,
      summaryMessage: null,
    };
  }
  const prevVer = String(prevHead.archive_state_version || "");
  const nextVer = String(nextHead.archive_state_version || "");
  if (!prevVer || !nextVer || prevVer === nextVer) {
    return {
      changed: false,
      newObservationsDelta: 0,
      newScoredForecastsDelta: 0,
      summaryMessage: null,
    };
  }
  const prevObs = Number(prevHead.assimilated_observation_count ?? prevHead.observation_count ?? 0);
  const nextObs = Number(nextHead.assimilated_observation_count ?? nextHead.observation_count ?? 0);
  const prevScored = Number(
    prevHead.prospective_scored_count ?? prevHead.prospective_forecast_ledger?.scored_forecast_count ?? 0,
  );
  const nextScored = Number(
    nextHead.prospective_scored_count ?? nextHead.prospective_forecast_ledger?.scored_forecast_count ?? 0,
  );
  const obsDelta = Math.max(0, nextObs - prevObs);
  const scoredDelta = Math.max(0, nextScored - prevScored);
  const parts = [];
  if (obsDelta > 0) {
    parts.push(`+${obsDelta} new qualified observation${obsDelta > 1 ? "s" : ""} assimilated`);
  } else {
    parts.push("Worldline state updated");
  }
  if (scoredDelta > 0) {
    parts.push(`+${scoredDelta} prospective forecast${scoredDelta > 1 ? "s" : ""} scored`);
  }
  return {
    changed: true,
    newObservationsDelta: obsDelta,
    newScoredForecastsDelta: scoredDelta,
    summaryMessage: parts.join(" · "),
  };
}

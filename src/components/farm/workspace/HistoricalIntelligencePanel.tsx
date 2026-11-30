"use client";

import React, { useEffect, useMemo, useState } from "react";
import { stepHistoricalPlaybackDate } from "@/lib/agribrain/historical-display-identity.mjs";
import {
  buildPhysicalDiagnosticExplanations,
  summarizeSpatialCoverageAndUncertainty,
  summarizeWorldModelV1View,
  type SpatialPreviewCell,
} from "@/lib/agribrain/historical-world-model-view.mjs";

export interface HistoricalIntelligencePayload {
  available: boolean;
  reason?: string | null;
  plot_id: string;
  tenant_id: string;
  geometry_hash: string;
  as_of_date: string;
  valid_time_T: string;
  knowledge_cutoff_K?: string | null;
  publication_authority: string;
  claims_numerical_authority: boolean;
  worldline_authority: string;
  qualification?: {
    passed?: boolean;
    block_reasons?: string[];
  };
  available_dates: string[];
  assimilated_observation_count: number;
  last_observation_time?: string | null;
  days_since_last_observation?: number | null;
  state_means: Record<string, number>;
  state_stds: Record<string, number>;
  state_support_ledger: Record<
    string,
    {
      state?: string;
      accepted_update_count?: number;
      support_status?: string;
      spatial_support?: string;
      block_reasons?: string[];
    }
  >;
  canonical_grid?: {
    crs?: string;
    height?: number;
    width?: number;
    bounds?: number[];
    resolution_m?: number;
  } | null;
  has_spatial_observations: boolean;
  spatial_estimation_mode?: string;
  effective_resolution_by_state?: Record<string, number | null>;
  resolution_summary_by_state?: Record<
    string,
    {
      base_m?: number;
      min_m?: number;
      median_m?: number;
      max_m?: number;
      is_spatially_varying?: boolean;
      edge_degraded_pixels?: number;
      low_support_pixels?: number;
      high_dispersion_pixels?: number;
    }
  >;
  weather_provenance_summary?: {
    total_days?: number;
    source_roles?: string[];
    reanalysis_backfill_days?: number;
    max_reanalysis_lag_days?: number;
    weather_availability_note?: string;
  };
  suppressed_spatial_states?: Record<string, { spatial_support?: string; reason?: string | null }>;
  temporal_query_scope?: {
    mode?: string;
    valid_time_T?: string;
    knowledge_cutoff_K?: string;
    has_explicit_knowledge_cutoff?: boolean;
    is_full_tail_epoch?: boolean;
    contains_post_cutoff_data?: boolean;
    ablation_scope?: string;
  };
  archive_state_version?: string;
  spatial_surfaces: any[];
  cross_layer_pre_priors?: Record<string, any>;
  cross_layer_intelligence?: {
    contract_version?: string;
    observation_role?: string;
    eligible_for_asmae_assimilation?: boolean;
    layer8_constraints_only?: boolean;
    cross_layer_agreement?: string;
    contradictions?: Array<{
      layer?: string;
      code?: string;
      severity?: string;
      description?: string;
    }>;
    trust_monitor?: Record<string, any>;
    competing_attribution?: {
      hypotheses?: Record<string, number>;
      dominant_hypothesis?: string;
      ambiguity_score?: number;
      attribution_uncertainty_note?: string;
      ranked_mechanisms?: Array<{
        mechanism: string;
        weight: number;
        evidence_basis?: string;
        verification_status?: string;
      }>;
    };
    ranked_stress_mechanisms?: Array<{
      mechanism: string;
      weight: number;
      evidence_basis?: string;
      verification_status?: string;
    }>;
    next_best_observation?: {
      observation_type?: string;
      voi_score?: number;
      reduces_uncertainty_for?: string[];
      rationale?: string;
    };
    value_of_information_ranking?: Array<{
      observation_type: string;
      voi_score: number;
      rationale: string;
    }>;
    layers_refined?: Record<string, any>;
    engines_executed?: string[];
  };
  causal_forecasts?: Array<{
    horizon_days: number;
    target_valid_time: string;
    predicted_states?: Record<string, number>;
    predicted_state_stds?: Record<string, number>;
    spatial_forecast_surfaces?: any[];
    predicted_channels?: Record<
      string,
      {
        mean?: number;
        raw_mean?: number;
        sigma?: number;
        y_pers?: number | null;
        y_clim?: number | null;
      }
    >;
  }>;
  event_memory?: {
    events?: Array<{
      event_id: string;
      event_category: string;
      epistemic_class: string;
      hypothesis_status: string;
      start_time: string;
      severity?: number;
      competing_explanations?: Record<string, number>;
      outcome_measurement?: {
        status?: string;
        consistency_is_not_proof?: boolean;
        independent_observation_outcome?: Record<string, any>;
        model_state_inferred_outcome?: Record<string, any>;
      };
    }>;
    total_events_to_date?: number;
    meteorological_forcing_count?: number;
    confirmed_agronomic_count?: number;
    hypothesis_count?: number;
  };
  retrovalidation_summary?: {
    raw_uncalibrated_summary?: Record<string, any>;
    summary?: Record<string, any>;
    by_channel?: Record<string, Record<string, any>>;
    multi_horizon?: Record<string, any>;
    bma?: Record<string, any>;
    qualification?: Record<string, any>;
  };
  cross_layer_ablation?: {
    cross_layer_rmse?: number | null;
    s1_s2_only_rmse?: number | null;
    delta_rmse_cross_minus_s1s2?: number | null;
    skill_gain_vs_s1_s2_only?: number | null;
    cross_layer_crps?: number | null;
    s1_s2_only_crps?: number | null;
  };
  manifest_reconciliation?: {
    raw_discovered_records?: number;
    admitted_unique_count?: number;
    quarantined_duplicate_count?: number;
    reconciliation_note?: string;
  };
  world_model_contract_version?: string;
  crop_chronology_hash?: string | null;
  weather_lineage_hash?: string | null;
  observation_lineage_hash?: string | null;
  input_manifest_hash?: string | null;
  cross_layer_prior_version?: string | null;
  withheld_reprocessed_after_k_count?: number;
  domain_identity?: {
    resolved_crop_code?: string;
    crop_identity_verified?: boolean;
    crop_declaration_authority?: string | null;
    tenant_identity_verified?: boolean;
    tenant_identity_fresh_db_verified?: boolean;
    tenant_authority_tier?: string | null;
    tenant_ownership_source?: string | null;
    is_isolated_dev_fixture?: boolean;
    synthetic_label_rejected?: boolean;
    crop_resolution_source?: string;
    soil_texture?: string;
    identity_block_reasons?: string[];
  } | null;
  prospective_forecast_ledger?: {
    status?: string | null;
    scope_partition_mode?: string | null;
    sqlite_verified?: boolean;
    issuance_count?: number;
    pending_issuance_count?: number;
    scored_forecast_count?: number;
    worldline_verified_score_count?: number;
    expired_unobserved_count?: number;
    window_status_counts?: Record<string, number>;
    chain_integrity_valid?: boolean;
  } | null;
  continuous_prospective_qualification?: {
    qualification_passed?: boolean;
    qualification_status?: string;
    qualification_scope?: string;
    verified_score_count?: number;
    effective_independent_cycle_count?: number;
    unique_observation_event_count?: number;
    effective_independent_observation_count?: number;
    distinct_seasons_evaluated?: number;
    distinct_plots_evaluated?: number;
    mse_skill_vs_frozen_persistence?: number | null;
    spatial_verified_score_count?: number;
    by_channel?: Record<string, any>;
    block_reasons?: string[];
  } | null;
  geographical_grid_lineage?: {
    crs?: string;
    extent?: number[];
    resolution_m?: number;
    cell_footprint_area_m2?: number;
    grid_identity_hash?: string;
    geometry_hash?: string;
  } | null;
  intervention_intelligence?: {
    contract_version?: string;
    evaluated_interventions?: Array<{
      event_id?: string;
      event_type?: string;
      event_time?: string;
      hypothesis_verdict?: string;
      causal_evidence_tier?: string;
      causal_proof_claimed?: boolean;
      consistency_is_not_proof?: boolean;
      observed_delta?: number | null;
      counterfactual_excess_delta?: number | null;
      confounders_detected?: string[];
    }>;
    detected_anomalies?: Array<{
      event_type?: string;
      event_time?: string;
      delta?: number | null;
    }>;
    epistemic_disclaimer?: string;
  } | null;
  controlled_learning?: {
    status?: string;
    parameters_updated?: boolean;
    production_promotion_blocked?: boolean;
    eligible_sample_count?: number;
    candidate_crps?: number | null;
    baseline_crps?: number | null;
    previous_parameter_hash?: string | null;
    rollback_parameters?: Record<string, any>;
  } | null;
  crop_context_as_of?: {
    crop?: string | null;
    declared_crop?: string | null;
    crop_identity_verified?: boolean;
    crop_declaration_authority?: string | null;
    physical_regime?: string | null;
    unknown_probability?: number | null;
    crop_group_posterior?: Record<string, number> | null;
    crop_lineage_id?: string | null;
  } | null;
  crop_identity_timeline?: Array<{
    season_id?: string;
    start_time?: string;
    end_time?: string;
    physical_regime?: string;
    top_group?: string;
    top_group_probability?: number;
    unknown_probability?: number;
    crop_identity_verified_as_of_tk?: boolean;
    verified_crop_code_as_of_tk?: string | null;
    species_probability_published?: boolean;
  }>;
  exploratory_by_horizon?: Record<string, Record<string, any>>;
  scientific_failure_diagnosis?: {
    primary_cause?: string | null;
    causes?: string[];
    recommended_evidence_to_unblock?: string[];
  } | null;
  causal_integrity_gates?: Record<string, boolean>;
}

const PRESET_DATES = [
  { id: "2018", date: "2018-07-15", label: "2018-07" },
  { id: "2021", date: "2021-04-15", label: "2021-04" },
  { id: "2026", date: "2026-09-01", label: "2026-09" },
] as const;

const EPISTEMIC_BADGES: Record<string, { label: string; color: string; bg: string }> = {
  meteorological_forcing_reanalysis: {
    label: "METEOROLOGICAL FORCING",
    color: "#38bdf8",
    bg: "rgba(56, 189, 248, 0.14)",
  },
  agronomic_event_confirmed: {
    label: "CONFIRMED AGRONOMIC",
    color: "#34d399",
    bg: "rgba(52, 211, 153, 0.14)",
  },
  model_hypothesis: {
    label: "MODEL HYPOTHESIS",
    color: "#f59e0b",
    bg: "rgba(245, 158, 11, 0.14)",
  },
};

export default function HistoricalIntelligencePanel({
  activeAsOfDate,
  activeKnowledgeCutoffK = null,
  activeStateKey = "vigor",
  activeForecastHorizonDays = null,
  incrementalUpdateMessage = null,
  loading,
  error,
  data,
  onSelectDate,
  onReturnToLive,
  onSelectForecastHorizon,
  onDismissIncrementalUpdate,
}: {
  activeAsOfDate: string | null;
  activeKnowledgeCutoffK?: string | null;
  activeStateKey?: string;
  activeForecastHorizonDays?: number | null;
  incrementalUpdateMessage?: string | null;
  loading: boolean;
  error: string | null;
  data: HistoricalIntelligencePayload | null;
  onSelectDate: (dateIso: string, knowledgeCutoffK?: string | null) => void;
  onReturnToLive: () => void;
  onSelectForecastHorizon?: (horizonDays: number | null) => void;
  onDismissIncrementalUpdate?: () => void;
}) {
  const [isPlaying, setIsPlaying] = useState(false);
  const [lockCutoffToValidDate, setLockCutoffToValidDate] = useState(false);
  const [eventFilter, setEventFilter] = useState<"all" | "confirmed" | "forcing" | "hypothesis">("all");
  const [selectedPreviewCell, setSelectedPreviewCell] = useState<SpatialPreviewCell | null>(null);
  const [previewLayer, setPreviewLayer] = useState<"value" | "uncertainty">("value");

  const cl = data?.cross_layer_intelligence;
  const refined = cl?.layers_refined || {};
  const voi = cl?.next_best_observation;
  const contradictions = cl?.contradictions || [];
  const hypotheses = cl?.competing_attribution?.hypotheses || {};
  const retroSum = data?.retrovalidation_summary?.summary || {};
  const rawRetroSum = data?.retrovalidation_summary?.raw_uncalibrated_summary || {};
  const multiHorizon = data?.retrovalidation_summary?.multi_horizon?.by_horizon || {};
  const wmView = summarizeWorldModelV1View(data);
  const domId = data?.domain_identity;
  const cropAsOf = data?.crop_context_as_of;
  const ablation = data?.cross_layer_ablation || {};
  const mem = data?.event_memory;
  const availDates = useMemo(() => data?.available_dates || [], [data?.available_dates]);
  const isHistoricalActive = Boolean(activeAsOfDate);

  const spatialView = useMemo(
    () => summarizeSpatialCoverageAndUncertainty(data, activeStateKey, activeForecastHorizonDays, isHistoricalActive),
    [data, activeStateKey, activeForecastHorizonDays, isHistoricalActive],
  );
  const physicalDiag = useMemo(
    () => buildPhysicalDiagnosticExplanations(data, activeStateKey),
    [data, activeStateKey],
  );

  useEffect(() => {
    setSelectedPreviewCell(null);
  }, [activeAsOfDate, activeStateKey, activeForecastHorizonDays, data?.archive_state_version]);

  const effectiveCutoffForDate = (targetDate: string, explicitK?: string | null) => {
    if (explicitK !== undefined) return explicitK;
    if (lockCutoffToValidDate) return targetDate;
    return activeKnowledgeCutoffK || null;
  };

  // Chronological scene playback loop — advances only after in-flight loading completes
  useEffect(() => {
    if (!isPlaying || loading || availDates.length === 0) return;
    const nextDate = stepHistoricalPlaybackDate(availDates, activeAsOfDate || availDates[0], "next");
    if (!nextDate || nextDate === activeAsOfDate) {
      setIsPlaying(false);
      return;
    }
    const timer = window.setTimeout(() => {
      onSelectDate(nextDate, lockCutoffToValidDate ? nextDate : activeKnowledgeCutoffK || null);
    }, 1350);
    return () => window.clearTimeout(timer);
  }, [isPlaying, loading, availDates, activeAsOfDate, lockCutoffToValidDate, activeKnowledgeCutoffK, onSelectDate]);

  const filteredEvents = useMemo(() => {
    const all = [...(mem?.events || [])].reverse();
    const matched = all.filter((ev) => {
      if (eventFilter === "confirmed") return ev.epistemic_class === "agronomic_event_confirmed";
      if (eventFilter === "forcing") return ev.epistemic_class === "meteorological_forcing_reanalysis";
      if (eventFilter === "hypothesis") return ev.epistemic_class === "model_hypothesis";
      return true;
    });
    return matched.slice(0, 8);
  }, [mem?.events, eventFilter]);

  const currentSceneIndex = activeAsOfDate ? availDates.indexOf(activeAsOfDate.slice(0, 10)) : -1;

  return (
    <div
      data-testid="hist-world-model-panel"
      style={{
        marginTop: "14px",
        padding: "12px",
        borderRadius: "10px",
        background: isHistoricalActive
          ? "linear-gradient(145deg, rgba(14, 116, 144, 0.18), rgba(15, 23, 42, 0.72))"
          : "rgba(15, 23, 42, 0.52)",
        border: isHistoricalActive
          ? "1px solid rgba(56, 189, 248, 0.45)"
          : "1px solid rgba(148, 163, 184, 0.18)",
      }}
    >
      {/* Incremental Live Arrival Banner */}
      {incrementalUpdateMessage && (
        <div
          data-testid="hist-incremental-update-banner"
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            gap: "6px",
            marginBottom: "8px",
            padding: "5px 8px",
            borderRadius: "6px",
            background: "rgba(16, 185, 129, 0.16)",
            border: "1px solid rgba(52, 211, 153, 0.4)",
            fontSize: "9.5px",
            color: "#a7f3d0",
          }}
        >
          <span>● {incrementalUpdateMessage}</span>
          {onDismissIncrementalUpdate && (
            <button
              type="button"
              onClick={onDismissIncrementalUpdate}
              style={{
                background: "transparent",
                border: "none",
                color: "#6ee7b7",
                cursor: "pointer",
                fontSize: "10px",
                fontWeight: 700,
              }}
            >
              ×
            </button>
          )}
        </div>
      )}

      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "8px", marginBottom: "8px" }}>
        <div>
          <div style={{ fontSize: "11px", fontWeight: 800, letterSpacing: "0.05em", color: "#38bdf8", textTransform: "uppercase" }}>
            Continuous World Model · Spatial & Causal L2–8
          </div>
          <div style={{ fontSize: "10px", color: "#94a3b8" }}>
            {activeForecastHorizonDays
              ? `Forecast map mode (+${activeForecastHorizonDays}d ahead from ${data?.as_of_date || activeAsOfDate || "latest"})`
              : isHistoricalActive
                ? `Time-travel active · T=${activeAsOfDate}${activeKnowledgeCutoffK ? ` · K=${activeKnowledgeCutoffK.slice(0, 10)}` : ""}`
                : `Current plot state${data?.as_of_date ? ` (${data.as_of_date})` : ""} · Explore 2015–present & forward forecasts`}
          </div>
        </div>
        {(isHistoricalActive || activeForecastHorizonDays != null) && (
          <button
            type="button"
            data-testid="hist-return-live"
            onClick={() => {
              setIsPlaying(false);
              onSelectForecastHorizon?.(null);
              onReturnToLive();
            }}
            style={{
              padding: "4px 8px",
              fontSize: "10px",
              fontWeight: 700,
              borderRadius: "6px",
              border: "1px solid rgba(248, 113, 113, 0.45)",
              background: "rgba(248, 113, 113, 0.14)",
              color: "#fca5a5",
              cursor: "pointer",
            }}
          >
            Return to Live
          </button>
        )}
      </div>

      {/* Preset Epochs & Causal Date Selector */}
      <div style={{ display: "flex", flexWrap: "wrap", gap: "6px", marginBottom: "6px" }}>
        {PRESET_DATES.map((preset) => {
          const isSelected = activeAsOfDate === preset.date;
          return (
            <button
              key={preset.id}
              type="button"
              data-testid={`hist-preset-${preset.id}`}
              onClick={() => {
                setIsPlaying(false);
                onSelectDate(preset.date, effectiveCutoffForDate(preset.date));
              }}
              style={{
                padding: "4px 8px",
                fontSize: "10px",
                fontWeight: 700,
                borderRadius: "6px",
                border: isSelected ? "1px solid #38bdf8" : "1px solid rgba(148, 163, 184, 0.25)",
                background: isSelected ? "rgba(56, 189, 248, 0.22)" : "rgba(15, 23, 42, 0.65)",
                color: isSelected ? "#e0f2fe" : "#cbd5e1",
                cursor: "pointer",
              }}
            >
              {preset.label}
            </button>
          );
        })}
        <input
          type="date"
          aria-label="Historical valid date"
          data-testid="hist-date-input"
          value={activeAsOfDate || ""}
          min={availDates[0] || "2015-06-23"}
          max="2026-12-31"
          onChange={(e) => {
            if (e.target.value) {
              setIsPlaying(false);
              onSelectDate(e.target.value, effectiveCutoffForDate(e.target.value));
            }
          }}
          style={{
            background: "rgba(15, 23, 42, 0.85)",
            color: "#e2e8f0",
            border: "1px solid rgba(148, 163, 184, 0.3)",
            borderRadius: "6px",
            fontSize: "10px",
            padding: "3px 6px",
          }}
        />
      </div>

      {/* Chronological Playback & Explicit Knowledge-Cutoff (K) Controls */}
      <div
        data-testid="hist-playback-bar"
        style={{
          display: "flex",
          flexDirection: "column",
          gap: "5px",
          marginBottom: "8px",
          padding: "6px 8px",
          borderRadius: "8px",
          background: "rgba(2, 6, 23, 0.42)",
          border: "1px solid rgba(148, 163, 184, 0.14)",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "4px", flexWrap: "wrap" }}>
          <div style={{ display: "flex", alignItems: "center", gap: "4px" }}>
            <button
              type="button"
              data-testid="hist-step-prev"
              disabled={availDates.length === 0}
              onClick={() => {
                setIsPlaying(false);
                const prev = stepHistoricalPlaybackDate(availDates, activeAsOfDate || data?.as_of_date, "prev");
                if (prev) onSelectDate(prev, effectiveCutoffForDate(prev));
              }}
              style={{
                padding: "2px 6px",
                fontSize: "9.5px",
                borderRadius: "5px",
                border: "1px solid rgba(148, 163, 184, 0.25)",
                background: "rgba(15, 23, 42, 0.8)",
                color: "#cbd5e1",
                cursor: availDates.length > 0 ? "pointer" : "not-allowed",
              }}
              title="Previous qualified satellite pass"
            >
              ◀ Prev
            </button>
            <button
              type="button"
              data-testid="hist-play-toggle"
              disabled={availDates.length < 2}
              onClick={() => {
                if (!isPlaying && !activeAsOfDate && availDates.length > 0) {
                  const first = availDates[Math.max(0, availDates.length - 12)];
                  onSelectDate(first, effectiveCutoffForDate(first));
                }
                setIsPlaying((p) => !p);
              }}
              style={{
                padding: "2px 8px",
                fontSize: "9.5px",
                fontWeight: 700,
                borderRadius: "5px",
                border: isPlaying ? "1px solid #34d399" : "1px solid rgba(56, 189, 248, 0.35)",
                background: isPlaying ? "rgba(16, 185, 129, 0.2)" : "rgba(56, 189, 248, 0.14)",
                color: isPlaying ? "#6ee7b7" : "#bae6fd",
                cursor: availDates.length >= 2 ? "pointer" : "not-allowed",
              }}
            >
              {isPlaying ? "⏸ Pause" : "▶ Playback"}
            </button>
            <button
              type="button"
              data-testid="hist-step-next"
              disabled={availDates.length === 0}
              onClick={() => {
                setIsPlaying(false);
                const nxt = stepHistoricalPlaybackDate(availDates, activeAsOfDate || data?.as_of_date, "next");
                if (nxt) onSelectDate(nxt, effectiveCutoffForDate(nxt));
              }}
              style={{
                padding: "2px 6px",
                fontSize: "9.5px",
                borderRadius: "5px",
                border: "1px solid rgba(148, 163, 184, 0.25)",
                background: "rgba(15, 23, 42, 0.8)",
                color: "#cbd5e1",
                cursor: availDates.length > 0 ? "pointer" : "not-allowed",
              }}
              title="Next qualified satellite pass"
            >
              Next ▶
            </button>
          </div>
          <span style={{ fontSize: "9px", color: "#94a3b8", fontFamily: "monospace" }}>
            {currentSceneIndex >= 0
              ? `Pass ${currentSceneIndex + 1}/${availDates.length}`
              : availDates.length > 0
                ? `${availDates.length} passes`
                : "No passes"}
          </span>
        </div>

        {/* Knowledge Cutoff K Controls */}
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "6px", flexWrap: "wrap", fontSize: "9.5px" }}>
          <label style={{ display: "inline-flex", alignItems: "center", gap: "4px", color: "#94a3b8" }}>
            <span>Cutoff K:</span>
            <input
              type="date"
              aria-label="Knowledge cutoff K"
              data-testid="hist-knowledge-cutoff-input"
              value={activeKnowledgeCutoffK ? activeKnowledgeCutoffK.slice(0, 10) : ""}
              min={availDates[0] || "2015-06-23"}
              max="2026-12-31"
              onChange={(e) => {
                const nextK = e.target.value || null;
                setLockCutoffToValidDate(false);
                const targetT = activeAsOfDate || data?.as_of_date || availDates[availDates.length - 1];
                if (targetT) onSelectDate(targetT, nextK);
              }}
              style={{
                background: "rgba(15, 23, 42, 0.85)",
                color: "#e2e8f0",
                border: "1px solid rgba(148, 163, 184, 0.28)",
                borderRadius: "5px",
                fontSize: "9.5px",
                padding: "2px 5px",
              }}
            />
          </label>
          <button
            type="button"
            data-testid="hist-lock-k-to-t"
            onClick={() => {
              const nextLock = !lockCutoffToValidDate;
              setLockCutoffToValidDate(nextLock);
              const targetT = activeAsOfDate || data?.as_of_date;
              if (targetT) {
                onSelectDate(targetT, nextLock ? targetT : null);
              }
            }}
            style={{
              padding: "2px 6px",
              fontSize: "9px",
              fontWeight: 700,
              borderRadius: "5px",
              border: lockCutoffToValidDate ? "1px solid #38bdf8" : "1px solid rgba(148, 163, 184, 0.25)",
              background: lockCutoffToValidDate ? "rgba(56, 189, 248, 0.2)" : "rgba(15, 23, 42, 0.65)",
              color: lockCutoffToValidDate ? "#e0f2fe" : "#94a3b8",
              cursor: "pointer",
            }}
            title="Restrict assimilation, weather lag, and crop labels strictly to knowledge available on date T"
          >
            {lockCutoffToValidDate ? "K = T Locked (As-Issued)" : "Lock K = T"}
          </button>
        </div>
      </div>

      {availDates.length > 0 && (
        <div style={{ marginBottom: "8px" }}>
          <select
            aria-label="Jump to historical scene acquisition date"
            data-testid="hist-scene-select"
            value={activeAsOfDate && availDates.includes(activeAsOfDate) ? activeAsOfDate : ""}
            onChange={(e) => {
              if (e.target.value) {
                setIsPlaying(false);
                onSelectDate(e.target.value, effectiveCutoffForDate(e.target.value));
              }
            }}
            style={{
              width: "100%",
              background: "rgba(15, 23, 42, 0.8)",
              color: "#cbd5e1",
              border: "1px solid rgba(148, 163, 184, 0.25)",
              borderRadius: "6px",
              fontSize: "10px",
              padding: "4px 6px",
            }}
          >
            <option value="">Jump to qualified S1/S2 scene ({availDates.length} dates)...</option>
            {availDates
              .slice()
              .reverse()
              .map((d) => (
                <option key={d} value={d}>
                  {d}
                </option>
              ))}
          </select>
        </div>
      )}

      {loading && (
        <div data-testid="hist-loading" style={{ fontSize: "11px", color: "#7dd3fc", padding: "6px 0" }}>
          Reconstructing causal L2–8 state as of {activeAsOfDate || "latest"}...
        </div>
      )}

      {error && (
        <div data-testid="hist-error" style={{ fontSize: "11px", color: "#fca5a5", padding: "6px 0" }}>
          Historical state unavailable: {error}
        </div>
      )}

      {!loading && data && !data.available && (
        <div style={{ fontSize: "11px", color: "#fbbf24", padding: "4px 0" }}>
          No qualified satellite observations on or before {activeAsOfDate || data.as_of_date}.
        </div>
      )}

      {!loading && data && data.available && (
        <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
          {/* 1. Farmer-Facing Physical Agronomic Explanations */}
          {physicalDiag && (
            <div
              data-testid="hist-physical-diagnostics"
              style={{
                padding: "9px",
                borderRadius: "8px",
                background: "rgba(15, 23, 42, 0.78)",
                border: "1px solid rgba(52, 211, 153, 0.28)",
                display: "flex",
                flexDirection: "column",
                gap: "5px",
              }}
            >
              <div style={{ fontSize: "10px", fontWeight: 750, color: "#6ee7b7", textTransform: "uppercase" }}>
                Physical Field Diagnostics ({data.as_of_date})
              </div>
              <div style={{ fontSize: "10.5px", fontWeight: 700, color: "#f1f5f9" }}>{physicalDiag.headline}</div>
              {physicalDiag.explanations.map((item) => (
                <div
                  key={item.domain}
                  style={{
                    fontSize: "9.5px",
                    color: "#cbd5e1",
                    paddingTop: "4px",
                    borderTop: "1px solid rgba(148, 163, 184, 0.1)",
                  }}
                >
                  <span
                    style={{
                      fontWeight: 700,
                      color:
                        item.tone === "warning"
                          ? "#fbbf24"
                          : item.tone === "action"
                            ? "#38bdf8"
                            : item.tone === "good"
                              ? "#34d399"
                              : "#e2e8f0",
                    }}
                  >
                    {item.domain}:{" "}
                  </span>
                  <span>{item.summary}</span>
                </div>
              ))}
            </div>
          )}

          {/* 2. Spatial Latent-State / Forecast Map + Uncertainty & Variable Resolution Inspector */}
          {spatialView && (
            <div
              data-testid="hist-spatial-coverage-card"
              style={{
                padding: "8px",
                borderRadius: "8px",
                background: "rgba(2, 6, 23, 0.5)",
                border:
                  spatialView.mode === "forecast_map"
                    ? "1px solid rgba(167, 139, 250, 0.45)"
                    : "1px solid rgba(148, 163, 184, 0.16)",
                fontSize: "10px",
              }}
            >
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "6px", marginBottom: "6px", flexWrap: "wrap" }}>
                <span style={{ fontWeight: 750, color: spatialView.mode === "forecast_map" ? "#c4b5fd" : "#7dd3fc", textTransform: "uppercase", fontSize: "9.5px" }}>
                  {spatialView.mode === "forecast_map"
                    ? `Forecast Map +${spatialView.horizonDays}d (${activeStateKey.replaceAll("_", " ")})`
                    : `${isHistoricalActive ? "Historical" : "Current"} Spatial Map (${activeStateKey.replaceAll("_", " ")})`}
                </span>
                <div style={{ display: "inline-flex", gap: "3px" }}>
                  {(["value", "uncertainty"] as const).map((modeKey) => (
                    <button
                      key={modeKey}
                      type="button"
                      onClick={() => setPreviewLayer(modeKey)}
                      style={{
                        padding: "1px 6px",
                        fontSize: "8.5px",
                        fontWeight: 700,
                        borderRadius: "4px",
                        border: previewLayer === modeKey ? "1px solid #38bdf8" : "1px solid rgba(148,163,184,0.2)",
                        background: previewLayer === modeKey ? "rgba(56,189,248,0.2)" : "rgba(15,23,42,0.6)",
                        color: previewLayer === modeKey ? "#e0f2fe" : "#94a3b8",
                        cursor: "pointer",
                      }}
                    >
                      {modeKey === "value" ? "State" : "±1σ Unc."}
                    </button>
                  ))}
                </div>
              </div>

              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "4px 8px", fontSize: "9.5px", color: "#cbd5e1", marginBottom: "6px" }}>
                <div>
                  <span style={{ color: "#94a3b8" }}>Mean ± 1σ: </span>
                  <strong style={{ color: "#f1f5f9" }}>
                    {spatialView.valueMean ?? "—"}
                    {spatialView.sigmaMean !== null ? ` ± ${spatialView.sigmaMean}` : ""}
                  </strong>
                </div>
                <div>
                  <span style={{ color: "#94a3b8" }}>Obs Coverage: </span>
                  <strong style={{ color: "#34d399" }}>
                    {spatialView.hasRasterGrid ? `${spatialView.coveragePct}% (${spatialView.validCellCount}/${spatialView.totalCellCount})` : "Scalar only"}
                  </strong>
                </div>
                <div style={{ gridColumn: "1 / -1" }}>
                  <span style={{ color: "#94a3b8" }}>Variable Resolution: </span>
                  <span style={{ color: "#7dd3fc", fontFamily: "monospace" }}>
                    {spatialView.localResolution.isSpatiallyVarying &&
                    spatialView.localResolution.minM !== null &&
                    spatialView.localResolution.maxM !== null
                      ? `${spatialView.localResolution.minM}–${spatialView.localResolution.maxM}m adaptive (${spatialView.localResolution.edgeDegradedPixels} boundary cells)`
                      : `${spatialView.localResolution.effectiveM ?? 10}m support`}
                  </span>
                </div>
                {wmView.geographicalGridLineage && (
                  <div data-testid="hist-grid-lineage" style={{ gridColumn: "1 / -1", fontSize: "8.5px", color: "#94a3b8", fontFamily: "monospace" }}>
                    Grid Lineage: {wmView.geographicalGridLineage.crs || "EPSG:4326"}
                    {wmView.geographicalGridLineage.cellFootprintAreaM2 != null
                      ? ` · ${wmView.geographicalGridLineage.cellFootprintAreaM2}m²/cell`
                      : ""}
                    {wmView.geographicalGridLineage.gridIdentityHash
                      ? ` · id=${wmView.geographicalGridLineage.gridIdentityHash.slice(0, 12)}`
                      : ""}
                  </div>
                )}
              </div>

              {spatialView.hasRasterGrid && spatialView.previewCells.length > 0 && (
                <div style={{ display: "flex", gap: "8px", alignItems: "center" }}>
                  <div
                    data-testid="hist-spatial-mini-grid"
                    style={{
                      display: "grid",
                      gridTemplateColumns: `repeat(${spatialView.previewCells[0].length}, 11px)`,
                      gap: "2px",
                      padding: "4px",
                      borderRadius: "6px",
                      background: "rgba(15, 23, 42, 0.85)",
                    }}
                  >
                    {spatialView.previewCells.flatMap((pRow) =>
                      pRow.map((cell) => {
                        const norm = previewLayer === "uncertainty" ? cell.normalizedSigma : cell.normalizedValue;
                        const bg =
                          norm === null
                            ? "rgba(51, 65, 85, 0.35)"
                            : previewLayer === "uncertainty"
                              ? `rgba(245, 158, 11, ${(0.22 + 0.72 * norm).toFixed(2)})`
                              : `rgba(16, 185, 129, ${(0.2 + 0.78 * norm).toFixed(2)})`;
                        const isSel = selectedPreviewCell?.row === cell.row && selectedPreviewCell?.col === cell.col;
                        return (
                          <button
                            key={`${cell.row}-${cell.col}`}
                            type="button"
                            aria-label={`Cell r${cell.row} c${cell.col}`}
                            onClick={() => setSelectedPreviewCell(cell)}
                            style={{
                              width: "11px",
                              height: "11px",
                              padding: 0,
                              borderRadius: "2px",
                              border: isSel ? "1px solid #f8fafc" : "none",
                              background: bg,
                              cursor: "pointer",
                            }}
                          />
                        );
                      }),
                    )}
                  </div>
                  <div style={{ fontSize: "9px", color: "#94a3b8", lineHeight: 1.35 }}>
                    {selectedPreviewCell ? (
                      <>
                        <div style={{ color: "#e2e8f0", fontWeight: 700 }}>
                          Cell [{selectedPreviewCell.row}, {selectedPreviewCell.col}]
                        </div>
                        <div>
                          Val: {selectedPreviewCell.value ?? "N/A"}
                          {selectedPreviewCell.sigma !== null ? ` ± ${selectedPreviewCell.sigma}` : ""}
                        </div>
                        <div>Local res: {selectedPreviewCell.localResM ?? "—"}m</div>
                      </>
                    ) : (
                      <div>
                        Click any cell (or click the main parcel map) to inspect local state value, ±1σ uncertainty, and adaptive cell resolution.
                      </div>
                    )}
                  </div>
                </div>
              )}

              {!spatialView.hasRasterGrid && spatialView.suppressedReason && (
                <div style={{ fontSize: "9px", color: "#fbbf24" }}>Withheld spatially: {spatialView.suppressedReason}</div>
              )}
            </div>
          )}

          {/* 3. Causal Forward Forecasts & Map Horizon Selector */}
          {data.causal_forecasts && data.causal_forecasts.length > 0 && (
            <div
              data-testid="hist-causal-forecasts"
              style={{
                padding: "8px",
                borderRadius: "8px",
                background: "rgba(2, 6, 23, 0.45)",
                border: "1px solid rgba(148, 163, 184, 0.14)",
                fontSize: "10px",
              }}
            >
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "6px", marginBottom: "6px", flexWrap: "wrap" }}>
                <span style={{ fontWeight: 750, color: "#cbd5e1", textTransform: "uppercase", fontSize: "9.5px" }}>
                  Forecast Maps & Uncertainty (Issued @ {data.as_of_date})
                </span>
                {onSelectForecastHorizon && (
                  <div data-testid="hist-forecast-map-controls" style={{ display: "inline-flex", gap: "4px", flexWrap: "wrap" }}>
                    <button
                      type="button"
                      onClick={() => onSelectForecastHorizon(null)}
                      style={{
                        padding: "2px 6px",
                        fontSize: "8.5px",
                        fontWeight: 700,
                        borderRadius: "4px",
                        border: activeForecastHorizonDays === null ? "1px solid #38bdf8" : "1px solid rgba(148,163,184,0.22)",
                        background: activeForecastHorizonDays === null ? "rgba(56,189,248,0.2)" : "rgba(15,23,42,0.65)",
                        color: activeForecastHorizonDays === null ? "#e0f2fe" : "#94a3b8",
                        cursor: "pointer",
                      }}
                    >
                      State Map
                    </button>
                    {data.causal_forecasts.map((fc) => {
                      const active = activeForecastHorizonDays === fc.horizon_days;
                      return (
                        <button
                          key={fc.horizon_days}
                          type="button"
                          data-testid={`hist-forecast-map-h${fc.horizon_days}`}
                          onClick={() => onSelectForecastHorizon(active ? null : fc.horizon_days)}
                          style={{
                            padding: "2px 6px",
                            fontSize: "8.5px",
                            fontWeight: 700,
                            borderRadius: "4px",
                            border: active ? "1px solid #c4b5fd" : "1px solid rgba(148,163,184,0.22)",
                            background: active ? "rgba(139, 92, 246, 0.25)" : "rgba(15,23,42,0.65)",
                            color: active ? "#ede9fe" : "#cbd5e1",
                            cursor: "pointer",
                          }}
                          title={`Project +${fc.horizon_days}d spatial forecast & uncertainty onto parcel map`}
                        >
                          +{fc.horizon_days}d Map
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
              {data.causal_forecasts.map((fc) => (
                <div
                  key={fc.horizon_days}
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    fontSize: "9.5px",
                    padding: "2px 0",
                    borderBottom: "1px solid rgba(148,163,184,0.08)",
                  }}
                >
                  <span style={{ color: "#94a3b8", fontFamily: "monospace" }}>
                    +{fc.horizon_days}d ({fc.target_valid_time.slice(0, 10)})
                  </span>
                  <span style={{ color: "#e2e8f0" }}>
                    NDVI {fc.predicted_channels?.ndvi?.mean?.toFixed(3) ?? "—"} ± {fc.predicted_channels?.ndvi?.sigma?.toFixed(3) ?? "—"}
                  </span>
                  <span style={{ color: "#38bdf8" }}>
                    NDMI {fc.predicted_channels?.ndmi?.mean?.toFixed(3) ?? "—"}
                  </span>
                </div>
              ))}
            </div>
          )}

          {/* 4. Cross-Layer Specialist Intelligence (L2–L8, non-assimilable) */}
          {cl && (
            <div
              data-testid="hist-cross-layer"
              style={{
                padding: "8px",
                borderRadius: "8px",
                background: "rgba(2, 6, 23, 0.45)",
                border: "1px solid rgba(148, 163, 184, 0.14)",
              }}
            >
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "6px" }}>
                <span style={{ fontSize: "10px", fontWeight: 750, color: "#a7f3d0", textTransform: "uppercase" }}>
                  L2–8 Specialist Coupling ({cl.engines_executed?.length || 0} engines)
                </span>
                <span
                  style={{
                    fontSize: "9px",
                    padding: "2px 6px",
                    borderRadius: "4px",
                    fontWeight: 700,
                    background: contradictions.length > 0 ? "rgba(245, 158, 11, 0.2)" : "rgba(52, 211, 153, 0.16)",
                    color: contradictions.length > 0 ? "#fcd34d" : "#6ee7b7",
                  }}
                >
                  {cl.cross_layer_agreement || "consistent"}
                </span>
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "4px 8px", fontSize: "10px" }}>
                <div>
                  <span style={{ color: "#94a3b8" }}>L2 Phenology: </span>
                  <strong style={{ color: "#e2e8f0" }}>{refined.layer2_vegetation?.phenology_stage ?? "N/A"}</strong>
                </div>
                <div>
                  <span style={{ color: "#94a3b8" }}>L3 ET0 / Water Lim: </span>
                  <strong style={{ color: "#38bdf8" }}>
                    {refined.layer3_water?.et0 ?? "—"}mm · {Math.round((refined.layer3_water?.refined_water_stress_prob ?? 0) * 100)}%
                  </strong>
                </div>
                <div>
                  <span style={{ color: "#94a3b8" }}>L4 N-Def / NNI: </span>
                  <strong style={{ color: "#e2e8f0" }}>
                    {Math.round((refined.layer4_nutrients?.refined_n_deficiency_prob ?? 0) * 100)}% · NNI {refined.layer4_nutrients?.nitrogen_nutrition_index ?? "—"}
                  </strong>
                </div>
                <div>
                  <span style={{ color: "#94a3b8" }}>L5 Path. Confounder: </span>
                  <strong style={{ color: "#fbbf24" }}>{refined.layer5_biotic?.top_threat_hypothesis ?? "none"}</strong>
                </div>
                <div>
                  <span style={{ color: "#94a3b8" }}>L6 Yield Est.: </span>
                  <strong style={{ color: "#e2e8f0" }}>{refined.layer6_yield?.predicted_yield_t_ha ?? "—"} t/ha</strong>
                </div>
                <div>
                  <span style={{ color: "#94a3b8" }}>L7 Risk Level: </span>
                  <strong style={{ color: "#e2e8f0" }}>{refined.layer7_risk?.risk_level ?? "low"}</strong>
                </div>
              </div>

              {contradictions.length > 0 && (
                <div style={{ marginTop: "6px", paddingTop: "6px", borderTop: "1px dashed rgba(245,158,11,0.25)" }}>
                  <div style={{ fontSize: "9.5px", fontWeight: 700, color: "#fbbf24" }}>Cross-Layer Contradictions</div>
                  {contradictions.slice(0, 3).map((c, idx) => (
                    <div key={`${c.code || idx}`} style={{ fontSize: "9.5px", color: "#fde68a", marginTop: "2px" }}>
                      • [{c.layer}] {c.description}
                    </div>
                  ))}
                </div>
              )}

              {((cl?.ranked_stress_mechanisms && cl.ranked_stress_mechanisms.length > 0) ||
                Object.keys(hypotheses).length > 0) && (
                <div style={{ marginTop: "6px", fontSize: "9.5px", color: "#cbd5e1" }}>
                  <span style={{ color: "#94a3b8" }}>Ranked Mechanisms: </span>
                  {cl?.ranked_stress_mechanisms && cl.ranked_stress_mechanisms.length > 0
                    ? cl.ranked_stress_mechanisms
                        .slice(0, 4)
                        .map(
                          (m) =>
                            `${m.mechanism.replaceAll("_", " ")} (${Math.round(m.weight * 100)}%, ${
                              m.verification_status === "measured_soil_ec" ? "measured" : "hypothesis"
                            })`,
                        )
                        .join(" · ")
                    : Object.entries(hypotheses)
                        .filter(([, v]) => typeof v === "number")
                        .map(([k, v]) => `${k.replaceAll("_", " ")} (${Math.round(Number(v) * 100)}%)`)
                        .join(" · ")}
                </div>
              )}
            </div>
          )}

          {/* 5. Value of Information Next-Best Observation */}
          {voi && (
            <div
              data-testid="hist-voi-card"
              style={{
                padding: "8px",
                borderRadius: "8px",
                background: "rgba(56, 189, 248, 0.08)",
                border: "1px solid rgba(56, 189, 248, 0.25)",
                fontSize: "10px",
              }}
            >
              <div style={{ fontWeight: 750, color: "#7dd3fc", textTransform: "uppercase", fontSize: "9.5px" }}>
                Next-Best Field Observation (VoI Rank #1 · Score {voi.voi_score})
              </div>
              <div style={{ color: "#f1f5f9", fontWeight: 700, marginTop: "2px" }}>
                {(voi.observation_type || "").replaceAll("_", " ")}
              </div>
              <div style={{ color: "#94a3b8", fontSize: "9.5px", marginTop: "2px" }}>{voi.rationale}</div>
            </div>
          )}

          {/* 6. Interactive 4-Tier Historical Event Chronology */}
          {(mem?.events?.length || 0) > 0 && (
            <div
              data-testid="hist-event-memory"
              style={{
                padding: "8px",
                borderRadius: "8px",
                background: "rgba(2, 6, 23, 0.45)",
                border: "1px solid rgba(148, 163, 184, 0.14)",
              }}
            >
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: "9.5px", color: "#cbd5e1", marginBottom: "6px", flexWrap: "wrap", gap: "4px" }}>
                <span style={{ fontWeight: 750, textTransform: "uppercase" }}>Event Chronology (≤ {data.as_of_date})</span>
                <span style={{ color: "#94a3b8" }}>{mem?.total_events_to_date ?? filteredEvents.length} total</span>
              </div>
              <div style={{ display: "flex", gap: "4px", marginBottom: "6px", flexWrap: "wrap" }}>
                {(
                  [
                    { id: "all", label: "All" },
                    { id: "confirmed", label: "Agronomic" },
                    { id: "forcing", label: "Weather" },
                    { id: "hypothesis", label: "Hypotheses" },
                  ] as const
                ).map((f) => (
                  <button
                    key={f.id}
                    type="button"
                    data-testid={`hist-event-filter-${f.id}`}
                    onClick={() => setEventFilter(f.id)}
                    style={{
                      padding: "1px 6px",
                      fontSize: "8.5px",
                      borderRadius: "999px",
                      border: eventFilter === f.id ? "1px solid #38bdf8" : "1px solid rgba(148,163,184,0.2)",
                      background: eventFilter === f.id ? "rgba(56,189,248,0.18)" : "rgba(15,23,42,0.6)",
                      color: eventFilter === f.id ? "#e0f2fe" : "#94a3b8",
                      cursor: "pointer",
                    }}
                  >
                    {f.label}
                  </button>
                ))}
              </div>
              <div style={{ display: "flex", flexDirection: "column", gap: "4px", maxHeight: "185px", overflowY: "auto" }}>
                {filteredEvents.map((ev) => {
                  const badge = EPISTEMIC_BADGES[ev.epistemic_class] || {
                    label: ev.epistemic_class,
                    color: "#cbd5e1",
                    bg: "rgba(148, 163, 184, 0.14)",
                  };
                  const evDay = ev.start_time.slice(0, 10);
                  return (
                    <div
                      key={ev.event_id}
                      style={{
                        padding: "5px 6px",
                        borderRadius: "6px",
                        background: "rgba(15, 23, 42, 0.7)",
                        border: "1px solid rgba(148, 163, 184, 0.12)",
                        fontSize: "9.5px",
                      }}
                    >
                      <div style={{ display: "flex", justifyContent: "space-between", gap: "4px", alignItems: "center" }}>
                        <span style={{ color: badge.color, background: badge.bg, padding: "1px 4px", borderRadius: "3px", fontSize: "8.5px", fontWeight: 700 }}>
                          {badge.label}
                        </span>
                        <button
                          type="button"
                          onClick={() => {
                            setIsPlaying(false);
                            onSelectDate(evDay, effectiveCutoffForDate(evDay));
                          }}
                          style={{
                            background: "transparent",
                            border: "none",
                            color: "#7dd3fc",
                            fontFamily: "monospace",
                            fontSize: "9px",
                            cursor: "pointer",
                            padding: 0,
                            textDecoration: "underline",
                          }}
                          title={`Inspect parcel state as of ${evDay}`}
                        >
                          {evDay}
                        </button>
                      </div>
                      <div style={{ color: "#e2e8f0", marginTop: "2px", fontWeight: 600 }}>
                        {ev.event_category.replaceAll("_", " ")} · <span style={{ color: "#94a3b8" }}>{ev.hypothesis_status}</span>
                      </div>
                      {ev.outcome_measurement?.independent_observation_outcome?.delta_obs_ndvi != null && (
                        <div style={{ color: "#7dd3fc", fontSize: "9px" }}>
                          Subsequent Obs Outcome: ΔNDVI {ev.outcome_measurement.independent_observation_outcome.delta_obs_ndvi}
                          {ev.outcome_measurement.consistency_is_not_proof ? " (consistency ≠ proof)" : ""}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {/* 6b. V4-C Causal Intervention & Counterfactual Hypotheses */}
          {wmView.interventionIntelligence &&
            (wmView.interventionIntelligence.evaluatedCount > 0 || wmView.interventionIntelligence.anomalyCount > 0) && (
              <div
                data-testid="hist-intervention-intelligence"
                style={{
                  padding: "8px",
                  borderRadius: "8px",
                  background: "rgba(2, 6, 23, 0.45)",
                  border: "1px solid rgba(251, 191, 36, 0.28)",
                  fontSize: "9.5px",
                  color: "#cbd5e1",
                  display: "flex",
                  flexDirection: "column",
                  gap: "4px",
                }}
              >
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "4px" }}>
                  <span style={{ fontWeight: 750, color: "#fcd34d", textTransform: "uppercase" }}>
                    Intervention Hypotheses (V4 · Consistency ≠ Proof)
                  </span>
                  <span style={{ fontSize: "8.5px", color: "#94a3b8" }}>
                    {wmView.interventionIntelligence.evaluatedCount} evaluated · {wmView.interventionIntelligence.anomalyCount} anomalies
                  </span>
                </div>
                {wmView.interventionIntelligence.evaluatedInterventions.slice(0, 3).map((iv: any, idx: number) => (
                  <div
                    key={iv.event_id || idx}
                    style={{
                      padding: "4px 6px",
                      borderRadius: "5px",
                      background: "rgba(15, 23, 42, 0.7)",
                      border: "1px solid rgba(148, 163, 184, 0.12)",
                    }}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", fontSize: "9px" }}>
                      <strong style={{ color: "#e2e8f0" }}>{String(iv.event_type || "intervention").replaceAll("_", " ")}</strong>
                      <span style={{ color: "#fbbf24", fontFamily: "monospace" }}>
                        {String(iv.hypothesis_verdict || "pending").replaceAll("_", " ")}
                      </span>
                    </div>
                    <div style={{ fontSize: "8.5px", color: "#94a3b8" }}>
                      Tier: {iv.causal_evidence_tier || "OBSERVATIONAL_HYPOTHESIS_ONLY"}
                      {iv.counterfactual_excess_delta != null ? ` · Excess Δ ${Number(iv.counterfactual_excess_delta).toFixed(3)}` : ""}
                      {Array.isArray(iv.confounders_detected) && iv.confounders_detected.length > 0
                        ? ` · Confounders: ${iv.confounders_detected.slice(0, 2).join(", ")}`
                        : ""}
                    </div>
                  </div>
                ))}
              </div>
            )}

          {/* 7. Domain Identity, Scientific Qualification & Collapsible Engineering Diagnostics */}
          {(domId || cropAsOf || wmView.latestEoGroup || wmView.primaryFailureCause || retroSum.rmse !== undefined) && (
            <div
              data-testid="hist-world-model-diagnostics"
              style={{
                padding: "8px",
                borderRadius: "8px",
                background: "rgba(2, 6, 23, 0.48)",
                border: "1px solid rgba(56, 189, 248, 0.22)",
                fontSize: "10px",
                color: "#cbd5e1",
                display: "flex",
                flexDirection: "column",
                gap: "4px",
              }}
            >
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: "4px" }}>
                <span style={{ fontWeight: 700, color: "#7dd3fc" }}>Crop Identity & Scientific Qualification</span>
                {wmView.cropBadgeLabel && (
                  <span
                    data-testid="hist-domain-identity-badge"
                    style={{
                      fontSize: "9px",
                      fontWeight: 700,
                      padding: "1px 6px",
                      borderRadius: "999px",
                      background: wmView.cropVerified
                        ? "rgba(16, 185, 129, 0.16)"
                        : "rgba(245, 158, 11, 0.18)",
                      color: wmView.cropVerified ? "#34d399" : "#fbbf24",
                    }}
                  >
                    {wmView.cropBadgeLabel}
                  </span>
                )}
              </div>
              {cropAsOf && (
                <div style={{ fontSize: "9.5px" }}>
                  As-of P(C_t | O≤t, K): <strong>{wmView.asOfCropLabel}</strong> · Regime:{" "}
                  <span style={{ color: "#e2e8f0" }}>{wmView.physicalRegime || "UNVERIFIED"}</span>
                  {wmView.unknownMassPct !== null ? ` · Unknown mass: ${wmView.unknownMassPct}%` : ""}
                </div>
              )}
              {retroSum.rmse !== undefined && (
                <div style={{ fontSize: "9.5px", color: "#cbd5e1" }}>
                  Archive Backfill Skill (≤ {data.as_of_date}, n={retroSum.n_evaluated_points ?? 0}): RMSE {rawRetroSum.rmse} →{" "}
                  <strong style={{ color: "#34d399" }}>{retroSum.rmse}</strong> · Cov{" "}
                  {Math.round((retroSum.coverage_1sigma || 0) * 100)}%/{Math.round((retroSum.coverage_2sigma || 0) * 100)}%
                  {ablation.s1_s2_only_rmse != null
                    ? ` · L2–8 ΔRMSE ${ablation.delta_rmse_cross_minus_s1s2}`
                    : ""}
                  {multiHorizon.extended_17_35d?.skill_vs_persistence != null
                    ? ` · 17–35d ${multiHorizon.extended_17_35d.skill_vs_persistence}`
                    : ""}
                </div>
              )}
              {wmView.continuousQualification && (
                <div style={{ fontSize: "9.5px", color: "#94a3b8" }}>
                  Prospective Qualification:{" "}
                  <strong style={{ color: wmView.continuousQualification.passed ? "#34d399" : "#fbbf24" }}>
                    {wmView.continuousQualification.status || "HOLD"}
                  </strong>{" "}
                  ({wmView.continuousQualification.verifiedScoreCount} verified scores ·{" "}
                  {wmView.continuousQualification.effectiveIndependentObservations || wmView.continuousQualification.effectiveCycles}{" "}
                  independent obs
                  {wmView.continuousQualification.distinctSeasonsEvaluated > 0
                    ? ` · ${wmView.continuousQualification.distinctSeasonsEvaluated} seasons`
                    : ""}
                  )
                </div>
              )}
              {wmView.controlledLearning && (
                <div data-testid="hist-controlled-learning" style={{ fontSize: "9px", color: "#94a3b8" }}>
                  Controlled Learning (V4.1): <strong style={{ color: "#cbd5e1" }}>{wmView.controlledLearning.status}</strong>
                  {wmView.controlledLearning.executionMode ? ` · ${wmView.controlledLearning.executionMode}` : ""}
                  {wmView.controlledLearning.productionPromotionBlocked ? " · Production promotion blocked" : ""}
                  {wmView.controlledLearning.rollbackAvailable ? " · Rollback ready" : ""}
                </div>
              )}
              {wmView.primaryFailureCause && (
                <div style={{ fontSize: "9.5px", color: "#fda4af" }}>
                  Qualification Gate: <strong>{wmView.primaryFailureCause}</strong>
                  {wmView.primaryFailureAction ? ` — ${wmView.primaryFailureAction}` : ""}
                </div>
              )}

              {/* Engineering & Causal Audit Telemetry (kept accessible without crowding farmer view) */}
              <details data-testid="hist-engineering-diagnostics" style={{ marginTop: "4px", fontSize: "9px", color: "#94a3b8" }}>
                <summary style={{ cursor: "pointer", color: "#64748b", fontWeight: 700 }}>
                  Engineering & Causal Audit Telemetry ({data.worldline_authority})
                </summary>
                <div style={{ marginTop: "5px", display: "flex", flexDirection: "column", gap: "3px" }}>
                  {domId && (
                    <div>
                      Tenant: {wmView.tenantLabel}
                      {wmView.tenantOwnershipSource ? ` (${wmView.tenantOwnershipSource})` : ""}
                      {wmView.syntheticRejected ? " · Synthetic seed rejected" : ""}
                    </div>
                  )}
                  {wmView.prospectiveLedgerStatus && (
                    <div>
                      Prospective Ledger: <strong style={{ color: "#e2e8f0" }}>{wmView.prospectiveLedgerStatus}</strong> (
                      {wmView.prospectiveLedgerIssuances} issued · {wmView.prospectiveLedgerScored} scored ·{" "}
                      {wmView.prospectiveLedgerVerifiedScores} worldline-verified · {wmView.prospectiveLedgerExpiredUnobserved} expired
                      {wmView.prospectiveLedgerScopeMode ? ` · ${wmView.prospectiveLedgerScopeMode}` : ""}
                      {wmView.prospectiveLedgerSqliteVerified ? " · SQLite WAL" : ""})
                    </div>
                  )}
                  {wmView.causalIntegrityGateDetails && (
                    <div data-testid="hist-causal-gates-list" style={{ display: "flex", flexWrap: "wrap", gap: "4px", marginTop: "2px" }}>
                      {Object.entries(wmView.causalIntegrityGateDetails).map(([gateKey, passed]) => (
                        <span
                          key={gateKey}
                          style={{
                            padding: "1px 5px",
                            borderRadius: "4px",
                            fontFamily: "monospace",
                            fontSize: "8px",
                            background: passed ? "rgba(16, 185, 129, 0.14)" : "rgba(248, 113, 113, 0.15)",
                            color: passed ? "#6ee7b7" : "#fca5a5",
                          }}
                        >
                          {passed ? "✓" : "×"} {gateKey}
                        </span>
                      ))}
                    </div>
                  )}
                  {wmView.withheldReprocessedAfterK > 0 && (
                    <div style={{ color: "#93c5fd" }}>Withheld future-K products (&gt;K): {wmView.withheldReprocessedAfterK}</div>
                  )}
                  {(wmView.cropChronologyHash || wmView.weatherLineageHash || wmView.inputManifestHash) && (
                    <div style={{ fontSize: "8px", color: "#64748b", fontFamily: "monospace" }}>
                      Lineage: crop={wmView.cropChronologyHash ? wmView.cropChronologyHash.slice(0, 10) : "n/a"} · obs=
                      {wmView.observationLineageHash ? wmView.observationLineageHash.slice(0, 10) : "n/a"} · weather=
                      {wmView.weatherLineageHash ? wmView.weatherLineageHash.slice(0, 10) : "n/a"} · manifest=
                      {wmView.inputManifestHash ? wmView.inputManifestHash.slice(0, 10) : "n/a"}
                    </div>
                  )}
                </div>
              </details>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export interface ForecastMapHorizonSummary {
  horizonDays: number;
  targetValidTime: string | null;
  hasSpatialSurfaces: boolean;
  surfaceCount: number;
  ndviMean: number | null;
  ndviSigma: number | null;
  ndmiMean: number | null;
  ndmiSigma: number | null;
}

export interface ContinuousQualificationView {
  passed: boolean;
  status: string | null;
  qualificationScope: string | null;
  knowledgeCutoffK: string | null;
  cropConfirmedAt: string | null;
  verifiedScoreCount: number;
  effectiveCycles: number;
  uniqueObservationEvents: number;
  effectiveIndependentObservations: number;
  distinctSeasonsEvaluated: number;
  distinctVerifiedCropSeasonsEvaluated: number;
  distinctPlotsEvaluated: number;
  skillVsFrozenPersistence: number | null;
  spatialVerifiedCount: number;
  byChannel: Record<string, any> | null;
  blockReasons: string[];
}

export interface GeographicalGridLineageView {
  crs: string | null;
  extent: number[] | null;
  resolutionM: number | null;
  cellFootprintAreaM2: number | null;
  gridIdentityHash: string | null;
  geometryHash: string | null;
}

export interface InterventionIntelligenceView {
  evaluatedCount: number;
  anomalyCount: number;
  evaluatedInterventions: any[];
  detectedAnomalies: any[];
  structuredEventLifecyclesCount: number;
  byEpistemicClassification: Record<string, number> | null;
  epistemicDisclaimer: string;
}

export interface ControlledLearningView {
  status: string | null;
  executionMode: string | null;
  isFullSpatialEnsembleReplay: boolean;
  parametersUpdated: boolean;
  productionPromotionBlocked: boolean;
  eligibleSampleCount: number;
  candidateCrps: number | null;
  baselineCrps: number | null;
  knkfBlendWeight: number | null;
  datasetManifestHash: string | null;
  previousParameterHash: string | null;
  rollbackAvailable: boolean;
}

export interface WorldModelV1SummaryView {
  cropVerified: boolean;
  tenantVerified: boolean;
  tenantFreshDbVerified: boolean;
  tenantAuthorityTier: string | null;
  syntheticRejected: boolean;
  cropBadgeLabel: string | null;
  cropDeclarationAuthority: string | null;
  tenantLabel: string | null;
  tenantOwnershipSource: string | null;
  asOfCropLabel: string | null;
  physicalRegime: string | null;
  preKnownCycleUnknown: boolean;
  unknownMassPct: number | null;
  latestEoGroup: string | null;
  withheldReprocessedAfterK: number;
  cropChronologyHash: string | null;
  weatherLineageHash: string | null;
  observationLineageHash: string | null;
  inputManifestHash: string | null;
  crossLayerPriorVersion: string | null;
  prospectiveLedgerStatus: string | null;
  prospectiveLedgerIssuances: number;
  prospectiveLedgerScored: number;
  prospectiveLedgerVerifiedScores: number;
  prospectiveLedgerExpiredUnobserved: number;
  prospectiveLedgerEffectiveCycles: number;
  prospectiveLedgerScopeMode: string | null;
  prospectiveLedgerSqliteVerified: boolean;
  prospectiveLedgerWindowCounts: Record<string, number> | null;
  continuousQualification: ContinuousQualificationView | null;
  geographicalGridLineage: GeographicalGridLineageView | null;
  interventionIntelligence: InterventionIntelligenceView | null;
  controlledLearning: ControlledLearningView | null;
  availableForecastMapHorizons: ForecastMapHorizonSummary[];
  causalIntegrityGates: boolean | null;
  causalIntegrityGateDetails: Record<string, boolean> | null;
  epistemicDoctrine: string | null;
  causalInterventionStatus: string | null;
  exploratory36_90d: {
    n: number;
    skillVsPersistence: number | null;
    rmse: number | null;
    exploratoryOnly: boolean;
  } | null;
  primaryFailureCause: string | null;
  primaryFailureAction: string | null;
}

export interface SpatialPreviewCell {
  row: number;
  col: number;
  value: number | null;
  sigma: number | null;
  localResM: number | null;
  normalizedValue: number | null;
  normalizedSigma: number | null;
}

export interface SpatialCoverageAndUncertaintyView {
  mode: "forecast_map" | "historical_state_map" | "current_state_map";
  stateKey: string;
  surfaceType: string;
  horizonDays: number | null;
  targetValidTime: string | null;
  hasRasterGrid: boolean;
  rows: number;
  cols: number;
  validCellCount: number;
  totalCellCount: number;
  coveragePct: number;
  assimilatedObservationCount: number;
  daysSinceLastObservation: number | null;
  valueMean: number | null;
  valueMin: number | null;
  valueMax: number | null;
  sigmaMean: number | null;
  sigmaMax: number | null;
  localResolution: {
    effectiveM: number | null;
    minM: number | null;
    medianM: number | null;
    maxM: number | null;
    isSpatiallyVarying: boolean;
    edgeDegradedPixels: number;
    lowSupportPixels: number;
    highDispersionPixels: number;
  };
  suppressedReason: string | null;
  previewCells: SpatialPreviewCell[][];
}

export interface PhysicalDiagnosticExplanationItem {
  domain: string;
  tone: "good" | "warning" | "neutral" | "action";
  summary: string;
  evidenceBasis: string;
}

export interface PhysicalDiagnosticExplanationsView {
  headline: string;
  explanations: PhysicalDiagnosticExplanationItem[];
}

export interface IncrementalWorldlineUpdateResult {
  changed: boolean;
  newObservationsDelta: number;
  newScoredForecastsDelta: number;
  summaryMessage: string | null;
}

export function summarizeWorldModelV1View(payload: any): WorldModelV1SummaryView;

export function summarizeSpatialCoverageAndUncertainty(
  payload: any,
  activeStateKey?: string,
  activeForecastHorizonDays?: number | null,
  isHistoricalActive?: boolean,
): SpatialCoverageAndUncertaintyView | null;

export function buildPhysicalDiagnosticExplanations(
  payload: any,
  activeStateKey?: string,
): PhysicalDiagnosticExplanationsView | null;

export function detectIncrementalWorldlineUpdate(
  prevHead: any,
  nextHead: any,
): IncrementalWorldlineUpdateResult;

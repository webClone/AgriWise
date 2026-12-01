import type { BrowserRenderReceipt } from "./render-materialization";

export type SourcePolicy = "satellite" | "experimental" | "asmae_diagnostic" | "hybrid";

export const SOURCE_POLICIES: readonly SourcePolicy[];

export function normalizeSourcePolicy(
  value: unknown,
  fallback?: SourcePolicy,
): SourcePolicy;

export function buildLayer10RequestIdentity(input: {
  sequence: number;
  plotId: string;
  sourcePolicy: SourcePolicy;
  visualIntensity: number;
  experimental1m: boolean;
}): string;

export function buildRenderViewIdentity(input: {
  publicationId?: string | null;
  plotId?: string | null;
  sourcePolicy: SourcePolicy;
  mode: string;
  surfaceType?: string | null;
  surfaceId?: string | null;
  overlaySurfaceType?: string | null;
  overlaySurfaceId?: string | null;
  overlayEnabled: boolean;
}): string;

export function hasCompleteCommittedRenderIdentity(input: {
  publicationId?: string | null;
  snapshotId?: string | null;
  surfaceInventoryHash?: string | null;
  renderAuthorizationVersion?: string | null;
  surfaceId?: string | null;
}): boolean;

export function shouldRetainLastKnownGood<
  T extends { plot_id: string; surfaces: unknown[] },
>(previous: T | null, candidate: T, plotId: string): boolean;

export function isLatestLayer10Request(
  activeSequence: number,
  candidateSequence: number,
  aborted?: boolean,
): boolean;

export const ALL_CANONICAL_SCIENTIFIC_FLAGS: readonly string[];

export function validateAuthoritativeScientificValidation(
  validation?: Record<string, unknown> | null,
): {
  valid: boolean;
  all11FlagsPresent: boolean;
  missingFlags: string[];
  failedFlags: string[];
  flags: Record<string, unknown>;
};

export function classifyCanonicalHeadValidation(
  validation?: Record<string, unknown> | null,
): "valid" | "stale" | "corrupt";

export function resolveCompoundRenderAttribution(input: {
  baseRendered: boolean;
  overlayRendered: boolean;
  baseSourceLabel: string;
  baseAuthorityLabel: string;
}): { sourceLabel: string; authorityLabel: string };

export function browserRenderReceiptSignature(
  receipt?: BrowserRenderReceipt | null,
): string;

export type PublicationEnvelopeState =
  | "processing"
  | "withheld"
  | "completed_valid"
  | "completed_invalid"
  | "failed_expired";

export interface PublicationEnvelopeClassification {
  state: PublicationEnvelopeState;
  httpStatus: number;
  available: boolean;
  status: string;
  reason: string | null;
  terminal: boolean;
  shouldStopPolling: boolean;
  surfaceCount: number;
  admittedSceneCount: number;
  hasCompleteTemporalEnvelope: boolean;
}

export function classifyPublicationEnvelopeState(input?: {
  snapshot?: Record<string, unknown> | null;
  payload?: Record<string, unknown> | null;
  httpStatus?: number | null;
  workerState?: Record<string, unknown> | null;
  workerStatus?: string | null;
  validationState?: "valid" | "stale" | "corrupt" | null;
  [key: string]: unknown;
}): PublicationEnvelopeClassification;

export function shouldStopPublicationPolling(input?: {
  httpStatus?: number | null;
  ok?: boolean;
  body?: Record<string, unknown> | null;
  snapshot?: Record<string, unknown> | null;
  workerState?: Record<string, unknown> | null;
  workerStatus?: string | null;
  validationState?: "valid" | "stale" | "corrupt" | null;
  [key: string]: unknown;
}): boolean;

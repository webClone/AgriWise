export const SOURCE_POLICIES = Object.freeze([
  "satellite",
  "experimental",
  "asmae_diagnostic",
  "hybrid",
]);

export function normalizeSourcePolicy(value, fallback = "satellite") {
  if (SOURCE_POLICIES.includes(value)) return value;
  return SOURCE_POLICIES.includes(fallback) ? fallback : "satellite";
}

function normalizedIntensity(value) {
  const numeric = Number(value);
  return Number.isFinite(numeric) ? numeric.toFixed(2) : "0.40";
}

export function buildLayer10RequestIdentity({
  sequence,
  plotId,
  sourcePolicy,
  visualIntensity,
  experimental1m,
}) {
  return [
    "request:" + (Number(sequence) || 0),
    "plot:" + String(plotId || ""),
    "policy:" + normalizeSourcePolicy(sourcePolicy),
    "intensity:" + normalizedIntensity(visualIntensity),
    "experimental:" + (experimental1m === true ? "1" : "0"),
  ].join("|");
}

export function buildRenderViewIdentity({
  publicationId,
  plotId,
  sourcePolicy,
  mode,
  surfaceType,
  surfaceId,
  overlaySurfaceType,
  overlaySurfaceId,
  overlayEnabled,
}) {
  return [
    "publication:" + String(publicationId || "unpublished"),
    "plot:" + String(plotId || ""),
    "policy:" + normalizeSourcePolicy(sourcePolicy),
    "mode:" + String(mode || "canopy"),
    "base:" + String(surfaceType || "none"),
    "base-id:" + String(surfaceId || "none"),
    "overlay:" + (overlayEnabled === true ? String(overlaySurfaceType || "none") : "off"),
    "overlay-id:" + (overlayEnabled === true ? String(overlaySurfaceId || "none") : "off"),
  ].join("|");
}

export function hasCompleteCommittedRenderIdentity({
  publicationId,
  snapshotId,
  surfaceInventoryHash,
  renderAuthorizationVersion,
  surfaceId,
}) {
  return [
    publicationId,
    snapshotId,
    surfaceInventoryHash,
    renderAuthorizationVersion,
    surfaceId,
  ].every((value) => String(value || "").trim().length > 0);
}

export function shouldRetainLastKnownGood(previous, candidate, plotId) {
  return Array.isArray(candidate?.surfaces)
    && candidate.surfaces.length === 0
    && previous?.plot_id === plotId
    && Array.isArray(previous?.surfaces)
    && previous.surfaces.length > 0;
}

export function isLatestLayer10Request(activeSequence, candidateSequence, aborted = false) {
  return aborted !== true
    && Number(activeSequence) === Number(candidateSequence);
}

const CANONICAL_INTEGRITY_FLAGS = Object.freeze([
  "nodeValid",
  "publicationValid",
  "receiptValid",
  "inventoryValid",
  "bindingValid",
  "lineageValid",
]);

const CANONICAL_REPORTED_INTEGRITY_FLAGS = Object.freeze([
  "temporalBindingValid",
  "numericalBindingValid",
  "authorityAgreementValid",
  "replayReceiptValid",
  "nodeAgreementValid",
]);

const CANONICAL_CONTRACT_FLAGS = Object.freeze([
  "schemaValid",
  "contractValid",
  "publicationStatusValid",
]);

export const ALL_CANONICAL_SCIENTIFIC_FLAGS = Object.freeze([
  "nodeValid",
  "publicationValid",
  "receiptValid",
  "inventoryValid",
  "temporalBindingValid",
  "numericalBindingValid",
  "bindingValid",
  "lineageValid",
  "schemaValid",
  "contractValid",
  "publicationStatusValid",
]);

export function validateAuthoritativeScientificValidation(validation) {
  const flags = validation && typeof validation === "object" ? validation : {};
  const missing = ALL_CANONICAL_SCIENTIFIC_FLAGS.filter((key) => flags[key] === undefined);
  const failed = ALL_CANONICAL_SCIENTIFIC_FLAGS.filter((key) => flags[key] === false);
  return {
    valid: missing.length === 0 && failed.length === 0,
    all11FlagsPresent: missing.length === 0,
    missingFlags: missing,
    failedFlags: failed,
    flags,
  };
}

export function classifyCanonicalHeadValidation(validation) {
  const flags = validation && typeof validation === "object" ? validation : {};
  if (!CANONICAL_INTEGRITY_FLAGS.every((key) => flags[key] === true)) {
    return "corrupt";
  }
  // Enforce authoritative temporal, numerical, authority-agreement, and replay-receipt
  // integrity flags whenever reported so poisoned snapshots fail closed.
  if (
    flags.temporalBindingValid === false
    || flags.numericalBindingValid === false
    || (flags.authorityAgreementValid !== undefined && flags.authorityAgreementValid !== true)
    || (flags.replayReceiptValid !== undefined && flags.replayReceiptValid !== true)
    || (flags.nodeAgreementValid !== undefined && flags.nodeAgreementValid !== true)
  ) {
    return "corrupt";
  }
  if (!CANONICAL_CONTRACT_FLAGS.every((key) => flags[key] === true)) {
    return "stale";
  }
  return "valid";
}

export function resolveCompoundRenderAttribution({
  baseRendered,
  overlayRendered,
  baseSourceLabel,
  baseAuthorityLabel,
}) {
  if (!baseRendered) {
    return { sourceLabel: "NO COMMITTED RASTER", authorityLabel: "No committed raster" };
  }
  if (overlayRendered) {
    return {
      sourceLabel: `${baseSourceLabel} + EXPERIMENTAL`,
      authorityLabel: `${baseAuthorityLabel} · experimental scouting overlay`,
    };
  }
  return { sourceLabel: baseSourceLabel, authorityLabel: baseAuthorityLabel };
}

function materializationSignature(materialization) {
  const receipt = materialization?.receipt;
  return JSON.stringify({
    status: materialization?.status || null,
    surfaceType: materialization?.surfaceType || null,
    policy: materialization?.policy || null,
    mode: materialization?.mode || null,
    role: materialization?.role || null,
    reason: materialization?.reason || null,
    layerId: materialization?.layerId || null,
    gridBounds: materialization?.gridBounds || null,
    gridWidth: materialization?.gridWidth ?? null,
    gridHeight: materialization?.gridHeight ?? null,
    surfaceId: materialization?.surfaceId || null,
    receipt: receipt ? {
      publicationId: receipt.publicationId || null,
      sourceId: receipt.sourceId || null,
      layerId: receipt.layerId || null,
      renderKind: receipt.renderKind || null,
      mapInstanceId: receipt.mapInstanceId || null,
      snapshotId: receipt.snapshotId || null,
      surfaceInventoryHash: receipt.surfaceInventoryHash || null,
      renderAuthorizationVersion: receipt.renderAuthorizationVersion || null,
      surfaceId: receipt.surfaceId || null,
    } : null,
  });
}

export function browserRenderReceiptSignature(receipt) {
  if (!receipt) return "none";
  return JSON.stringify({
    viewIdentity: receipt.viewIdentity || null,
    publicationId: receipt.publicationId || null,
    surfaceInventoryHash: receipt.surfaceInventoryHash || null,
    renderAuthorizationVersion: receipt.renderAuthorizationVersion || null,
    base: materializationSignature(receipt.baseMaterialization),
    overlay: materializationSignature(receipt.overlayMaterialization),
    hybridOverlays: Array.isArray(receipt.hybridOverlayMaterializations)
      ? receipt.hybridOverlayMaterializations.map(materializationSignature)
      : [],
  });
}

const TERMINAL_FAILURE_WORKER_STATUSES = new Set([
  "failed",
  "superseded",
  "expired",
  "error",
  "cancelled",
]);

const ACTIVE_WORKER_STATUSES = new Set([
  "queued",
  "running",
  "in_progress",
  "generating",
  "pending",
  "completed_reintegration_pending",
  "stalled",
]);

const TERMINAL_HTTP_STATUSES = new Set([400, 401, 403, 404, 409, 422]);

function nonEmptyString(value) {
  if (typeof value !== "string") return "";
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : "";
}

function finiteCount(value) {
  const num = Number(value);
  return Number.isFinite(num) && num > 0 ? num : 0;
}

function extractWorkerStatus(input, envelope, workerState) {
  const candidates = [
    input?.workerStatus,
    workerState?.workerState?.status,
    workerState?.durable_job?.status,
    workerState?.asmae_job?.status,
    workerState?.status,
    envelope?.workerState?.workerState?.status,
    envelope?.workerState?.durable_job?.status,
    envelope?.workerState?.asmae_job?.status,
    envelope?.workerState?.status,
    envelope?.durable_job?.status,
    envelope?.asmae_job?.status,
  ];
  for (const candidate of candidates) {
    const normalized = String(candidate || "").trim().toLowerCase();
    if (normalized) return normalized;
  }
  const envelopeStatus = String(envelope?.status || "").trim().toLowerCase();
  if (
    TERMINAL_FAILURE_WORKER_STATUSES.has(envelopeStatus)
    || ACTIVE_WORKER_STATUSES.has(envelopeStatus)
  ) {
    return envelopeStatus;
  }
  return "";
}

/**
 * Classifies an upstream canonical publication snapshot or `/surfaces/latest` response
 * into one of the five publication envelope states without synthesizing timestamps:
 *   - processing
 *   - withheld
 *   - completed_valid
 *   - completed_invalid
 *   - failed_expired
 */
export function classifyPublicationEnvelopeState(input = {}) {
  const isWrapped = Boolean(
    input
    && typeof input === "object"
    && (
      "snapshot" in input
      || "payload" in input
      || "httpStatus" in input
      || "workerState" in input
      || "validationState" in input
      || "workerStatus" in input
    )
  );
  const envelope = isWrapped ? (input.snapshot ?? {}) : (input ?? {});
  const payload = isWrapped
    ? (input.payload ?? envelope?.frontend_payload ?? envelope)
    : (envelope?.frontend_payload ?? envelope);
  const workerState = input?.workerState ?? envelope?.workerState ?? null;
  const httpStatus = typeof input?.httpStatus === "number" ? input.httpStatus : null;
  const workerStatus = extractWorkerStatus(input, envelope, workerState);

  const rawSurfaces = Array.isArray(payload?.surfaces)
    ? payload.surfaces
    : Array.isArray(payload?.surface_pack)
      ? payload.surface_pack
      : Array.isArray(envelope?.surfaces)
        ? envelope.surfaces
        : Array.isArray(envelope?.surfaceGrids)
          ? envelope.surfaceGrids
          : [];
  const surfaceCount = rawSurfaces.length;

  const sentinelProof =
    payload?.asmae_proof?.sentinel_proof
    || envelope?.asmae_proof?.sentinel_proof
    || {};
  const s1Count = finiteCount(sentinelProof?.s1_real_scene_count);
  const s2Count = finiteCount(sentinelProof?.s2_real_scene_count);
  const proxyCount = finiteCount(sentinelProof?.proxy_scene_count);
  const admittedSceneCount = s1Count + s2Count + proxyCount;

  const publishedAt =
    nonEmptyString(envelope?.published_at)
    || nonEmptyString(payload?.published_at)
    || nonEmptyString(payload?.publishedAt)
    || nonEmptyString(envelope?.recorded_at);
  const evidenceCutoffAt =
    nonEmptyString(envelope?.evidence_cutoff_at)
    || nonEmptyString(payload?.evidence_cutoff_at)
    || nonEmptyString(payload?.evidenceCutoffAt);

  let observationWindow =
    envelope?.observation_window
    || payload?.observation_window
    || payload?.observationWindow
    || null;
  if (
    (!observationWindow || !nonEmptyString(observationWindow?.start) || !nonEmptyString(observationWindow?.end))
    && Array.isArray(payload?.source_window)
    && payload.source_window.length >= 2
    && payload.source_window[0]
    && payload.source_window[1]
  ) {
    observationWindow = {
      start: String(payload.source_window[0]),
      end: String(payload.source_window[1]),
    };
  }
  const obsStart = nonEmptyString(observationWindow?.start);
  const obsEnd = nonEmptyString(observationWindow?.end);
  const hasCompleteTemporalEnvelope = Boolean(
    publishedAt && evidenceCutoffAt && obsStart && obsEnd,
  );

  if (
    httpStatus === 409
    || envelope?.reason === "canonical_head_validation_failed"
    || envelope?.status === "quarantined"
  ) {
    return {
      state: "failed_expired",
      httpStatus: httpStatus ?? 409,
      available: false,
      status: envelope?.status || "failed",
      reason: envelope?.reason || "canonical_head_validation_failed",
      terminal: true,
      shouldStopPolling: true,
      surfaceCount,
      admittedSceneCount,
      hasCompleteTemporalEnvelope,
    };
  }

  if (
    httpStatus === 422
    || envelope?.status === "invalid_envelope"
    || envelope?.reason === "publication_identity_temporal_envelope_missing"
  ) {
    return {
      state: "completed_invalid",
      httpStatus: 422,
      available: false,
      status: "invalid_envelope",
      reason: "publication_identity_temporal_envelope_missing",
      terminal: true,
      shouldStopPolling: true,
      surfaceCount,
      admittedSceneCount,
      hasCompleteTemporalEnvelope,
    };
  }

  if (httpStatus !== null && [400, 401, 403, 404].includes(httpStatus)) {
    return {
      state: "failed_expired",
      httpStatus,
      available: false,
      status: envelope?.status || "failed",
      reason: envelope?.reason || `http_${httpStatus}`,
      terminal: true,
      shouldStopPolling: true,
      surfaceCount,
      admittedSceneCount,
      hasCompleteTemporalEnvelope,
    };
  }

  if (TERMINAL_FAILURE_WORKER_STATUSES.has(workerStatus)) {
    const normalizedStatus = workerStatus === "expired"
      ? "expired"
      : workerStatus === "superseded"
        ? "superseded"
        : "failed";
    return {
      state: "failed_expired",
      httpStatus: httpStatus ?? 200,
      available: false,
      status: normalizedStatus,
      reason:
        nonEmptyString(envelope?.reason)
        || nonEmptyString(workerState?.reason)
        || `worker_${normalizedStatus}`,
      terminal: true,
      shouldStopPolling: true,
      surfaceCount,
      admittedSceneCount,
      hasCompleteTemporalEnvelope,
    };
  }

  if (
    envelope?.status === "withheld"
    || envelope?.reason === "awaiting_scientific_admission"
  ) {
    return {
      state: "withheld",
      httpStatus: 200,
      available: false,
      status: "withheld",
      reason: "awaiting_scientific_admission",
      terminal: true,
      shouldStopPolling: true,
      surfaceCount,
      admittedSceneCount,
      hasCompleteTemporalEnvelope,
    };
  }

  const hasSnapshotPayload = Boolean(
    envelope?.frontend_payload
    || nonEmptyString(envelope?.snapshot_id)
    || nonEmptyString(envelope?.intelligence_snapshot_id)
    || Array.isArray(payload?.surfaces)
    || Array.isArray(payload?.surface_pack)
    || Array.isArray(envelope?.surfaces)
    || Boolean(payload?.asmae_proof)
    || Boolean(envelope?.asmae_proof)
    || publishedAt
    || evidenceCutoffAt
    || (obsStart && obsEnd)
  );

  if (
    !hasSnapshotPayload
    && (
      ACTIVE_WORKER_STATUSES.has(workerStatus)
      || envelope?.status === "generating"
      || (envelope?.available === false && envelope?.terminal !== true)
    )
  ) {
    return {
      state: "processing",
      httpStatus: 200,
      available: false,
      status: "generating",
      reason: nonEmptyString(envelope?.reason) || "canonical_head_not_published",
      terminal: false,
      shouldStopPolling: false,
      surfaceCount,
      admittedSceneCount,
      hasCompleteTemporalEnvelope,
    };
  }

  let validationState = input?.validationState || null;
  if (!validationState) {
    const hasValidationObject = Boolean(
      envelope?.validation
      && typeof envelope.validation === "object"
      && Object.keys(envelope.validation).length > 0,
    );
    validationState = hasValidationObject
      ? classifyCanonicalHeadValidation(envelope.validation)
      : "valid";
  }

  if (validationState === "corrupt") {
    return {
      state: "failed_expired",
      httpStatus: 409,
      available: false,
      status: "failed",
      reason: "canonical_head_validation_failed",
      terminal: true,
      shouldStopPolling: true,
      surfaceCount,
      admittedSceneCount,
      hasCompleteTemporalEnvelope,
    };
  }

  if (validationState === "stale") {
    return {
      state: "processing",
      httpStatus: 200,
      available: false,
      status: "stale",
      reason: nonEmptyString(envelope?.reason) || "canonical_head_schema_stale",
      terminal: false,
      shouldStopPolling: false,
      surfaceCount,
      admittedSceneCount,
      hasCompleteTemporalEnvelope,
    };
  }

  if (hasCompleteTemporalEnvelope && validationState === "valid") {
    return {
      state: "completed_valid",
      httpStatus: 200,
      available: true,
      status: "fresh",
      reason: null,
      terminal: true,
      shouldStopPolling: true,
      surfaceCount,
      admittedSceneCount,
      hasCompleteTemporalEnvelope,
    };
  }

  if (surfaceCount === 0 && admittedSceneCount === 0 && !evidenceCutoffAt) {
    return {
      state: "withheld",
      httpStatus: 200,
      available: false,
      status: "withheld",
      reason: "awaiting_scientific_admission",
      terminal: true,
      shouldStopPolling: true,
      surfaceCount,
      admittedSceneCount,
      hasCompleteTemporalEnvelope,
    };
  }

  return {
    state: "completed_invalid",
    httpStatus: 422,
    available: false,
    status: "invalid_envelope",
    reason: "publication_identity_temporal_envelope_missing",
    terminal: true,
    shouldStopPolling: true,
    surfaceCount,
    admittedSceneCount,
    hasCompleteTemporalEnvelope,
  };
}

/**
 * Returns true when bounded publication polling must terminate immediately
 * without additional retries (terminal HTTP status, withheld admission,
 * malformed envelope, completed valid head, or failed/superseded/expired worker).
 */
export function shouldStopPublicationPolling(input = {}) {
  const httpStatus = typeof input?.httpStatus === "number" ? input.httpStatus : null;
  if (httpStatus !== null && TERMINAL_HTTP_STATUSES.has(httpStatus)) {
    return true;
  }
  const body = input?.body ?? input?.snapshot ?? input ?? {};
  if (
    body?.terminal === true
    || body?.status === "withheld"
    || body?.status === "invalid_envelope"
    || body?.reason === "awaiting_scientific_admission"
    || body?.reason === "publication_identity_temporal_envelope_missing"
    || body?.reason === "canonical_head_validation_failed"
  ) {
    return true;
  }
  const workerStatus = extractWorkerStatus(
    input,
    body,
    input?.workerState ?? body?.workerState ?? null,
  );
  if (TERMINAL_FAILURE_WORKER_STATUSES.has(workerStatus)) {
    return true;
  }
  const classification = classifyPublicationEnvelopeState({
    httpStatus: httpStatus ?? undefined,
    snapshot: body,
    workerState: input?.workerState,
    workerStatus: input?.workerStatus,
    validationState: input?.validationState,
  });
  return classification.shouldStopPolling === true;
}

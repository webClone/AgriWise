/**
 * V45-Gate1-BFF-UI-Authority Qualification & Adversarial Tests
 * Covers CG-G0-01, CG-G0-03, CG-G0-04, V45-M, V45-N across all 7 owned source files.
 */
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import * as nodeModule from "node:module";
import ts from "typescript";
import {
  ALL_CANONICAL_SCIENTIFIC_FLAGS,
  classifyCanonicalHeadValidation,
} from "../../src/lib/agribrain/layer10-request-state.mjs";

const root = process.cwd();
const read = (relPath) => readFileSync(path.join(root, relPath), "utf8");

function transpileCjs(source) {
  return ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  }).outputText;
}

function loadTsModule(relPath, customRequire = () => ({})) {
  const source = read(relPath);
  const compiled = transpileCjs(source);
  const mod = { exports: {} };
  const fn = new Function("exports", "require", "module", "__filename", "__dirname", compiled);
  fn(mod.exports, customRequire, mod, path.join(root, relPath), path.dirname(path.join(root, relPath)));
  return mod.exports;
}

const VALID_11 = Object.fromEntries(
  ALL_CANONICAL_SCIENTIFIC_FLAGS.map((flag) => [flag, true]),
);

// =============================================================================
// 1. layer10-request-state.mjs: authorityAgreementValid & replayReceiptValid
// =============================================================================
test("Gate1 (1): classifyCanonicalHeadValidation fails closed on authorityAgreementValid / replayReceiptValid / nodeAgreementValid", () => {
  assert.equal(
    classifyCanonicalHeadValidation({
      ...VALID_11,
      authorityAgreementValid: true,
      replayReceiptValid: true,
      nodeAgreementValid: true,
    }),
    "valid",
  );

  for (const poisonedFlag of [
    { authorityAgreementValid: false },
    { authorityAgreementValid: null },
    { replayReceiptValid: false },
    { replayReceiptValid: null },
    { nodeAgreementValid: false },
    { nodeAgreementValid: null },
  ]) {
    assert.equal(
      classifyCanonicalHeadValidation({
        ...VALID_11,
        authorityAgreementValid: true,
        replayReceiptValid: true,
        nodeAgreementValid: true,
        ...poisonedFlag,
      }),
      "corrupt",
      `Expected corrupt for poisoned flag ${JSON.stringify(poisonedFlag)}`,
    );
  }
});

// =============================================================================
// 2. source-policy-display-resolver.ts: no asmae_diagnostic short-circuit
// =============================================================================
test("Gate1 (2): source-policy-display-resolver requires explicit proof/authority and never short-circuits asmae_diagnostic", () => {
  const pixelAuth = {
    resolvePixelInspectorCapabilities: () => ({
      canSamplePixel: true,
      canInterpretForScouting: false,
      canInterpretDiagnostically: false,
      canUseForPrescription: false,
    }),
  };
  const resolver = loadTsModule("src/lib/agribrain/source-policy-display-resolver.ts", (id) => {
    if (id.includes("pixel-inspector-authority")) return pixelAuth;
    return {};
  });

  const makeSurface = (type, realAsmae = true) => ({
    type,
    semantic_type: type,
    values: [[0.4, 0.5], [0.6, 0.7]],
    grounding_class: "RASTER_GROUNDED",
    provenance: { real_asmae_evidence: realAsmae, spatial_posterior_available: realAsmae },
  });

  const authFor = (policy, mode, surfaceType, authorized = true) => ({
    [policy]: {
      [mode]: {
        base: {
          [surfaceType]: {
            surfaceType,
            policy,
            mode,
            role: "base",
            authorized,
            renderKind: "full_raster",
            reason: authorized ? "ok" : "denied",
            proofRequired: [],
            proofPresent: [],
          },
        },
      },
    },
  });

  // Without accepted_update_count in state_support_ledger, asmae_diagnostic MUST NOT select CANOPY_ASMAE_VIGOR
  const noProofCanopy = resolver.resolveSourcePolicyDisplay({
    surfaces: [makeSurface("CANOPY_ASMAE_VIGOR"), makeSurface("NDVI_CLEAN", false)],
    requestedPolicy: "asmae_diagnostic",
    activeMode: "canopy",
    asmaeEvidenceState: { spatial_posterior_available: true, real_asmae_evidence: true },
    asmae_proof: { state_support_ledger: { vigor: { accepted_update_count: 0 } } },
    renderAuthorizations: {
      asmae_diagnostic: {
        canopy: {
          base: {
            CANOPY_ASMAE_VIGOR: { surfaceType: "CANOPY_ASMAE_VIGOR", policy: "asmae_diagnostic", mode: "canopy", role: "base", authorized: true, renderKind: "full_raster", reason: "ok", proofRequired: [], proofPresent: [] },
            NDVI_CLEAN: { surfaceType: "NDVI_CLEAN", policy: "asmae_diagnostic", mode: "canopy", role: "base", authorized: true, renderKind: "full_raster", reason: "ok", proofRequired: [], proofPresent: [] },
          },
        },
      },
    },
  });
  assert.equal(noProofCanopy.activeSurfaceType, "NDVI_CLEAN");

  // Without proof, uncertainty mode also MUST NOT select ASMAE_POSTERIOR_CONCENTRATION
  const noProofUncertainty = resolver.resolveSourcePolicyDisplay({
    surfaces: [makeSurface("ASMAE_POSTERIOR_CONCENTRATION"), makeSurface("DATA_RELIABILITY", false)],
    requestedPolicy: "asmae_diagnostic",
    activeMode: "uncertainty",
    asmaeEvidenceState: { spatial_posterior_available: true, real_asmae_evidence: true },
    asmae_proof: { state_support_ledger: {}, bma_proof: { production_bma_valid: false } },
    renderAuthorizations: {
      asmae_diagnostic: {
        uncertainty: {
          base: {
            ASMAE_POSTERIOR_CONCENTRATION: { surfaceType: "ASMAE_POSTERIOR_CONCENTRATION", policy: "asmae_diagnostic", mode: "uncertainty", role: "base", authorized: true, renderKind: "full_raster", reason: "ok", proofRequired: [], proofPresent: [] },
            DATA_RELIABILITY: { surfaceType: "DATA_RELIABILITY", policy: "asmae_diagnostic", mode: "uncertainty", role: "base", authorized: true, renderKind: "full_raster", reason: "ok", proofRequired: [], proofPresent: [] },
          },
        },
      },
    },
  });
  assert.equal(noProofUncertainty.activeSurfaceType, "DATA_RELIABILITY");

  // With explicit vigor proof, CANOPY_ASMAE_VIGOR IS selected
  const withProofCanopy = resolver.resolveSourcePolicyDisplay({
    surfaces: [makeSurface("CANOPY_ASMAE_VIGOR"), makeSurface("NDVI_CLEAN", false)],
    requestedPolicy: "asmae_diagnostic",
    activeMode: "canopy",
    asmaeEvidenceState: { spatial_posterior_available: true, real_asmae_evidence: true },
    asmae_proof: { state_support_ledger: { vigor: { accepted_update_count: 3 } } },
    renderAuthorizations: authFor("asmae_diagnostic", "canopy", "CANOPY_ASMAE_VIGOR", true),
  });
  assert.equal(withProofCanopy.activeSurfaceType, "CANOPY_ASMAE_VIGOR");

  // Explicit evidence denial overrides stale surface provenance
  const deniedByEvidence = resolver.resolveSourcePolicyDisplay({
    surfaces: [makeSurface("CANOPY_ASMAE_VIGOR", true), makeSurface("NDVI_CLEAN", false)],
    requestedPolicy: "asmae_diagnostic",
    activeMode: "canopy",
    asmaeEvidenceState: {
      state: "unavailable",
      spatial_posterior_available: false,
      real_asmae_evidence: false,
      composite_advisory_allowed: false,
      reason: "test_override_blocked_in_production",
    },
    asmae_proof: { state_support_ledger: { vigor: { accepted_update_count: 3 } } },
    renderAuthorizations: {
      asmae_diagnostic: {
        canopy: {
          base: {
            CANOPY_ASMAE_VIGOR: { surfaceType: "CANOPY_ASMAE_VIGOR", policy: "asmae_diagnostic", mode: "canopy", role: "base", authorized: true, renderKind: "full_raster", reason: "ok", proofRequired: [], proofPresent: [] },
            NDVI_CLEAN: { surfaceType: "NDVI_CLEAN", policy: "asmae_diagnostic", mode: "canopy", role: "base", authorized: true, renderKind: "full_raster", reason: "ok", proofRequired: [], proofPresent: [] },
          },
        },
      },
    },
  });
  assert.equal(deniedByEvidence.activeSurfaceType, "NDVI_CLEAN");
});

// =============================================================================
// 3. useLayer10.ts: demote ALL nested flags on test_override in production
// =============================================================================
test("Gate1 (3): useLayer10 demotes all top-level and nested flags when test_override=true and !isTestFixtureActive", () => {
  const src = read("src/hooks/useLayer10.ts");
  const start = src.indexOf("// 4. ASMAE evidence state (needed by resolver)");
  const end = src.indexOf("// 5. Authoritative display state via resolver", start);
  assert.ok(start >= 0 && end > start, "missing asmae_evidence_state block in useLayer10.ts");

  const block = ts.transpileModule(src.slice(start, end), {
    compilerOptions: { module: ts.ModuleKind.None, target: ts.ScriptTarget.ES2022 },
  }).outputText;

  const evalEvidenceState = (data, isTestFixtureActive) =>
    new Function("data", "isTestFixtureActive", "useMemo", `${block}\nreturn asmae_evidence_state;`)(
      data,
      isTestFixtureActive,
      (fn) => fn(),
    );

  const poisoned = {
    asmae_evidence_state: {
      test_override: true,
      state: "full_scene_stack",
      state_update_allowed: true,
      prescription_driver_allowed: true,
      scientific_surface_allowed: true,
      visualization_allowed: true,
      composite_advisory_allowed: true,
      real_asmae_evidence: true,
      spatial_posterior_available: true,
      visual_fusion_allowed: true,
      current_1m_approval_allowed: true,
      diagnostic_only: false,
      production_usable: true,
      capabilities: {
        state_update_allowed: true,
        prescription_driver_allowed: true,
        scientific_surface_allowed: true,
        visualization_allowed: true,
        composite_advisory_allowed: true,
        real_asmae_evidence: true,
        spatial_posterior_available: true,
        visual_fusion_allowed: true,
        current_1m_approval_allowed: true,
        diagnostic_only: false,
        production_usable: true,
      },
    },
  };

  const demoted = evalEvidenceState(poisoned, false);
  assert.equal(demoted.state, "unavailable");
  assert.equal(demoted.reason, "test_override_blocked_in_production");
  for (const falseFlag of [
    "state_update_allowed",
    "prescription_driver_allowed",
    "scientific_surface_allowed",
    "visualization_allowed",
    "composite_advisory_allowed",
    "real_asmae_evidence",
    "spatial_posterior_available",
    "visual_fusion_allowed",
    "current_1m_approval_allowed",
    "production_usable",
  ]) {
    assert.equal(demoted[falseFlag], false, `top-level ${falseFlag} must be false`);
    assert.equal(demoted.capabilities[falseFlag], false, `nested ${falseFlag} must be false`);
  }
  assert.equal(demoted.diagnostic_only, true);
  assert.equal(demoted.capabilities.diagnostic_only, true);

  // When fixture is explicitly active, flags are preserved
  const fixtureActive = evalEvidenceState(poisoned, true);
  assert.equal(fixtureActive.real_asmae_evidence, true);
  assert.equal(fixtureActive.production_usable, true);
});

// =============================================================================
// 4. parcel-assessment-contract.ts: placeholder geometry hashes & no tenant/farm fallback
// =============================================================================
test("Gate1 (4): parcel-assessment-contract.ts rejects placeholder geometry hashes and forbids tenant/farm fallback", () => {
  const contractTs = loadTsModule("src/lib/agribrain/parcel-assessment-contract.ts", (id) => {
    if (id === "crypto") return nodeModule.createRequire(import.meta.url)("crypto");
    return {};
  });

  const validGeomHash = contractTs.computeGeometryHash({
    type: "Polygon",
    coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]],
  });

  const baseIdentity = {
    tenantId: "tenant-a",
    farmId: "farm-a",
    plotId: "plot-a",
    cropCycleId: "cycle-1",
    publicationId: "pub-1",
    runId: "run-1",
    snapshotId: "snap-1",
    geometryHash: validGeomHash,
    observationWindow: { start: "2026-10-01T00:00:00Z", end: "2026-10-10T00:00:00Z" },
    evidenceCutoffAt: "2026-10-11T00:00:00Z",
    publishedAt: "2026-10-12T00:00:00Z",
    publicationReceiptHash: "abcdef1234567890",
    receiptHash: "abcdef1234567890",
    contractVersion: contractTs.PARCEL_ASSESSMENT_CONTRACT_VERSION,
  };

  assert.equal(contractTs.validateAssessmentIdentity(baseIdentity).valid, true);

  const placeholders = [
    "empty_geometry",
    "empty_geom_hash",
    "f750290c",
    "g1",
    "e1",
    "UNKNOWN_GEO",
    "missing",
    "default_geom",
    "default",
    "sha256:f750290c",
    "sha256:UNKNOWN_GEO",
  ];
  for (const ph of placeholders) {
    const res = contractTs.validateAssessmentIdentity({ ...baseIdentity, geometryHash: ph });
    assert.equal(res.valid, false, `Placeholder geometry hash '${ph}' must be rejected`);
    assert.ok(res.errors.includes("geometryHash_required"));
  }

  // Must NOT fall back to options.tenantId / options.farmId when backend omits tenant_id / farm_id
  const basePub = {
    plot_id: "plot-a",
    crop_cycle_id: "cycle-1",
    publication_id: "pub-1",
    publication_run_id: "run-1",
    intelligence_snapshot_id: "snap-1",
    geometry_hash: validGeomHash,
    observation_window: { start: "2026-10-01T00:00:00Z", end: "2026-10-10T00:00:00Z" },
    evidence_cutoff_at: "2026-10-11T00:00:00Z",
    published_at: "2026-10-12T00:00:00Z",
    canonical_publication_receipt_hash: "abcdef1234567890",
    surfaces: [],
  };

  assert.throws(
    () => contractTs.canonicalPublicationToAssessment(basePub, "plot-a", { tenantId: "tenant-a", farmId: "farm-a" }),
    /tenantId_required/,
  );
  assert.throws(
    () => contractTs.canonicalPublicationToAssessment({ ...basePub, tenant_id: "tenant-a" }, "plot-a", { tenantId: "tenant-a", farmId: "farm-a" }),
    /farmId_required/,
  );
  assert.throws(
    () => contractTs.canonicalPublicationToAssessment(
      { ...basePub, tenant_id: "tenant-other", farm_id: "farm-a" },
      "plot-a",
      { tenantId: "tenant-a", farmId: "farm-a" },
    ),
    /tenant_scope_mismatch/,
  );
});

// =============================================================================
// 5. surfaces/latest/route.ts: fail closed on tenant/farm/geometry mismatch
// =============================================================================
test("Gate1 (5): surfaces/latest fails closed on tenant/farm/geometry mismatch and never substitutes tenantId/farmId", async () => {
  const { classifyPublicationEnvelopeState } = await import(
    "../../src/lib/agribrain/layer10-request-state.mjs"
  );
  const routeSource = read("src/app/api/agribrain/surfaces/latest/route.ts");
  const startIdx = routeSource.indexOf("function buildDefaultAsmaeProof()");
  assert.ok(startIdx >= 0);
  const stripped = routeSource
    .slice(startIdx)
    .replace(/export async function GET\(/, "async function GET(")
    .replace(/export async function POST\(/, "async function POST(");
  const transpiled = ts.transpileModule(stripped, {
    compilerOptions: { module: ts.ModuleKind.None, target: ts.ScriptTarget.ES2022 },
  }).outputText;

  const buildHandler = (snapJson) => {
    const fetchCalls = [];
    const handlers = new Function(
      "NextResponse",
      "authorizePlot",
      "buildSignedInternalHeaders",
      "classifyCanonicalHeadValidation",
      "classifyPublicationEnvelopeState",
      "fetch",
      transpiled + "\nreturn { GET, POST };",
    )(
      { json: (body, opts = {}) => ({ body, status: opts.status ?? 200 }) },
      async (plotId) => ({
        status: 200,
        userId: "tenant-auth",
        plot: { id: plotId, farmId: "farm-auth", farm: { userId: "tenant-auth" } },
      }),
      (...args) => ({ "x-signed-args": JSON.stringify(args) }),
      classifyCanonicalHeadValidation,
      classifyPublicationEnvelopeState,
      async (url, opts) => {
        fetchCalls.push({ url, opts });
        return { ok: true, status: 200, json: async () => snapJson };
      },
    );
    return { ...handlers, fetchCalls };
  };

  const makePost = (body) => ({
    method: "POST",
    nextUrl: { searchParams: new URLSearchParams() },
    json: async () => body,
  });

  const validSnap = {
    snapshot_id: "snap-1",
    tenant_id: "tenant-auth",
    farm_id: "farm-auth",
    plot_id: "plot-1",
    geometry_hash: "sha256:geom111",
    published_at: "2026-11-30T20:00:00Z",
    evidence_cutoff_at: "2026-11-29T10:00:00Z",
    observation_window: { start: "2026-11-01T00:00:00Z", end: "2026-11-30T00:00:00Z" },
    validation: { ...VALID_11, authorityAgreementValid: true, replayReceiptValid: true },
    frontend_payload: {
      plot_id: "plot-1",
      surfaces: [{ surface_id: "s1", surface_type: "NDVI_CLEAN" }],
      asmae_proof: { sentinel_proof: { s1_real_scene_count: 0, s2_real_scene_count: 2, proxy_scene_count: 0 } },
    },
  };

  // Exact snapshotId read with tenant mismatch -> 403
  const rTenantMismatch = await buildHandler({ ...validSnap, tenant_id: "tenant-foreign" })
    .POST(makePost({ plotId: "plot-1", snapshotId: "snap-1" }));
  assert.equal(rTenantMismatch.status, 403);

  // Exact snapshotId read with omitted tenant_id -> 403
  const noTenantSnap = { ...validSnap };
  delete noTenantSnap.tenant_id;
  const rTenantMissing = await buildHandler(noTenantSnap)
    .POST(makePost({ plotId: "plot-1", snapshotId: "snap-1" }));
  assert.equal(rTenantMissing.status, 403);

  // Exact snapshotId read with farm mismatch -> 403
  const rFarmMismatch = await buildHandler({ ...validSnap, farm_id: "farm-foreign" })
    .POST(makePost({ plotId: "plot-1", snapshotId: "snap-1" }));
  assert.equal(rFarmMismatch.status, 403);

  // Exact snapshotId read with geometry_hash mismatch -> 409
  const rGeomMismatch = await buildHandler({ ...validSnap, geometry_hash: "sha256:geom222" })
    .POST(makePost({ plotId: "plot-1", snapshotId: "snap-1", geometryHash: "sha256:geom111" }));
  assert.equal(rGeomMismatch.status, 409);

  // Non-exact read with omitted tenant_id/farm_id MUST NOT substitute tenantId/authorizedPlot.farmId
  const noScopeSnap = { ...validSnap };
  delete noScopeSnap.tenant_id;
  delete noScopeSnap.farm_id;
  const rNoScope = await buildHandler(noScopeSnap).POST(makePost({ plotId: "plot-1" }));
  assert.equal(rNoScope.status, 200);
  assert.equal(rNoScope.body.tenant_id, null);
  assert.equal(rNoScope.body.farm_id, null);

  // Non-exact read with mismatched tenant_id -> 403
  const rNonExactForeign = await buildHandler({ ...validSnap, tenant_id: "tenant-foreign" })
    .POST(makePost({ plotId: "plot-1" }));
  assert.equal(rNonExactForeign.status, 403);

  // Non-exact read forwards geometry_hash, valid_time, knowledge_cutoff_time query params
  const hQuery = buildHandler(validSnap);
  const rOk = await hQuery.POST(makePost({
    plotId: "plot-1",
    geometryHash: "sha256:geom111",
    validTime: "2026-11-29T00:00:00Z",
    knowledgeCutoffTime: "2026-11-30T00:00:00Z",
  }));
  assert.equal(rOk.status, 200);
  assert.match(hQuery.fetchCalls[0].url, /geometry_hash=/);
  assert.match(hQuery.fetchCalls[0].url, /valid_time=/);
  assert.match(hQuery.fetchCalls[0].url, /knowledge_cutoff_time=/);
});

// =============================================================================
// 6. run/route.ts: canonical execution key, Prisma isolation, requestedSourcePolicy
// =============================================================================
test("Gate1 (6): run/route.ts scopes buildCanonicalExecutionKey, isolates intelligenceSnapshot queries/updates, and preserves requestedSourcePolicy", async () => {
  const src = read("src/app/api/agribrain/run/route.ts");

  const keyStart = src.indexOf("function buildCanonicalExecutionKey(");
  const keyEnd = src.indexOf("async function executeRun(", keyStart);
  assert.ok(keyStart >= 0 && keyEnd > keyStart);
  const keyJs = transpileCjs(src.slice(keyStart, keyEnd));
  const buildKey = new Function(
    "crypto", "SURFACES_SCHEMA_VERSION",
    `${keyJs}\nreturn buildCanonicalExecutionKey;`,
  )(nodeModule.createRequire(import.meta.url)("crypto"), "2026-v1");

  const baseScope = {
    tenantId: "tenant-1",
    geometryHash: "sha256:g111",
    cropCycleId: "cycle-1",
    validTime: "2026-11-20T00:00:00Z",
    knowledgeCutoffTime: "2026-11-21T00:00:00Z",
  };
  const kBase = buildKey("plot-1", "farm-1", { plotId: "plot-1", mode: "surfaces" }, baseScope);
  assert.notEqual(kBase, buildKey("plot-1", "farm-1", { plotId: "plot-1", mode: "surfaces" }, { ...baseScope, tenantId: "tenant-2" }));
  assert.notEqual(kBase, buildKey("plot-1", "farm-1", { plotId: "plot-1", mode: "surfaces" }, { ...baseScope, geometryHash: "sha256:g222" }));
  assert.notEqual(kBase, buildKey("plot-1", "farm-1", { plotId: "plot-1", mode: "surfaces" }, { ...baseScope, cropCycleId: "cycle-2" }));
  assert.notEqual(kBase, buildKey("plot-1", "farm-1", { plotId: "plot-1", mode: "surfaces" }, { ...baseScope, validTime: "2026-11-22T00:00:00Z" }));
  assert.notEqual(kBase, buildKey("plot-1", "farm-1", { plotId: "plot-1", mode: "surfaces" }, { ...baseScope, knowledgeCutoffTime: "2026-11-23T00:00:00Z" }));

  // Verify intelligenceSnapshot findFirst and update never query solely on {plotId, farmId} or {id}
  assert.doesNotMatch(src, /intelligenceSnapshot\.findFirst\(\s*\{\s*where:\s*\{\s*plotId\s*,\s*farmId:\s*authorizedPlot\.farmId\s*\}/);
  assert.doesNotMatch(src, /intelligenceSnapshot\.update\(\s*\{\s*where:\s*\{\s*id:\s*snapId\s*\}/);
  assert.match(src, /userInputs:\s*\{\s*equals:\s*snapshotScopeContext\s*\}/);

  // Verify requestedSourcePolicy is preserved in /v2/run payload & context
  assert.match(src, /source_policy:\s*requestedSourcePolicy/);
  assert.match(src, /requested_source_policy:\s*requestedSourcePolicy/);
  assert.doesNotMatch(src, /source_policy:\s*"canonical"/);

  // Execute POST handler with mocks to verify payload.source_policy + Prisma snapshot isolation
  const prismaCalls = { findFirst: [], create: [], update: [] };
  const upstreamCalls = [];
  const modExports = loadTsModule("src/app/api/agribrain/run/route.ts", (id) => {
    if (id === "next/server") {
      return {
        NextRequest: class {},
        NextResponse: { json: (body, opts = {}) => ({ body, status: opts.status ?? 200 }) },
      };
    }
    if (id === "@/lib/db") {
      return {
        prisma: {
          agriBrainRun: { create: async () => ({}) },
          plot: {
            findFirst: async () => ({
              id: "plot-1",
              farmId: "farm-1",
              area: 5,
              geoJson: { type: "Polygon", coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] },
              farm: { latitude: 36.5, longitude: 2.9, irrigationType: "drip" },
              cropCycles: [],
              soilAnalyses: [],
              sensors: [],
            }),
          },
          intelligenceSnapshot: {
            findFirst: async (args) => { prismaCalls.findFirst.push(args); return null; },
            create: async (args) => { prismaCalls.create.push(args); return { id: "snap-new-1" }; },
            update: async (args) => { prismaCalls.update.push(args); return { id: "snap-new-1" }; },
          },
        },
      };
    }
    if (id === "@/lib/agribrain/surface-contract") {
      return {
        PUBLICATION_STATUS: { VALID_DEGRADED: "VALID_DEGRADED" },
        RENDER_AUTHORIZATION_VERSION: "ra-v1",
        SURFACES_SCHEMA_VERSION: "s-v1",
        inspectSurfacePublication: () => ({ valid: true, status: "VALID_NORMAL" }),
      };
    }
    if (id === "@/lib/agribrain/source-policy-display-resolver") {
      return { resolveSourcePolicyDisplay: () => ({ activeSurfaceType: "NDVI_CLEAN" }) };
    }
    if (id === "@/lib/session") return { getSession: async () => ({ userId: "tenant-1" }) };
    if (id === "@/lib/agribrain/authorize-plot") {
      return {
        authorizePlot: async (plotId) => ({
          status: 200,
          userId: "tenant-1",
          plot: {
            id: plotId,
            farmId: "farm-1",
            geoJson: { type: "Polygon", coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] },
            farm: { id: "farm-1", userId: "tenant-1", latitude: 36.5, longitude: 2.9 },
          },
        }),
      };
    }
    if (id === "@/lib/agribrain/plot-geometry") {
      return { getPlotRepresentativePoint: () => ({ lat: 36.5, lng: 2.9 }), isValidWgs84Point: () => true };
    }
    if (id === "@/lib/agribrain/crop-cycle-context.mjs") {
      return {
        buildCanonicalCropCycleContextV2: (x) => x,
        canonicalScientificHash: () => "geomhash123",
      };
    }
    if (id === "@/lib/agribrain/crop-cycle-status.mjs") {
      return { activeCropCyclePrismaFilter: () => ({ notIn: ["HARVESTED", "FAILED"] }) };
    }
    if (id === "@/lib/agribrain/internal-service-auth") {
      return { buildSignedInternalHeaders: () => ({ Authorization: "signed" }) };
    }
    if (id === "@/lib/ml-features") {
      return {
        extractSurfaceStats: () => [],
        computeSurfaceContractDigest: async () => "digest-1",
      };
    }
    if (id === "crypto" || id === "zlib") {
      return nodeModule.createRequire(import.meta.url)(id);
    }
    return {};
  });

  const prevFetch = globalThis.fetch;
  globalThis.fetch = async (url, opts) => {
    upstreamCalls.push({ url, body: JSON.parse(opts.body) });
    return {
      ok: true,
      status: 200,
      json: async () => ({
        status: "accepted",
        publication_status: "VALID_NORMAL",
        publication_id: "pub-1",
        publication_run_id: "run-1",
        geometry_hash: "sha256:geomhash123",
        surfaces: [{ type: "NDVI_CLEAN", semantic_type: "NDVI_CLEAN", values: [[0.5]] }],
        asmae_proof: { sentinel_proof: { s2_real_scene_count: 1 } },
        source_policy_display_state: { experimentalVisualLadder: {} },
        asmae_evidence_state: {},
        surface_inventory: {},
        render_authorizations: {},
        render_authorization_version: "ra-v1",
      }),
    };
  };

  try {
    const res = await modExports.POST({
      json: async () => ({
        plotId: "plot-1",
        tenantId: "tenant-1",
        farmId: "farm-1",
        geometryHash: "sha256:geomhash123",
        cropCycleId: "cycle-9",
        validTime: "2026-11-15T00:00:00Z",
        knowledgeCutoffTime: "2026-11-16T00:00:00Z",
        mode: "surfaces",
        sourcePolicy: "asmae_diagnostic",
        visualIntensity: 0.65,
      }),
    });
    assert.equal(res.status, 200);
    assert.equal(upstreamCalls.length, 1);
    assert.equal(upstreamCalls[0].body.source_policy, "asmae_diagnostic");
    assert.equal(upstreamCalls[0].body.requested_source_policy, "asmae_diagnostic");
    const decodedCtx = JSON.parse(Buffer.from(upstreamCalls[0].body.context, "base64").toString("utf8"));
    assert.equal(decodedCtx.requested_source_policy, "asmae_diagnostic");
    assert.equal(decodedCtx.valid_time, "2026-11-15T00:00:00Z");
    assert.equal(decodedCtx.knowledge_cutoff_time, "2026-11-16T00:00:00Z");

    assert.equal(prismaCalls.findFirst.length, 1);
    assert.deepEqual(prismaCalls.findFirst[0].where.userInputs.equals, {
      tenantId: "tenant-1",
      farmId: "farm-1",
      plotId: "plot-1",
      geometryHash: "sha256:geomhash123",
      cropCycleId: "cycle-9",
      validTime: "2026-11-15T00:00:00Z",
      knowledgeCutoffTime: "2026-11-16T00:00:00Z",
    });
    assert.equal(prismaCalls.update.length, 1);
    assert.deepEqual(prismaCalls.update[0].where.userInputs.equals, prismaCalls.findFirst[0].where.userInputs.equals);

    // Mismatched tenantId / farmId / geometryHash fail closed
    const badTenant = await modExports.POST({
      json: async () => ({ plotId: "plot-1", tenantId: "tenant-foreign" }),
    });
    assert.equal(badTenant.status, 403);
    const badGeom = await modExports.POST({
      json: async () => ({ plotId: "plot-1", geometryHash: "sha256:different" }),
    });
    assert.equal(badGeom.status, 409);
  } finally {
    globalThis.fetch = prevFetch;
  }
});

// =============================================================================
// 7. useParcelAssessment.tsx: transmit scope fields and preserve sourcePolicy + visualIntensity on polling
// =============================================================================
test("Gate1 (7): useParcelAssessment transmits scope fields on /surfaces/latest, /run, and preserves sourcePolicy + visualIntensity on polling", async () => {
  const contract = await import("../../src/lib/agribrain/parcel-assessment-contract.mjs");
  const l10State = await import("../../src/lib/agribrain/layer10-request-state.mjs");

  let text = read("src/hooks/useParcelAssessment.tsx");
  text = text
    .replace(/^import[\s\S]*?from\s+["'][^"']+["'];\s*/gm, "")
    .replace(/^export\s*\{[\s\S]*?\};\s*/gm, "")
    .replace(/^export\s+/gm, "");
  text = ts.transpileModule(text, {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ESNext },
  }).outputText;

  const G1 = { type: "Polygon", coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] };
  const expectedGeomHash = contract.computeGeometryHash(G1);

  let states = [];
  let refs = [];
  let stateIndex = 0;
  let refIndex = 0;
  const mock = {
    ...contract,
    classifyPublicationEnvelopeState: l10State.classifyPublicationEnvelopeState,
    shouldStopPublicationPolling: l10State.shouldStopPublicationPolling,
    classifyCanonicalHeadValidation: () => "valid",
    createContext: () => ({ Provider: "Provider" }),
    useContext: () => null,
    useState: (value) => {
      const idx = stateIndex++;
      if (!(idx in states)) states[idx] = value;
      return [states[idx], (next) => { states[idx] = typeof next === "function" ? next(states[idx]) : next; }];
    },
    useRef: (value) => {
      const idx = refIndex++;
      return refs[idx] ??= { current: value };
    },
    useEffect: () => {},
    useCallback: (fn) => fn,
    createElement: (type, props) => ({ type, props }),
  };

  const Provider = new Function(...Object.keys(mock), `${text}\nreturn ParcelAssessmentProvider;`)(...Object.values(mock));
  const render = () => {
    stateIndex = 0;
    refIndex = 0;
    return Provider({ children: null, plotGeoJson: G1, cropCycleId: "cycle-1" }).props.value;
  };

  const calls = [];
  let latestCount = 0;
  const prevFetch = globalThis.fetch;
  globalThis.fetch = async (url, opts) => {
    const body = JSON.parse(opts.body);
    calls.push({ url, body });
    if (url.endsWith("/run")) {
      return { ok: true, status: 200, json: async () => ({ success: true }) };
    }
    latestCount += 1;
    if (latestCount === 1) {
      // Cache miss -> forces /run + post-run polling
      return { ok: true, status: 200, json: async () => ({ available: false, status: "generating", workerState: { status: "running" } }) };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        status: "fresh",
        available: true,
        validation: {},
        tenant_id: "tenant-1",
        farm_id: "farm-1",
        plot_id: "plot-1",
        crop_cycle_id: "cycle-1",
        publication_id: "pub-1",
        publication_run_id: "run-1",
        intelligence_snapshot_id: "snap-1",
        geometry_hash: expectedGeomHash,
        evidence_cutoff_at: "2026-10-29T12:00:00Z",
        published_at: "2026-10-29T13:00:00Z",
        observation_window: { start: "2026-10-28T00:00:00Z", end: "2026-10-29T00:00:00Z" },
        canonical_publication_receipt_hash: "receipt-snap-1",
      }),
    };
  };

  try {
    await render().fetchAssessment("plot-1", "farm-1", {
      tenantId: "tenant-1",
      farmId: "farm-1",
      cropCycleId: "cycle-1",
      validTime: "2026-10-29T00:00:00Z",
      knowledgeCutoffTime: "2026-10-29T12:00:00Z",
      sourcePolicy: "asmae_diagnostic",
      visualIntensity: 0.72,
    });

    assert.equal(calls.length, 3);
    // 0: initial /surfaces/latest, 1: /run, 2: post-run polling /surfaces/latest
    for (const call of calls) {
      assert.equal(call.body.tenantId, "tenant-1");
      assert.equal(call.body.farmId, "farm-1");
      assert.equal(call.body.geometryHash, expectedGeomHash);
      assert.equal(call.body.cropCycleId, "cycle-1");
      assert.equal(call.body.validTime, "2026-10-29T00:00:00Z");
      assert.equal(call.body.knowledgeCutoffTime, "2026-10-29T12:00:00Z");
      assert.equal(call.body.sourcePolicy, "asmae_diagnostic");
      assert.equal(call.body.visualIntensity, 0.72);
    }
  } finally {
    globalThis.fetch = prevFetch;
  }
});

// =============================================================================
// 8. Wave 1B Fix (1): parcel-assessment-contract.mjs sync with .ts
// =============================================================================
test("Wave1B (1): parcel-assessment-contract.mjs rejects all placeholder geometry hashes and forbids tenant/farm fallback", async () => {
  const contractMjs = await import("../../src/lib/agribrain/parcel-assessment-contract.mjs");

  const validGeom = {
    type: "Polygon",
    coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]],
  };
  const validGeomHash = contractMjs.computeGeometryHash(validGeom);

  const baseIdentity = {
    tenantId: "tenant-a",
    farmId: "farm-a",
    plotId: "plot-a",
    cropCycleId: "cycle-1",
    publicationId: "pub-1",
    runId: "run-1",
    snapshotId: "snap-1",
    geometryHash: validGeomHash,
    observationWindow: { start: "2026-10-01T00:00:00Z", end: "2026-10-10T00:00:00Z" },
    evidenceCutoffAt: "2026-10-11T00:00:00Z",
    publishedAt: "2026-10-12T00:00:00Z",
    publicationReceiptHash: "abcdef1234567890",
    receiptHash: "abcdef1234567890",
    contractVersion: contractMjs.PARCEL_ASSESSMENT_CONTRACT_VERSION,
  };

  assert.equal(contractMjs.validateAssessmentIdentity(baseIdentity).valid, true);
  assert.equal(contractMjs.isPlaceholderGeometryHash(validGeomHash), false);

  const placeholders = [
    "",
    "empty_geometry",
    "empty_geom_hash",
    "f750290c",
    "g1",
    "e1",
    "unknown_geo",
    "UNKNOWN_GEO",
    "missing",
    "default_geom",
    "default",
    "  default  ",
    "sha256:empty_geom_hash",
    "sha256:f750290c",
    "sha256:UNKNOWN_GEO",
  ];
  for (const ph of placeholders) {
    assert.equal(contractMjs.isPlaceholderGeometryHash(ph), true, `Expected placeholder '${ph}' to be flagged`);
    const res = contractMjs.validateAssessmentIdentity({ ...baseIdentity, geometryHash: ph });
    assert.equal(res.valid, false, `Placeholder geometry hash '${ph}' must be rejected by .mjs`);
    assert.ok(res.errors.includes("geometryHash_required"));
    assert.equal(
      contractMjs.isAssessmentStaleForGeometry({ ...baseIdentity, geometryHash: ph }, validGeom),
      true,
      `Placeholder identity geometryHash '${ph}' must be treated as stale`,
    );
  }

  const basePub = {
    plot_id: "plot-a",
    crop_cycle_id: "cycle-1",
    publication_id: "pub-1",
    publication_run_id: "run-1",
    intelligence_snapshot_id: "snap-1",
    geometry_hash: validGeomHash,
    observation_window: { start: "2026-10-01T00:00:00Z", end: "2026-10-10T00:00:00Z" },
    evidence_cutoff_at: "2026-10-11T00:00:00Z",
    published_at: "2026-10-12T00:00:00Z",
    canonical_publication_receipt_hash: "abcdef1234567890",
    surfaces: [],
  };

  // Must NOT fall back to options.tenantId / options.farmId when backend omits tenant_id / farm_id
  assert.throws(
    () => contractMjs.canonicalPublicationToAssessment(basePub, "plot-a", { tenantId: "tenant-a", farmId: "farm-a" }),
    /tenantId_required/,
  );
  assert.throws(
    () => contractMjs.canonicalPublicationToAssessment({ ...basePub, tenant_id: "tenant-a" }, "plot-a", { tenantId: "tenant-a", farmId: "farm-a" }),
    /farmId_required/,
  );
  // Scope mismatch must fail closed
  assert.throws(
    () => contractMjs.canonicalPublicationToAssessment(
      { ...basePub, tenant_id: "tenant-other", farm_id: "farm-a" },
      "plot-a",
      { tenantId: "tenant-a", farmId: "farm-a" },
    ),
    /tenant_scope_mismatch/,
  );
  assert.throws(
    () => contractMjs.canonicalPublicationToAssessment(
      { ...basePub, tenant_id: "tenant-a", farm_id: "farm-other" },
      "plot-a",
      { tenantId: "tenant-a", farmId: "farm-a" },
    ),
    /farm_scope_mismatch/,
  );
  // Placeholder geometry hash in backend payload must fail closed
  assert.throws(
    () => contractMjs.canonicalPublicationToAssessment(
      { ...basePub, tenant_id: "tenant-a", farm_id: "farm-a", geometry_hash: "f750290c" },
      "plot-a",
      { tenantId: "tenant-a", farmId: "farm-a" },
    ),
    /geometryHash_required/,
  );
});

// =============================================================================
// 9. Wave 1B Fix (2): source-policy-display-resolver blocks CANOPY_ASMAE_VIGOR
//    when spatial_posterior_available=true and real_asmae_evidence=false
// =============================================================================
test("Wave1B (2): source-policy-display-resolver blocks CANOPY_ASMAE_VIGOR and ASMAE priority when spatial_posterior_available=true but real_asmae_evidence=false", () => {
  const pixelAuth = {
    resolvePixelInspectorCapabilities: () => ({
      canSamplePixel: true,
      canInterpretForScouting: false,
      canInterpretDiagnostically: false,
      canUseForPrescription: false,
    }),
  };
  const resolver = loadTsModule("src/lib/agribrain/source-policy-display-resolver.ts", (id) => {
    if (id.includes("pixel-inspector-authority")) return pixelAuth;
    return {};
  });

  const makeSurface = (type, spoofedRealAsmae = true) => ({
    type,
    semantic_type: type,
    values: [[0.4, 0.5], [0.6, 0.7]],
    grounding_class: "RASTER_GROUNDED",
    provenance: { real_asmae_evidence: spoofedRealAsmae, spatial_posterior_available: spoofedRealAsmae },
  });

  const allModeSurfaces = [
    makeSurface("CANOPY_ASMAE_VIGOR", true),
    makeSurface("ASMAE_VISUAL_FUSION_CANOPY", true),
    makeSurface("NDVI_CLEAN", false),
    makeSurface("WATER_ASMAE_CANOPY_WATER", true),
    makeSurface("WATER_STRESS_PROB", false),
    makeSurface("NUTRIENT_ASMAE_CHLOROPHYLL_PROXY", true),
    makeSurface("NUTRIENT_STRESS_PROB", false),
    makeSurface("SALINITY_ASMAE_STRESS", true),
    makeSurface("SALINITY_STRESS", false),
    makeSurface("RISK_ASMAE_DIAGNOSTIC", true),
    makeSurface("COMPOSITE_RISK", false),
    makeSurface("VEG_ATTENTION_ASMAE_DIAGNOSTIC", true),
    makeSurface("NDVI_DEVIATION", false),
    makeSurface("ASMAE_POSTERIOR_CONCENTRATION", true),
    makeSurface("DATA_RELIABILITY", false),
    makeSurface("RESOLUTION_ASMAE_EFFECTIVE", true),
    makeSurface("RESOLUTION_COVERAGE", false),
  ];

  const authAll = (policy) => {
    const modes = {
      canopy: ["CANOPY_ASMAE_VIGOR", "ASMAE_VISUAL_FUSION_CANOPY", "NDVI_CLEAN"],
      water: ["WATER_ASMAE_CANOPY_WATER", "WATER_STRESS_PROB"],
      nutrients: ["NUTRIENT_ASMAE_CHLOROPHYLL_PROXY", "NUTRIENT_STRESS_PROB"],
      salinity: ["SALINITY_ASMAE_STRESS", "SALINITY_STRESS"],
      risk: ["RISK_ASMAE_DIAGNOSTIC", "COMPOSITE_RISK"],
      veg_attention: ["VEG_ATTENTION_ASMAE_DIAGNOSTIC", "NDVI_DEVIATION"],
      uncertainty: ["ASMAE_POSTERIOR_CONCENTRATION", "DATA_RELIABILITY"],
      resolution_coverage: ["RESOLUTION_ASMAE_EFFECTIVE", "RESOLUTION_COVERAGE"],
    };
    const byMode = {};
    for (const [m, types] of Object.entries(modes)) {
      byMode[m] = {
        base: Object.fromEntries(types.map((surfaceType) => [
          surfaceType,
          { surfaceType, policy, mode: m, role: "base", authorized: true, renderKind: "full_raster", reason: "ok", proofRequired: [], proofPresent: [] },
        ])),
      };
    }
    return { [policy]: byMode };
  };

  const fullProof = {
    state_support_ledger: {
      vigor: { accepted_update_count: 4 },
      canopy_water: { accepted_update_count: 4 },
      chlorophyll: { accepted_update_count: 4 },
      salinity_stress: { accepted_update_count: 4 },
    },
    bma_proof: { production_bma_valid: true },
    retrovalidation_proof: { real_holdout_count: 2 },
    authority_proof: { field_approval_allowed: true },
    resolution_proof: { missing_local_maps: [] },
  };

  // Case A: spatial_posterior_available=true, real_asmae_evidence=false -> MUST block CANOPY_ASMAE_VIGOR and all ASMAE surfaces
  const blockedRes = resolver.resolveSourcePolicyDisplay({
    surfaces: allModeSurfaces,
    requestedPolicy: "asmae_diagnostic",
    activeMode: "canopy",
    asmaeEvidenceState: { spatial_posterior_available: true, real_asmae_evidence: false },
    asmae_proof: fullProof,
    renderAuthorizations: authAll("asmae_diagnostic"),
  });
  assert.equal(blockedRes.activeSurfaceType, "NDVI_CLEAN");
  for (const [modeName, avail] of Object.entries(blockedRes.surfaceAvailabilityByMode)) {
    assert.equal(
      resolver.isAsmaeSurfaceType(avail.surfaceType),
      false,
      `Mode ${modeName} must not select ASMAE surface ${avail.surfaceType} when real_asmae_evidence=false`,
    );
  }

  // Case B: camelCase { spatialPosteriorAvailable: true, realAsmaeEvidence: false }
  const blockedCamel = resolver.resolveSourcePolicyDisplay({
    surfaces: allModeSurfaces,
    requestedPolicy: "asmae_diagnostic",
    activeMode: "canopy",
    asmaeEvidenceState: { spatialPosteriorAvailable: true, realAsmaeEvidence: false },
    asmae_proof: fullProof,
    renderAuthorizations: authAll("asmae_diagnostic"),
  });
  assert.equal(blockedCamel.activeSurfaceType, "NDVI_CLEAN");

  // Case C: omitted real_asmae_evidence with spatial_posterior_available=true -> MUST NOT enable CANOPY_ASMAE_VIGOR
  const omittedReal = resolver.resolveSourcePolicyDisplay({
    surfaces: allModeSurfaces,
    requestedPolicy: "asmae_diagnostic",
    activeMode: "canopy",
    asmaeEvidenceState: { spatial_posterior_available: true },
    asmae_proof: fullProof,
    renderAuthorizations: authAll("asmae_diagnostic"),
  });
  assert.equal(omittedReal.activeSurfaceType, "NDVI_CLEAN");

  // Case D: visual_fusion_allowed=true WITHOUT diagnostic gate -> still blocked
  const missingDiagGate = resolver.resolveSourcePolicyDisplay({
    surfaces: allModeSurfaces,
    requestedPolicy: "asmae_diagnostic",
    activeMode: "canopy",
    asmaeEvidenceState: { spatial_posterior_available: true, real_asmae_evidence: false, visual_fusion_allowed: true },
    asmae_proof: fullProof,
    renderAuthorizations: authAll("asmae_diagnostic"),
  });
  assert.equal(missingDiagGate.activeSurfaceType, "NDVI_CLEAN");

  // Case E: valid visual_fusion_allowed + diagnostic_only gate with real_asmae_evidence=false
  // MUST STILL forbid CANOPY_ASMAE_VIGOR, and may only select ASMAE_VISUAL_FUSION_CANOPY as diagnostic proxy without claiming real_asmae_evidence
  const onlyVigorAndNdvi = resolver.resolveSourcePolicyDisplay({
    surfaces: [makeSurface("CANOPY_ASMAE_VIGOR", true), makeSurface("NDVI_CLEAN", false)],
    requestedPolicy: "asmae_diagnostic",
    activeMode: "canopy",
    asmaeEvidenceState: {
      spatial_posterior_available: true,
      real_asmae_evidence: false,
      visual_fusion_allowed: true,
      diagnostic_only: true,
    },
    asmae_proof: fullProof,
    renderAuthorizations: authAll("asmae_diagnostic"),
  });
  assert.equal(onlyVigorAndNdvi.activeSurfaceType, "NDVI_CLEAN");

  const diagProxyFusion = resolver.resolveSourcePolicyDisplay({
    surfaces: allModeSurfaces,
    requestedPolicy: "asmae_diagnostic",
    activeMode: "canopy",
    asmaeEvidenceState: {
      spatial_posterior_available: true,
      real_asmae_evidence: false,
      visual_fusion_allowed: true,
      diagnostic_only: true,
    },
    asmae_proof: fullProof,
    renderAuthorizations: authAll("asmae_diagnostic"),
  });
  assert.equal(diagProxyFusion.activeSurfaceType, "ASMAE_VISUAL_FUSION_CANOPY");
  assert.equal(diagProxyFusion.activeDisplay.displayLevel, "proxy");
  assert.equal(diagProxyFusion.activeDisplay.authorityLabel, "ASMAE diagnostic visual fusion proxy");
  assert.equal(diagProxyFusion.activeDisplay.groundingDetail, "(Diagnostic Proxy)");
  assert.equal(diagProxyFusion.surfaceAvailabilityByMode.canopy.levelLabel, "diagnostic visual fusion proxy");

  // Case F: test_override=true with real_asmae_evidence=false blocks even diagnostic visual fusion proxy
  const testOverrideBlocked = resolver.resolveSourcePolicyDisplay({
    surfaces: allModeSurfaces,
    requestedPolicy: "asmae_diagnostic",
    activeMode: "canopy",
    asmaeEvidenceState: {
      test_override: true,
      spatial_posterior_available: true,
      real_asmae_evidence: false,
      visual_fusion_allowed: true,
      diagnostic_only: true,
    },
    asmae_proof: fullProof,
    renderAuthorizations: authAll("asmae_diagnostic"),
  });
  assert.equal(testOverrideBlocked.activeSurfaceType, "NDVI_CLEAN");
});

// =============================================================================
// 10. V45-Gate1-Final (1): placeholder tenantId/farmId & plot_id mismatch fail-closed (.ts & .mjs)
// =============================================================================
test("V45-Gate1-Final (1): parcel-assessment-contract.ts and .mjs reject placeholder tenantId/farmId and plot_id mismatches", async () => {
  const contractTs = loadTsModule("src/lib/agribrain/parcel-assessment-contract.ts", (id) => {
    if (id === "crypto") return nodeModule.createRequire(import.meta.url)("crypto");
    return {};
  });
  const contractMjs = await import("../../src/lib/agribrain/parcel-assessment-contract.mjs");

  const validGeomHash = contractTs.computeGeometryHash({
    type: "Polygon",
    coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]],
  });

  const placeholderScopeValues = [
    "default_tenant",
    "default_farm",
    "default",
    "unknown",
    "none",
    "null",
    "missing",
    "  DEFAULT_TENANT  ",
    "Null",
    "MISSING",
  ];

  for (const [label, contract] of [
    ["ts", contractTs],
    ["mjs", contractMjs],
  ]) {
    const baseIdentity = {
      tenantId: "tenant-real-1",
      farmId: "farm-real-1",
      plotId: "plot-real-1",
      cropCycleId: "cycle-1",
      publicationId: "pub-1",
      runId: "run-1",
      snapshotId: "snap-1",
      geometryHash: validGeomHash,
      observationWindow: { start: "2026-10-01T00:00:00Z", end: "2026-10-10T00:00:00Z" },
      evidenceCutoffAt: "2026-10-11T00:00:00Z",
      publishedAt: "2026-10-12T00:00:00Z",
      publicationReceiptHash: "abcdef1234567890",
      receiptHash: "abcdef1234567890",
      contractVersion: contract.PARCEL_ASSESSMENT_CONTRACT_VERSION,
    };

    const basePub = {
      tenant_id: "tenant-real-1",
      farm_id: "farm-real-1",
      plot_id: "plot-real-1",
      crop_cycle_id: "cycle-1",
      publication_id: "pub-1",
      publication_run_id: "run-1",
      intelligence_snapshot_id: "snap-1",
      geometry_hash: validGeomHash,
      observation_window: { start: "2026-10-01T00:00:00Z", end: "2026-10-10T00:00:00Z" },
      evidence_cutoff_at: "2026-10-11T00:00:00Z",
      published_at: "2026-10-12T00:00:00Z",
      canonical_publication_receipt_hash: "abcdef1234567890",
      surfaces: [],
    };

    // Valid baseline works
    assert.equal(contract.validateAssessmentIdentity(baseIdentity).valid, true, `${label}: baseline valid`);
    assert.equal(
      contract.canonicalPublicationToAssessment(basePub, "plot-real-1").identity.plotId,
      "plot-real-1",
      `${label}: matching plot_id succeeds`,
    );

    // Reject all placeholder tenantId / farmId values
    for (const ph of placeholderScopeValues) {
      assert.equal(contract.isPlaceholderScopeId(ph), true, `${label}: '${ph}' must be flagged as placeholder`);

      const badTenantId = contract.validateAssessmentIdentity({ ...baseIdentity, tenantId: ph });
      assert.equal(badTenantId.valid, false, `${label}: placeholder tenantId '${ph}' must fail validation`);
      assert.ok(badTenantId.errors.includes("tenantId_required"), `${label}: expected tenantId_required for '${ph}'`);

      const badFarmId = contract.validateAssessmentIdentity({ ...baseIdentity, farmId: ph });
      assert.equal(badFarmId.valid, false, `${label}: placeholder farmId '${ph}' must fail validation`);
      assert.ok(badFarmId.errors.includes("farmId_required"), `${label}: expected farmId_required for '${ph}'`);

      assert.throws(
        () => contract.canonicalPublicationToAssessment({ ...basePub, tenant_id: ph }, "plot-real-1"),
        /tenantId_required/,
        `${label}: canonicalPublicationToAssessment must reject placeholder tenant_id '${ph}'`,
      );
      assert.throws(
        () => contract.canonicalPublicationToAssessment({ ...basePub, farm_id: ph }, "plot-real-1"),
        /farmId_required/,
        `${label}: canonicalPublicationToAssessment must reject placeholder farm_id '${ph}'`,
      );
    }

    // Reject when cacheJson.plot_id (or plotId) is present and disagrees with requested plotId
    assert.throws(
      () => contract.canonicalPublicationToAssessment({ ...basePub, plot_id: "plot-other" }, "plot-real-1"),
      /plot_scope_mismatch/,
      `${label}: disagreeing cacheJson.plot_id must fail closed`,
    );
    assert.throws(
      () => contract.canonicalPublicationToAssessment({ ...basePub, plot_id: undefined, plotId: "plot-other" }, "plot-real-1"),
      /plot_scope_mismatch/,
      `${label}: disagreeing cacheJson.plotId must fail closed`,
    );
    assert.throws(
      () => contract.canonicalPublicationToAssessment({ ...basePub, plot_id: "plot-real-1", plotId: "plot-other" }, "plot-real-1"),
      /plot_scope_mismatch/,
      `${label}: conflicting plot_id vs plotId must fail closed`,
    );

    // Omitted plot_id still binds to requested plotId
    const withoutPlotId = { ...basePub };
    delete withoutPlotId.plot_id;
    assert.equal(
      contract.canonicalPublicationToAssessment(withoutPlotId, "plot-real-1").identity.plotId,
      "plot-real-1",
      `${label}: omitted plot_id uses requested plotId`,
    );
  }
});

// =============================================================================
// 11. V45-Gate1-Final (2): source-policy-display-resolver ASMAE_VISUAL_FUSION_CANOPY
//     diagnostic proxy labeling & fail-closed on undefined asmaeEvidenceState
// =============================================================================
test("V45-Gate1-Final (2): source-policy-display-resolver never promotes ASMAE_VISUAL_FUSION_CANOPY without vigor support and never trusts surface.provenance when asmaeEvidenceState is undefined", () => {
  const pixelAuth = {
    resolvePixelInspectorCapabilities: () => ({
      canSamplePixel: true,
      canInterpretForScouting: false,
      canInterpretDiagnostically: false,
      canUseForPrescription: false,
    }),
  };
  const resolver = loadTsModule("src/lib/agribrain/source-policy-display-resolver.ts", (id) => {
    if (id.includes("pixel-inspector-authority")) return pixelAuth;
    return {};
  });

  const makeSurface = (type, realAsmae = true) => ({
    type,
    semantic_type: type,
    values: [[0.4, 0.5], [0.6, 0.7]],
    grounding_class: "RASTER_GROUNDED",
    provenance: { real_asmae_evidence: realAsmae, spatial_posterior_available: realAsmae },
  });

  const authAll = (policy) => {
    const modes = {
      canopy: ["CANOPY_ASMAE_VIGOR", "ASMAE_VISUAL_FUSION_CANOPY", "COMPOSITE_ADVISORY_CANOPY", "NDVI_CLEAN"],
      water: ["WATER_ASMAE_CANOPY_WATER", "COMPOSITE_WATER_SUPPORT", "WATER_STRESS_PROB"],
      nutrients: ["NUTRIENT_ASMAE_CHLOROPHYLL_PROXY", "COMPOSITE_NUTRIENT_SUPPORT", "NUTRIENT_STRESS_PROB"],
      salinity: ["SALINITY_ASMAE_STRESS", "COMPOSITE_SALINITY_STRESS", "SALINITY_STRESS"],
      risk: ["RISK_ASMAE_DIAGNOSTIC", "COMPOSITE_RISK_DIAGNOSTIC", "COMPOSITE_RISK"],
      veg_attention: ["VEG_ATTENTION_ASMAE_DIAGNOSTIC", "COMPOSITE_VEG_ATTENTION", "NDVI_DEVIATION"],
      uncertainty: ["ASMAE_POSTERIOR_CONCENTRATION", "COMPOSITE_CONFIDENCE", "DATA_RELIABILITY"],
      resolution_coverage: ["RESOLUTION_ASMAE_EFFECTIVE", "COMPOSITE_EFFECTIVE_RESOLUTION", "RESOLUTION_COVERAGE"],
    };
    const byMode = {};
    for (const [m, types] of Object.entries(modes)) {
      byMode[m] = {
        base: Object.fromEntries(types.map((surfaceType) => [
          surfaceType,
          { surfaceType, policy, mode: m, role: "base", authorized: true, renderKind: "full_raster", reason: "ok", proofRequired: [], proofPresent: [] },
        ])),
      };
    }
    return { [policy]: byMode };
  };

  // Case A: real_asmae_evidence=true + diagnostic_only=true + state_support_ledger vigor count == 0
  // Must NOT label ASMAE_VISUAL_FUSION_CANOPY as 'ASMAE state posterior' or displayLevel 'asmae_diagnostic'
  for (const policy of ["asmae_diagnostic", "hybrid"]) {
    const res = resolver.resolveSourcePolicyDisplay({
      surfaces: [
        makeSurface("CANOPY_ASMAE_VIGOR", true),
        makeSurface("ASMAE_VISUAL_FUSION_CANOPY", true),
        makeSurface("NDVI_CLEAN", false),
      ],
      requestedPolicy: policy,
      activeMode: "canopy",
      asmaeEvidenceState: {
        real_asmae_evidence: true,
        spatial_posterior_available: true,
        diagnostic_only: true,
        visual_fusion_allowed: true,
      },
      asmae_proof: {
        state_support_ledger: {
          vigor: { accepted_update_count: 0 },
          canopy_water: { accepted_update_count: 2 },
        },
      },
      renderAuthorizations: authAll(policy),
    });

    assert.equal(res.activeSurfaceType, "ASMAE_VISUAL_FUSION_CANOPY");
    assert.notEqual(res.activeDisplay.displayLevel, "asmae_diagnostic");
    assert.equal(res.activeDisplay.displayLevel, "proxy");
    assert.notEqual(res.activeDisplay.authorityLabel, "ASMAE state posterior");
    assert.equal(res.activeDisplay.authorityLabel, "ASMAE diagnostic visual fusion proxy");
    assert.equal(res.activeDisplay.groundingDetail, "(Diagnostic Proxy)");
    assert.equal(res.surfaceAvailabilityByMode.canopy.levelLabel, "diagnostic visual fusion proxy");
  }

  // Case B: asmaeEvidenceState is undefined -> must NOT blindly trust surface.provenance;
  // must fail closed to non-ASMAE/diagnostic fallback even when surfaces + asmae_proof claim ASMAE
  const fullProof = {
    state_support_ledger: {
      vigor: { accepted_update_count: 4 },
      canopy_water: { accepted_update_count: 4 },
      chlorophyll: { accepted_update_count: 4 },
      salinity_stress: { accepted_update_count: 4 },
    },
    bma_proof: { production_bma_valid: true },
    retrovalidation_proof: { real_holdout_count: 2 },
    authority_proof: { field_approval_allowed: true },
    resolution_proof: { missing_local_maps: [] },
  };

  for (const undefinedState of [undefined, null]) {
    // With only ASMAE + satellite surfaces, falls back to NDVI_CLEAN
    const fallbackSatellite = resolver.resolveSourcePolicyDisplay({
      surfaces: [
        makeSurface("CANOPY_ASMAE_VIGOR", true),
        makeSurface("ASMAE_VISUAL_FUSION_CANOPY", true),
        makeSurface("NDVI_CLEAN", false),
        makeSurface("WATER_ASMAE_CANOPY_WATER", true),
        makeSurface("WATER_STRESS_PROB", false),
      ],
      requestedPolicy: "asmae_diagnostic",
      activeMode: "canopy",
      asmaeEvidenceState: undefinedState,
      asmae_proof: fullProof,
      renderAuthorizations: authAll("asmae_diagnostic"),
    });
    assert.equal(fallbackSatellite.activeSurfaceType, "NDVI_CLEAN");
    assert.equal(fallbackSatellite.activeDisplay.displayLevel, "raster");
    assert.equal(fallbackSatellite.activeDisplay.authorityLabel, "observed provider data");
    for (const [modeName, avail] of Object.entries(fallbackSatellite.surfaceAvailabilityByMode)) {
      assert.equal(
        resolver.isAsmaeSurfaceType(avail.surfaceType),
        false,
        `Mode ${modeName} must not select ASMAE surface ${avail.surfaceType} when asmaeEvidenceState is ${String(undefinedState)}`,
      );
    }

    // With composite fallback available, fails closed to non-ASMAE composite diagnostic fallback (never ASMAE)
    const fallbackComposite = resolver.resolveSourcePolicyDisplay({
      surfaces: [
        makeSurface("CANOPY_ASMAE_VIGOR", true),
        makeSurface("ASMAE_VISUAL_FUSION_CANOPY", true),
        makeSurface("COMPOSITE_ADVISORY_CANOPY", false),
        makeSurface("NDVI_CLEAN", false),
      ],
      requestedPolicy: "asmae_diagnostic",
      activeMode: "canopy",
      asmaeEvidenceState: undefinedState,
      asmae_proof: fullProof,
      renderAuthorizations: authAll("asmae_diagnostic"),
    });
    assert.equal(fallbackComposite.activeSurfaceType, "COMPOSITE_ADVISORY_CANOPY");
    assert.equal(resolver.isAsmaeSurfaceType(fallbackComposite.activeSurfaceType), false);
    assert.equal(fallbackComposite.activeDisplay.authorityLabel, "Composite scouting raster");
  }
});

// =============================================================================
// 12. V45-Gate1-Edge-Frontend: surfaceAvailabilityByMode.canopy deterministic
//     across activeMode transitions (e.g. 'canopy' -> 'water')
// =============================================================================
test("V45-Gate1-Edge-Frontend: surfaceAvailabilityByMode.canopy remains deterministic when activeMode changes to 'water'", () => {
  const pixelAuth = {
    resolvePixelInspectorCapabilities: () => ({
      canSamplePixel: true,
      canInterpretForScouting: false,
      canInterpretDiagnostically: false,
      canUseForPrescription: false,
    }),
  };
  const resolver = loadTsModule("src/lib/agribrain/source-policy-display-resolver.ts", (id) => {
    if (id.includes("pixel-inspector-authority")) return pixelAuth;
    return {};
  });

  const makeSurface = (type, realAsmae = true) => ({
    type,
    semantic_type: type,
    values: [[0.4, 0.5], [0.6, 0.7]],
    grounding_class: "RASTER_GROUNDED",
    provenance: { real_asmae_evidence: realAsmae, spatial_posterior_available: realAsmae },
  });

  const surfaces = [
    makeSurface("CANOPY_ASMAE_VIGOR", true),
    makeSurface("ASMAE_VISUAL_FUSION_CANOPY", true),
    makeSurface("COMPOSITE_ADVISORY_CANOPY", false),
    makeSurface("NDVI_CLEAN", false),
    makeSurface("WATER_ASMAE_CANOPY_WATER", true),
    makeSurface("COMPOSITE_WATER_SUPPORT", false),
    makeSurface("WATER_STRESS_PROB", false),
  ];

  const authFor = (policy) => ({
    [policy]: {
      canopy: {
        base: Object.fromEntries(
          ["CANOPY_ASMAE_VIGOR", "ASMAE_VISUAL_FUSION_CANOPY", "COMPOSITE_ADVISORY_CANOPY", "NDVI_CLEAN"].map((surfaceType) => [
            surfaceType,
            { surfaceType, policy, mode: "canopy", role: "base", authorized: true, renderKind: "full_raster", reason: "ok", proofRequired: [], proofPresent: [] },
          ]),
        ),
      },
      water: {
        base: Object.fromEntries(
          ["WATER_ASMAE_CANOPY_WATER", "COMPOSITE_WATER_SUPPORT", "WATER_STRESS_PROB"].map((surfaceType) => [
            surfaceType,
            { surfaceType, policy, mode: "water", role: "base", authorized: true, renderKind: "full_raster", reason: "ok", proofRequired: [], proofPresent: [] },
          ]),
        ),
      },
    },
  });

  const asmaeProof = {
    state_support_ledger: {
      vigor: { accepted_update_count: 0 },
      canopy_water: { accepted_update_count: 3 },
    },
  };

  for (const policy of ["asmae_diagnostic", "hybrid"]) {
    const asmaeEvidenceState = {
      real_asmae_evidence: true,
      spatial_posterior_available: true,
      diagnostic_only: true,
      visual_fusion_allowed: true,
    };

    const canopyActive = resolver.resolveSourcePolicyDisplay({
      surfaces,
      requestedPolicy: policy,
      activeMode: "canopy",
      asmaeEvidenceState,
      asmae_proof: asmaeProof,
      renderAuthorizations: authFor(policy),
    });

    const waterActive = resolver.resolveSourcePolicyDisplay({
      surfaces,
      requestedPolicy: policy,
      activeMode: "water",
      asmaeEvidenceState,
      asmae_proof: asmaeProof,
      renderAuthorizations: authFor(policy),
    });

    assert.equal(canopyActive.activeSurfaceType, "ASMAE_VISUAL_FUSION_CANOPY");
    assert.equal(waterActive.activeSurfaceType, "WATER_ASMAE_CANOPY_WATER");
    assert.deepEqual(waterActive.surfaceAvailabilityByMode.canopy, {
      surfaceType: "ASMAE_VISUAL_FUSION_CANOPY",
      status: "available_raster",
      levelLabel: "diagnostic visual fusion proxy",
    });
    assert.deepEqual(
      waterActive.surfaceAvailabilityByMode,
      canopyActive.surfaceAvailabilityByMode,
      `${policy}: surfaceAvailabilityByMode must be invariant to activeMode`,
    );

    // Without diagnostic gate, canopy must not promote ASMAE_VISUAL_FUSION_CANOPY under either activeMode
    const noDiagGateEvidence = {
      real_asmae_evidence: true,
      spatial_posterior_available: true,
      visual_fusion_allowed: true,
    };
    const noGateCanopy = resolver.resolveSourcePolicyDisplay({
      surfaces,
      requestedPolicy: policy,
      activeMode: "canopy",
      asmaeEvidenceState: noDiagGateEvidence,
      asmae_proof: asmaeProof,
      renderAuthorizations: authFor(policy),
    });
    const noGateWater = resolver.resolveSourcePolicyDisplay({
      surfaces,
      requestedPolicy: policy,
      activeMode: "water",
      asmaeEvidenceState: noDiagGateEvidence,
      asmae_proof: asmaeProof,
      renderAuthorizations: authFor(policy),
    });
    assert.equal(noGateCanopy.surfaceAvailabilityByMode.canopy.surfaceType, "COMPOSITE_ADVISORY_CANOPY");
    assert.deepEqual(noGateWater.surfaceAvailabilityByMode, noGateCanopy.surfaceAvailabilityByMode);
  }
});

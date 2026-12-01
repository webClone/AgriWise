import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import ts from "typescript";
import {
  ALL_CANONICAL_SCIENTIFIC_FLAGS,
  classifyCanonicalHeadValidation,
  classifyPublicationEnvelopeState,
  shouldStopPublicationPolling,
} from "../../src/lib/agribrain/layer10-request-state.mjs";

const VALID_FLAGS = Object.fromEntries(
  ALL_CANONICAL_SCIENTIFIC_FLAGS.map((flag) => [flag, true]),
);

function buildRouteHandler({ snapJson, snapStatus = 200, workerJson = null, workerStatus = 404 } = {}) {
  const routeSource = readFileSync(
    path.join(process.cwd(), "src/app/api/agribrain/surfaces/latest/route.ts"),
    "utf8",
  );
  const startIdx = routeSource.indexOf("function buildDefaultAsmaeProof()");
  assert.ok(startIdx >= 0, "missing buildDefaultAsmaeProof in surfaces/latest/route.ts");

  const stripped = routeSource
    .slice(startIdx)
    .replace(/export async function GET\(/, "async function GET(")
    .replace(/export async function POST\(/, "async function POST(");

  const transpiled = ts.transpileModule(stripped, {
    compilerOptions: { module: ts.ModuleKind.None, target: ts.ScriptTarget.ES2022 },
  }).outputText;

  const NextResponse = {
    json: (body, opts = {}) => ({
      body,
      status: opts.status ?? 200,
      headers: opts.headers ?? {},
    }),
  };

  const fetchMock = async (url) => {
    if (String(url).includes("/v2/progress/")) {
      return {
        ok: workerStatus >= 200 && workerStatus < 300,
        status: workerStatus,
        json: async () => workerJson,
      };
    }
    return {
      ok: snapStatus >= 200 && snapStatus < 300,
      status: snapStatus,
      json: async () => snapJson,
    };
  };

  const handlers = new Function(
    "NextResponse",
    "authorizePlot",
    "buildSignedInternalHeaders",
    "classifyCanonicalHeadValidation",
    "classifyPublicationEnvelopeState",
    "fetch",
    transpiled + "\nreturn { GET, POST };",
  )(
    NextResponse,
    async (plotId) => ({
      status: 200,
      userId: "tenant-1",
      plot: { id: plotId, farmId: "farm-1", farm: { userId: "tenant-1" } },
    }),
    () => ({ Authorization: "signed-internal" }),
    classifyCanonicalHeadValidation,
    classifyPublicationEnvelopeState,
    fetchMock,
  );

  return handlers;
}

function makeMockRequest(plotId = "699d819a55a7933e54521aad") {
  return {
    method: "POST",
    nextUrl: { searchParams: new URLSearchParams() },
    json: async () => ({ plotId }),
  };
}

test("classifyPublicationEnvelopeState covers all 5 canonical states", () => {
  // 1. processing
  const processing = classifyPublicationEnvelopeState({
    httpStatus: 200,
    snapshot: {
      available: false,
      status: "generating",
      reason: "canonical_head_not_published",
      workerState: { status: "running" },
    },
  });
  assert.equal(processing.state, "processing");
  assert.equal(processing.terminal, false);
  assert.equal(processing.shouldStopPolling, false);

  // 2. withheld (Golden Plot 1 exact shape: 0 surfaces, 0 scenes, evidence_cutoff_at: null)
  const withheld = classifyPublicationEnvelopeState({
    snapshot: {
      published_at: "2026-11-30T20:00:00Z",
      observation_window: {
        start: "2026-11-01T00:00:00Z",
        end: "2026-11-30T00:00:00Z",
      },
      evidence_cutoff_at: null,
      validation: VALID_FLAGS,
      frontend_payload: {
        surfaces: [],
        publication_authority: "DIAGNOSTIC_ONLY",
        publication_status: "VALID_DEGRADED",
        asmae_proof: {
          sentinel_proof: {
            s1_real_scene_count: 0,
            s2_real_scene_count: 0,
            proxy_scene_count: 0,
          },
        },
      },
    },
  });
  assert.equal(withheld.state, "withheld");
  assert.equal(withheld.httpStatus, 200);
  assert.equal(withheld.available, false);
  assert.equal(withheld.status, "withheld");
  assert.equal(withheld.reason, "awaiting_scientific_admission");
  assert.equal(withheld.terminal, true);
  assert.equal(withheld.shouldStopPolling, true);

  // 3. completed_valid
  const completedValid = classifyPublicationEnvelopeState({
    snapshot: {
      published_at: "2026-11-30T20:00:00Z",
      evidence_cutoff_at: "2026-11-29T10:30:00Z",
      observation_window: {
        start: "2026-11-01T00:00:00Z",
        end: "2026-11-30T00:00:00Z",
      },
      validation: VALID_FLAGS,
      frontend_payload: {
        surfaces: [{ surface_id: "surf-1", surface_type: "NDVI_CLEAN" }],
        asmae_proof: {
          sentinel_proof: {
            s1_real_scene_count: 0,
            s2_real_scene_count: 2,
            proxy_scene_count: 0,
          },
        },
      },
    },
  });
  assert.equal(completedValid.state, "completed_valid");
  assert.equal(completedValid.httpStatus, 200);
  assert.equal(completedValid.available, true);
  assert.equal(completedValid.status, "fresh");
  assert.equal(completedValid.terminal, true);

  // 4a. completed_invalid (surfaces > 0 without evidence_cutoff_at)
  const invalidSurfaces = classifyPublicationEnvelopeState({
    snapshot: {
      published_at: "2026-11-30T20:00:00Z",
      observation_window: {
        start: "2026-11-01T00:00:00Z",
        end: "2026-11-30T00:00:00Z",
      },
      evidence_cutoff_at: null,
      validation: VALID_FLAGS,
      frontend_payload: {
        surfaces: [{ surface_id: "surf-1", surface_type: "NDVI_CLEAN" }],
        asmae_proof: {
          sentinel_proof: {
            s1_real_scene_count: 0,
            s2_real_scene_count: 0,
            proxy_scene_count: 0,
          },
        },
      },
    },
  });
  assert.equal(invalidSurfaces.state, "completed_invalid");
  assert.equal(invalidSurfaces.httpStatus, 422);
  assert.equal(invalidSurfaces.status, "invalid_envelope");
  assert.equal(invalidSurfaces.reason, "publication_identity_temporal_envelope_missing");
  assert.equal(invalidSurfaces.terminal, true);
  assert.equal(invalidSurfaces.shouldStopPolling, true);

  // 4b. completed_invalid (admitted scenes > 0 without evidence_cutoff_at)
  const invalidScenes = classifyPublicationEnvelopeState({
    snapshot: {
      published_at: "2026-11-30T20:00:00Z",
      observation_window: {
        start: "2026-11-01T00:00:00Z",
        end: "2026-11-30T00:00:00Z",
      },
      evidence_cutoff_at: null,
      validation: VALID_FLAGS,
      frontend_payload: {
        surfaces: [],
        asmae_proof: {
          sentinel_proof: {
            s1_real_scene_count: 1,
            s2_real_scene_count: 0,
            proxy_scene_count: 0,
          },
        },
      },
    },
  });
  assert.equal(invalidScenes.state, "completed_invalid");
  assert.equal(invalidScenes.httpStatus, 422);
  assert.equal(invalidScenes.status, "invalid_envelope");
  assert.equal(invalidScenes.reason, "publication_identity_temporal_envelope_missing");

  // 5. failed_expired (HTTP 409, failed, superseded, expired)
  for (const input of [
    { httpStatus: 409, snapshot: { error: "corrupt" } },
    { httpStatus: 200, snapshot: { workerState: { status: "failed" } } },
    { httpStatus: 200, snapshot: { workerState: { status: "superseded" } } },
    { httpStatus: 200, snapshot: { workerState: { status: "expired" } } },
  ]) {
    const res = classifyPublicationEnvelopeState(input);
    assert.equal(res.state, "failed_expired");
    assert.equal(res.terminal, true);
    assert.equal(res.shouldStopPolling, true);
  }
});

test("shouldStopPublicationPolling stops on terminal statuses and keeps polling while processing", () => {
  assert.equal(
    shouldStopPublicationPolling({
      httpStatus: 200,
      ok: true,
      body: { available: false, status: "generating", workerState: { status: "running" } },
    }),
    false,
  );

  for (const status of [400, 401, 403, 404, 409, 422]) {
    assert.equal(
      shouldStopPublicationPolling({ httpStatus: status, ok: false, body: {} }),
      true,
      `HTTP ${status} must stop polling immediately`,
    );
  }

  for (const body of [
    { available: false, status: "withheld", reason: "awaiting_scientific_admission", terminal: true },
    { available: false, reason: "awaiting_scientific_admission" },
    { available: false, terminal: true },
    { available: false, workerState: { status: "failed" } },
    { available: false, workerState: { status: "superseded" } },
    { available: false, workerState: { status: "expired" } },
  ]) {
    assert.equal(
      shouldStopPublicationPolling({ httpStatus: 200, ok: true, body }),
      true,
    );
  }
});

test("surfaces/latest route returns 200 withheld for Golden Plot 1 and 422 for malformed envelope", async () => {
  // Golden Plot 1: layer10_terminal, 0 surfaces, 0 scenes, evidence_cutoff_at: null
  const goldenHandler = buildRouteHandler({
    snapJson: {
      snapshot_id: "snap-golden-1",
      plot_id: "699d819a55a7933e54521aad",
      published_at: "2026-11-30T20:00:00Z",
      observation_window: {
        start: "2026-11-01T00:00:00Z",
        end: "2026-11-30T00:00:00Z",
      },
      evidence_cutoff_at: null,
      publication_authority: "DIAGNOSTIC_ONLY",
      validation: VALID_FLAGS,
      frontend_payload: {
        surfaces: [],
        publication_status: "VALID_DEGRADED",
        asmae_proof: {
          sentinel_proof: {
            s1_real_scene_count: 0,
            s2_real_scene_count: 0,
            proxy_scene_count: 0,
          },
        },
      },
    },
  });
  const goldenRes = await goldenHandler.POST(makeMockRequest("699d819a55a7933e54521aad"));
  assert.equal(goldenRes.status, 200);
  assert.equal(goldenRes.body.available, false);
  assert.equal(goldenRes.body.status, "withheld");
  assert.equal(goldenRes.body.reason, "awaiting_scientific_admission");
  assert.equal(goldenRes.body.terminal, true);
  assert.equal(goldenRes.body.evidence_cutoff_at, null, "must never synthesize evidence_cutoff_at");

  // Malformed envelope: surfaces > 0 without evidence_cutoff_at -> 422
  const invalidSurfacesHandler = buildRouteHandler({
    snapJson: {
      snapshot_id: "snap-invalid-1",
      plot_id: "plot-2",
      published_at: "2026-11-30T20:00:00Z",
      observation_window: {
        start: "2026-11-01T00:00:00Z",
        end: "2026-11-30T00:00:00Z",
      },
      evidence_cutoff_at: null,
      validation: VALID_FLAGS,
      frontend_payload: {
        surfaces: [{ surface_id: "s1", surface_type: "NDVI_CLEAN" }],
        asmae_proof: {
          sentinel_proof: { s1_real_scene_count: 0, s2_real_scene_count: 0, proxy_scene_count: 0 },
        },
      },
    },
  });
  const invalidSurfacesRes = await invalidSurfacesHandler.POST(makeMockRequest("plot-2"));
  assert.equal(invalidSurfacesRes.status, 422);
  assert.equal(invalidSurfacesRes.body.status, "invalid_envelope");
  assert.equal(invalidSurfacesRes.body.reason, "publication_identity_temporal_envelope_missing");
  assert.equal(invalidSurfacesRes.body.terminal, true);

  // Malformed envelope: admitted scenes > 0 without evidence_cutoff_at -> 422
  const invalidScenesHandler = buildRouteHandler({
    snapJson: {
      snapshot_id: "snap-invalid-2",
      plot_id: "plot-3",
      published_at: "2026-11-30T20:00:00Z",
      observation_window: {
        start: "2026-11-01T00:00:00Z",
        end: "2026-11-30T00:00:00Z",
      },
      evidence_cutoff_at: null,
      validation: VALID_FLAGS,
      frontend_payload: {
        surfaces: [],
        asmae_proof: {
          sentinel_proof: { s1_real_scene_count: 0, s2_real_scene_count: 3, proxy_scene_count: 0 },
        },
      },
    },
  });
  const invalidScenesRes = await invalidScenesHandler.POST(makeMockRequest("plot-3"));
  assert.equal(invalidScenesRes.status, 422);
  assert.equal(invalidScenesRes.body.status, "invalid_envelope");
  assert.equal(invalidScenesRes.body.reason, "publication_identity_temporal_envelope_missing");

  // Valid envelope -> 200 fresh
  const validHandler = buildRouteHandler({
    snapJson: {
      snapshot_id: "snap-valid-1",
      plot_id: "plot-4",
      published_at: "2026-11-30T20:00:00Z",
      evidence_cutoff_at: "2026-11-29T10:30:00Z",
      observation_window: {
        start: "2026-11-01T00:00:00Z",
        end: "2026-11-30T00:00:00Z",
      },
      validation: VALID_FLAGS,
      frontend_payload: {
        surfaces: [{ surface_id: "s1", surface_type: "NDVI_CLEAN" }],
        asmae_proof: {
          sentinel_proof: { s1_real_scene_count: 0, s2_real_scene_count: 2, proxy_scene_count: 0 },
        },
      },
    },
  });
  const validRes = await validHandler.POST(makeMockRequest("plot-4"));
  assert.equal(validRes.status, 200);
  assert.equal(validRes.body.status, "fresh");
  assert.equal(validRes.body.evidence_cutoff_at, "2026-11-29T10:30:00Z");

  // Fallback progRes branch consistency for terminal worker states vs active worker
  for (const workerStatusValue of ["failed", "superseded", "expired"]) {
    const failedFallback = buildRouteHandler({
      snapStatus: 404,
      snapJson: null,
      workerStatus: 200,
      workerJson: { status: workerStatusValue, terminal: true },
    });
    const res = await failedFallback.POST(makeMockRequest("plot-5"));
    assert.equal(res.status, 200);
    assert.equal(res.body.terminal, true);
    assert.equal(res.body.status, workerStatusValue);
  }

  const runningFallback = buildRouteHandler({
    snapStatus: 404,
    snapJson: null,
    workerStatus: 200,
    workerJson: { status: "running", terminal: false },
  });
  const runningRes = await runningFallback.POST(makeMockRequest("plot-6"));
  assert.equal(runningRes.status, 200);
  assert.equal(runningRes.body.status, "generating");
  assert.equal(runningRes.body.terminal, false);
});

function buildPollingHarnessFromSource(hookPath, startMarker, endMarker, deps) {
  const source = readFileSync(path.join(process.cwd(), hookPath), "utf8");
  const start = source.indexOf(startMarker);
  const end = source.indexOf(endMarker, start);
  assert.ok(start >= 0 && end > start, `missing polling slice in ${hookPath}`);
  const slice = source.slice(start, end);
  const js = ts.transpileModule(slice, {
    compilerOptions: { module: ts.ModuleKind.None, target: ts.ScriptTarget.ES2022 },
  }).outputText;

  return new Function(
    ...Object.keys(deps),
    `return async function runLoop() {\n${js}\n};`,
  )(...Object.values(deps));
}

test("useParcelAssessment polling loop stops after 1 call on withheld, 422, 409, and failed/expired, and succeeds on completed_valid", async () => {
  const scenarios = [
    {
      name: "withheld",
      responses: [
        {
          status: 200,
          ok: true,
          body: { available: false, status: "withheld", reason: "awaiting_scientific_admission", terminal: true },
        },
      ],
      expectedCalls: 1,
      expectedState: { status: "unavailable", reason: "awaiting_scientific_admission" },
    },
    {
      name: "422 invalid_envelope",
      responses: [
        {
          status: 422,
          ok: false,
          body: {
            available: false,
            status: "invalid_envelope",
            reason: "publication_identity_temporal_envelope_missing",
            terminal: true,
          },
        },
      ],
      expectedCalls: 1,
      expectedState: { status: "invalid", reason: "publication_identity_temporal_envelope_missing" },
    },
    {
      name: "409 validation failed",
      responses: [
        {
          status: 409,
          ok: false,
          body: {
            available: false,
            reason: "canonical_head_validation_failed",
            error: "Canonical publication head failed integrity validation",
          },
        },
      ],
      expectedCalls: 1,
      expectedState: { status: "invalid", reason: "Canonical publication head failed integrity validation" },
    },
    {
      name: "worker expired",
      responses: [
        {
          status: 200,
          ok: true,
          body: {
            available: false,
            status: "expired",
            terminal: true,
            workerState: { status: "expired" },
          },
        },
      ],
      expectedCalls: 1,
      expectedState: { status: "unavailable", reason: "worker_expired" },
    },
    {
      name: "processing then completed_valid",
      responses: [
        {
          status: 200,
          ok: true,
          body: { available: false, status: "generating", terminal: false, workerState: { status: "running" } },
        },
        {
          status: 200,
          ok: true,
          body: {
            available: true,
            status: "fresh",
            validation: VALID_FLAGS,
            published_at: "2026-11-30T20:00:00Z",
            evidence_cutoff_at: "2026-11-29T10:30:00Z",
            observation_window: { start: "2026-11-01T00:00:00Z", end: "2026-11-30T00:00:00Z" },
          },
        },
      ],
      expectedCalls: 2,
      expectedState: { status: "ready", assessment: { identity: { snapshotId: "snap-ok" } } },
    },
  ];

  for (const scenario of scenarios) {
    let calls = 0;
    let capturedState = null;
    const controller = new AbortController();
    const runLoop = buildPollingHarnessFromSource(
      "src/hooks/useParcelAssessment.tsx",
      "// Latch onto validated canonical publication head",
      "          if (isLatest()) {",
      {
        fetch: async () => {
          const r = scenario.responses[Math.min(calls, scenario.responses.length - 1)];
          calls += 1;
          return {
            status: r.status,
            ok: r.ok,
            json: async () => r.body,
          };
        },
        isLatest: () => true,
        controller,
        plotId: "plot-1",
        options: {},
        effectiveGeometry: null,
        effectiveCropCycleId: null,
        farmId: "farm-1",
        previousSnapshotId: "",
        classifyCanonicalHeadValidation,
        classifyPublicationEnvelopeState,
        shouldStopPublicationPolling,
        canonicalPublicationToAssessment: () => ({ identity: { snapshotId: "snap-ok" } }),
        isAssessmentStaleForGeometry: () => false,
        isAssessmentStaleForCropCycle: () => false,
        setRawPublication: () => {},
        setState: (s) => { capturedState = s; },
        setTimeout: (fn) => { fn(); return 0; },
      },
    );
    await runLoop();
    assert.equal(calls, scenario.expectedCalls, `${scenario.name}: unexpected call count`);
    assert.deepEqual(capturedState, scenario.expectedState, `${scenario.name}: unexpected state`);
  }
});

test("useLayer10 polling loop stops after 1 call on withheld, 422, 409, and failed/expired without unhandled rejection", async () => {
  const scenarios = [
    {
      name: "withheld",
      responses: [
        {
          status: 200,
          ok: true,
          body: { available: false, status: "withheld", reason: "awaiting_scientific_admission", terminal: true },
        },
      ],
      expectedCalls: 1,
      expectedPub: { data: null, error: "awaiting_scientific_admission" },
      expectThrow: false,
    },
    {
      name: "422 invalid_envelope",
      responses: [
        {
          status: 422,
          ok: false,
          body: {
            available: false,
            status: "invalid_envelope",
            reason: "publication_identity_temporal_envelope_missing",
            terminal: true,
          },
        },
      ],
      expectedCalls: 1,
      expectThrow: /publication_identity_temporal_envelope_missing/,
    },
    {
      name: "409",
      responses: [
        {
          status: 409,
          ok: false,
          body: { available: false, reason: "canonical_head_validation_failed", error: "Head invalid" },
        },
      ],
      expectedCalls: 1,
      expectThrow: /Head invalid/,
    },
    {
      name: "expired worker",
      responses: [
        {
          status: 200,
          ok: true,
          body: { available: false, status: "expired", terminal: true, workerState: { status: "expired" } },
        },
      ],
      expectedCalls: 1,
      expectThrow: /expired/,
    },
    {
      name: "processing then completed_valid",
      responses: [
        {
          status: 200,
          ok: true,
          body: { available: false, status: "generating", terminal: false, workerState: { status: "running" } },
        },
        {
          status: 200,
          ok: true,
          body: { available: true, status: "fresh", validation: VALID_FLAGS },
        },
      ],
      expectedCalls: 2,
      expectThrow: false,
      expectedRunData: { ok: true },
    },
  ];

  for (const scenario of scenarios) {
    let calls = 0;
    let capturedPub = null;
    let runDataRef = null;
    const controller = new AbortController();
    const runLoop = buildPollingHarnessFromSource(
      "src/hooks/useLayer10.ts",
      "          for (let attempt = 0; attempt < 40 && isLatestRequest(); attempt += 1) {",
      "          if (!runData) {",
      {
        fetch: async () => {
          const r = scenario.responses[Math.min(calls, scenario.responses.length - 1)];
          calls += 1;
          return {
            status: r.status,
            ok: r.ok,
            json: async () => r.body,
          };
        },
        isLatestRequest: () => true,
        controller,
        plotId: "plot-1",
        runData: null,
        classifyCanonicalHeadValidation,
        classifyPublicationEnvelopeState,
        shouldStopPublicationPolling,
        canonicalPublicationToRunData: () => {
          runDataRef = { ok: true };
          return runDataRef;
        },
        setPublication: (pub) => { capturedPub = pub; },
        setTimeout: (fn) => { fn(); return 0; },
        clearTimeout: () => {},
      },
    );

    if (scenario.expectThrow) {
      await assert.rejects(() => runLoop(), scenario.expectThrow, `${scenario.name}: expected integrity/failure throw`);
    } else {
      await runLoop();
      if (scenario.expectedPub) {
        assert.deepEqual(capturedPub, scenario.expectedPub, `${scenario.name}: unexpected publication state`);
      }
      if (scenario.expectedRunData) {
        assert.deepEqual(runDataRef, scenario.expectedRunData, `${scenario.name}: expected runData adoption`);
      }
    }
    assert.equal(calls, scenario.expectedCalls, `${scenario.name}: unexpected call count`);
  }
});

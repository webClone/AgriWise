import { NextRequest, NextResponse } from "next/server";
import { authorizePlot } from "@/lib/agribrain/authorize-plot";
import { buildSignedInternalHeaders } from "@/lib/agribrain/internal-service-auth";

export const runtime = "nodejs";

const AGRIBRAIN_URL = process.env.AGRIBRAIN_API_URL || "http://127.0.0.1:8000";

export async function GET(request: NextRequest) {
  try {
    const searchParams = request.nextUrl.searchParams;
    const plotId = searchParams.get("plotId")?.trim() || "";
    const farmId = searchParams.get("farmId")?.trim() || undefined;
    const asOf = searchParams.get("asOf")?.trim() || "";
    const knowledgeCutoff = searchParams.get("knowledgeCutoff")?.trim() || "";
    const mode = searchParams.get("mode")?.trim() || "";

    if (!plotId) {
      return NextResponse.json(
        { success: false, error: "plotId query parameter is required" },
        { status: 400 },
      );
    }

    const access = await authorizePlot(plotId, farmId);
    if (!access.plot) {
      return NextResponse.json(
        {
          success: false,
          error: access.status === 401 ? "Authentication required" : "Plot not found",
        },
        { status: access.status },
      );
    }

    const tenantId = access.userId || access.plot.farm?.userId;
    if (!tenantId) {
      return NextResponse.json(
        { success: false, error: "Plot tenant owner identity missing" },
        { status: 403 },
      );
    }

    const forwardParams = new URLSearchParams();
    const pairList: Array<[string, string]> = [];
    if (mode === "head") {
      const headPath = `/v2/plots/${encodeURIComponent(plotId)}/worldline-head`;
      const signedHeadHeaders = buildSignedInternalHeaders(
        "GET",
        headPath,
        {
          tenantId: tenantId.trim(),
          farmId: access.plot.farmId.trim(),
          plotId: plotId.trim(),
        },
        "",
        [],
      );
      const headUpstream = await fetch(`${AGRIBRAIN_URL}${headPath}`, {
        method: "GET",
        headers: { ...signedHeadHeaders },
        cache: "no-store",
      });
      if (!headUpstream.ok) {
        const errText = await headUpstream.text();
        return NextResponse.json(
          {
            success: false,
            error: `AgriBrain worldline-head returned ${headUpstream.status}`,
            details: errText.slice(0, 300),
          },
          { status: headUpstream.status },
        );
      }
      const headData = await headUpstream.json();
      return NextResponse.json({ success: true, data: headData }, { status: 200 });
    }

    if (asOf) {
      forwardParams.set("as_of", asOf);
      pairList.push(["as_of", asOf]);
    }
    if (knowledgeCutoff) {
      forwardParams.set("knowledge_cutoff", knowledgeCutoff);
      pairList.push(["knowledge_cutoff", knowledgeCutoff]);
    }

    const targetPath = `/v2/plots/${encodeURIComponent(plotId)}/historical-intelligence`;
    const qs = forwardParams.toString();
    const signedHeaders = buildSignedInternalHeaders(
      "GET",
      targetPath,
      {
        tenantId: tenantId.trim(),
        farmId: access.plot.farmId.trim(),
        plotId: plotId.trim(),
      },
      "",
      pairList,
    );

    const upstream = await fetch(`${AGRIBRAIN_URL}${targetPath}${qs ? `?${qs}` : ""}`, {
      method: "GET",
      headers: {
        ...signedHeaders,
      },
      cache: "no-store",
    });

    if (!upstream.ok) {
      const errText = await upstream.text();
      return NextResponse.json(
        {
          success: false,
          error: `AgriBrain historical-intelligence returned ${upstream.status}`,
          details: errText.slice(0, 300),
        },
        { status: upstream.status },
      );
    }

    const data = await upstream.json();
    return NextResponse.json({ success: true, data }, { status: 200 });
  } catch (error) {
    console.error("[historical-intelligence] GET failed:", error);
    return NextResponse.json(
      {
        success: false,
        error: "Failed to load historical intelligence",
        details: error instanceof Error ? error.message : String(error),
      },
      { status: 500 },
    );
  }
}

export async function POST(request: NextRequest) {
  try {
    const bodyObj = await request.json().catch(() => ({}));
    const plotId = String(bodyObj?.plotId || "").trim();
    const farmId = bodyObj?.farmId ? String(bodyObj.farmId).trim() : undefined;

    if (!plotId) {
      return NextResponse.json(
        { success: false, error: "plotId is required" },
        { status: 400 },
      );
    }

    const access = await authorizePlot(plotId, farmId);
    if (!access.plot) {
      return NextResponse.json(
        {
          success: false,
          error: access.status === 401 ? "Authentication required" : "Plot not found",
        },
        { status: access.status },
      );
    }

    const tenantId = access.userId || access.plot.farm?.userId;
    if (!tenantId) {
      return NextResponse.json(
        { success: false, error: "Plot tenant owner identity missing" },
        { status: 403 },
      );
    }

    const action = String(bodyObj?.action || "reconcile_prospective").trim();
    const isAutonomousCycle = action === "autonomous_cycle";
    const forwardBody = JSON.stringify(
      isAutonomousCycle
        ? {
            issue_next_forecasts: bodyObj?.issueNextForecasts !== false,
            discover_from_scene_store: bodyObj?.discoverFromSceneStore !== false,
          }
        : {
            as_of_time: bodyObj?.asOfTime || undefined,
            issue_next_forecasts: Boolean(bodyObj?.issueNextForecasts),
          },
    );
    const targetPath = isAutonomousCycle
      ? `/v2/plots/${encodeURIComponent(plotId)}/autonomous-cycle`
      : `/v2/plots/${encodeURIComponent(plotId)}/prospective-observations/reconcile`;
    const signedHeaders = buildSignedInternalHeaders(
      "POST",
      targetPath,
      {
        tenantId: tenantId.trim(),
        farmId: access.plot.farmId.trim(),
        plotId: plotId.trim(),
      },
      forwardBody,
      [],
    );

    const upstream = await fetch(`${AGRIBRAIN_URL}${targetPath}`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...signedHeaders,
      },
      body: forwardBody,
      cache: "no-store",
    });

    if (!upstream.ok) {
      const errText = await upstream.text();
      return NextResponse.json(
        {
          success: false,
          error: `AgriBrain prospective reconcile returned ${upstream.status}`,
          details: errText.slice(0, 300),
        },
        { status: upstream.status },
      );
    }

    const data = await upstream.json();
    return NextResponse.json({ success: true, data }, { status: 200 });
  } catch (error) {
    console.error("[historical-intelligence] POST failed:", error);
    return NextResponse.json(
      {
        success: false,
        error: "Failed to reconcile prospective observations",
        details: error instanceof Error ? error.message : String(error),
      },
      { status: 500 },
    );
  }
}

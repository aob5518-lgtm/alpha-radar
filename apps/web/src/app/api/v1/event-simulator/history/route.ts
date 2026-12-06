export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  const headers = {
    "cache-control": "no-store",
    "content-type": "application/json",
  };
  if (process.env.EVENT_SIMULATOR_ENABLED !== "true") {
    return Response.json(
      { error: "simulator_disabled" },
      { status: 404, headers },
    );
  }
  const target = new URL(
    "/api/v1/event-simulator/history",
    process.env.API_URL ?? "http://localhost:8000",
  );
  target.search = new URL(request.url).search;
  try {
    const response = await fetch(target, {
      cache: "no-store",
      signal: AbortSignal.timeout(6000),
    });
    return new Response(await response.text(), {
      status: response.status,
      headers,
    });
  } catch {
    return Response.json(
      { error: "simulator_unavailable" },
      { status: 503, headers },
    );
  }
}

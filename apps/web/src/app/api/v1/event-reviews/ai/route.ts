export const dynamic = "force-dynamic";

async function proxy(request: Request) {
  const headers = {
    "Cache-Control": "no-store",
    "Content-Type": "application/json",
  };
  const post = request.method === "POST";
  const authorization = request.headers.get("authorization");
  if (
    post &&
    (request.headers.get("sec-fetch-site") === "cross-site" ||
      !authorization ||
      !request.headers.get("content-type")?.startsWith("application/json"))
  )
    return Response.json(
      { error: "operator_required" },
      { status: 401, headers },
    );
  try {
    const target = new URL(
      "/api/v1/event-reviews/ai",
      process.env.API_URL ?? "http://localhost:8000",
    );
    target.search = new URL(request.url).search;
    const body = post ? await request.text() : undefined;
    if (body && body.length > 1024)
      return Response.json(
        { error: "invalid_review_input" },
        { status: 413, headers },
      );
    const upstream = await fetch(target, {
      method: request.method,
      headers:
        post && authorization ? { ...headers, authorization } : undefined,
      body,
      cache: "no-store",
      signal: AbortSignal.timeout(post ? 45_000 : 6_000),
    });
    return new Response(await upstream.text(), {
      status: upstream.status,
      headers,
    });
  } catch {
    return Response.json(
      { error: "paper_review_unavailable" },
      { status: 503, headers },
    );
  }
}

export const GET = proxy;
export const POST = proxy;

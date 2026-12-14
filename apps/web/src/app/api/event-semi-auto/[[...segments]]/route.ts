import { modelSettingsResponse } from "@/lib/ai/review-settings";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ segments?: string[] }> };
const uuid = "[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}";
const cookieName = "__Secure-alpha_radar_operator";
const sessionHeader = "x-alpha-radar-operator-session";
const alertRoutes: Record<string, RegExp> = {
  GET: /^alerts(?:\/(?:config|devices|history))?$/,
  POST: new RegExp(`^alerts/devices(?:/${uuid}/test)?$`, "i"),
  DELETE: new RegExp(`^alerts/devices/${uuid}$`, "i"),
};
const simulatorRoutes: Record<string, string> = {
  "POST simulator": "/event-simulator",
  "PATCH simulator": "/event-simulator",
  "PUT simulator/recovery-settings": "/event-simulator/recovery-settings",
  "PUT simulator/horizon-settings": "/event-simulator/horizon-settings",
  "PUT simulator/money-management": "/event-simulator/money-management",
  "PUT simulator/profit-protection-settings":
    "/event-simulator/profit-protection-settings",
  "POST simulator/review": "/event-reviews/ai",
};

async function proxy(request: Request, context: Context): Promise<Response> {
  const headers = {
    "cache-control": "private, no-store",
    "content-type": "application/json",
  };
  const error = (status: number, code: string) =>
    Response.json({ error: { code } }, { status, headers });
  const path = ((await context.params).segments ?? []).join("/");
  const { method } = request;
  const sessionRoute = path === "session";
  const modelSettings =
    (path === "simulator/review-model" && ["GET", "PUT"].includes(method)) ||
    (path === "simulator/review-model/test" && method === "POST");
  const alerts = alertRoutes[method]?.test(path);
  const simulator = Object.hasOwn(simulatorRoutes, method + " " + path)
    ? simulatorRoutes[method + " " + path]
    : undefined;
  if (
    process.env.EVENT_ALERTS_ENABLED !== "true" ||
    process.env.EVENT_SIGNAL_SHADOW_ENABLED !== "true" ||
    !(
      alerts ||
      ((simulator || modelSettings) &&
        process.env.EVENT_SIMULATOR_ENABLED === "true") ||
      (sessionRoute && ["GET", "POST", "DELETE"].includes(method))
    )
  )
    return error(404, "alerts_unavailable");
  const origin = request.headers.get("origin");
  const host = request.headers.get("host");
  if (
    request.headers.get("sec-fetch-site") === "cross-site" ||
    (origin && origin !== `https://${host}` && origin !== `http://${host}`)
  )
    return error(403, "operator_required");
  const session = request.headers
    .get("cookie")
    ?.match(
      new RegExp(`(?:^|;\\s*)${cookieName}=([a-zA-Z0-9_-]{43})(?=;|$)`),
    )?.[1];
  const logout = sessionRoute && method === "DELETE";
  const pair = sessionRoute && method === "POST";
  if (!pair && !logout && !session) return error(401, "operator_required");
  if (
    method !== "GET" &&
    (!origin || request.headers.get("sec-fetch-site") === "same-site")
  )
    return error(403, "operator_required");
  const mutating = method === "POST" || method === "PATCH" || method === "PUT";
  if (
    mutating &&
    !request.headers.get("content-type")?.startsWith("application/json")
  )
    return error(415, "invalid_request");
  try {
    const target = new URL(
      "/api/v1" +
        (simulator ??
          "/event-alerts" +
            (sessionRoute ? "/session" : path.slice("alerts".length))),
      process.env.API_URL ?? "http://localhost:8000",
    );
    const body = mutating ? await request.text() : undefined;
    if (body && body.length > 8192) return error(413, "invalid_request");
    const upstream = new Headers({ "content-type": "application/json" });
    if (session) upstream.set(sessionHeader, session);
    if (modelSettings) {
      const verified = await fetch(
        new URL("/api/v1/event-alerts/session", target),
        {
          method: "GET",
          headers: upstream,
          cache: "no-store",
          redirect: "error",
          signal: AbortSignal.timeout(4000),
        },
      );
      if (verified.status !== 204)
        return error(verified.status === 401 ? 401 : 503, "operator_required");
      return await modelSettingsResponse(method, body);
    }
    const response = await fetch(target, {
      method,
      body,
      cache: "no-store",
      redirect: "error",
      headers: upstream,
      signal: AbortSignal.timeout(path === "simulator/review" ? 45_000 : 6000),
    });
    const outgoing = new Headers(headers);
    if (response.status === 204 && (pair || logout)) {
      const cookie = response.headers.get("set-cookie");
      if (cookie?.startsWith(cookieName + "="))
        outgoing.set("set-cookie", cookie);
    }
    return new Response(
      response.status === 204 ? null : await response.text(),
      { status: response.status, headers: outgoing },
    );
  } catch {
    return error(503, "alerts_unavailable");
  }
}

export const GET = proxy;
export const POST = proxy;
export const PATCH = proxy;
export const PUT = proxy;
export const DELETE = proxy;

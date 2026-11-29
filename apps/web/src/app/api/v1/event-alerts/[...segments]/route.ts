import { validAlertId } from "@/lib/event-alerts";

export const dynamic = "force-dynamic";

export async function GET(
  _: Request,
  { params }: { params: Promise<{ segments: string[] }> },
) {
  const { segments } = await params;
  const [kind, id] = segments;
  const path =
    (kind === "live" || kind === "monitor") && segments.length === 1
      ? "/" + kind
      : kind === "signals" && segments.length === 2 && validAlertId(id)
        ? "/signals/" + id
        : null;
  const headers = {
    "Cache-Control": "no-store",
    "Content-Type": "application/json",
  };
  if (!path)
    return Response.json(
      { error: { code: "not_found" } },
      { status: 404, headers },
    );
  try {
    const target = new URL(
      "/api/v1/event-alerts" + path,
      process.env.API_URL ?? "http://localhost:8000",
    );
    const upstream = await fetch(target, {
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(6000),
    });
    return new Response(await upstream.text(), {
      status: upstream.status,
      headers,
    });
  } catch {
    return Response.json(
      { error: { code: "alerts_unavailable" } },
      { status: 503, headers },
    );
  }
}

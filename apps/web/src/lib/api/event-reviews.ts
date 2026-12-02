import type { StrategyReview } from "@alpha-radar/types/event-reviews";

export function reviewRequest(request: Request, refresh = false) {
  const target = new URL(
    "/api/v1/event-reviews",
    process.env.API_URL ?? "http://localhost:8000",
  );
  const source = new URL(request.url);
  for (const key of ["session_id", "period", "date"]) {
    const value = source.searchParams.get(key);
    if (value !== null) target.searchParams.set(key, value);
  }
  if (refresh || source.searchParams.get("refresh") === "true")
    target.searchParams.set("refresh", "true");
  return fetch(target, {
    cache: "no-store",
    signal: AbortSignal.timeout(7000),
  });
}

export async function readReview(
  request: Request,
  refresh = false,
): Promise<StrategyReview | Response> {
  const response = await reviewRequest(request, refresh);
  return response.ok
    ? ((await response.json()) as StrategyReview)
    : Response.json(
        { error: "review_unavailable" },
        { status: response.status },
      );
}

import { reviewRequest } from "@/lib/api/event-reviews";

export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  try {
    const upstream = await reviewRequest(request);
    const headers = new Headers({
      "content-type": "application/json",
      "cache-control": "no-store",
    });
    const cache = upstream.headers.get("x-review-cache");
    if (cache) headers.set("x-review-cache", cache);
    return new Response(upstream.body, { status: upstream.status, headers });
  } catch {
    return Response.json({ error: "review_unavailable" }, { status: 503 });
  }
}

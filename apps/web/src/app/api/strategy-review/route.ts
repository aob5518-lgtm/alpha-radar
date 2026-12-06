export const dynamic = "force-dynamic";

export function GET() {
  return Response.json(
    { error: "review_endpoint_moved", path: "/api/v1/event-reviews/ai" },
    { status: 410, headers: { "Cache-Control": "no-store" } },
  );
}

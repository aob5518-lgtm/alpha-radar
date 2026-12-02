import type { ReviewSummary } from "@alpha-radar/types/event-reviews";

import { createAnalystProvider } from "@/lib/ai/runtime";
import { analystClientId, getAnalystLimiter } from "@/lib/ai/rate-limit";
import {
  lockSummary,
  readSummary,
  reviewCache,
  reviewPrompt,
  summaryKey,
  summarySchema,
  validateSummary,
} from "@/lib/ai/strategy-review";
import { readReview } from "@/lib/api/event-reviews";

export const dynamic = "force-dynamic";

function result(body: object, status = 200) {
  return Response.json(body, {
    status,
    headers: { "Cache-Control": "no-store" },
  });
}

async function summary(request: Request) {
  const generating = request.method === "POST";
  const provider = createAnalystProvider();
  if (!provider) return result({ error: "review_ai_unavailable" }, 503);
  const url = new URL(request.url);
  const locale = url.searchParams.get("locale") === "en" ? "en" : "zh-CN";
  const expected = url.searchParams.get("fingerprint") ?? "";
  if (!/^[a-f0-9]{64}$/.test(expected))
    return result({ error: "invalid_review_snapshot" }, 422);
  try {
    const report = await readReview(request, generating);
    if (report instanceof Response) return report;
    if (report.fingerprint !== expected)
      return result({ error: "review_updated" }, 409);
    const cache = await reviewCache();
    const key = summaryKey(report, provider.model, locale);
    const cached = await readSummary(cache, key, report);
    if (!generating || (cached && url.searchParams.get("regenerate") !== "1"))
      return result({ summary: cached });
    const unlock = await lockSummary(cache, key);
    if (!unlock) return result({ error: "review_ai_running" }, 409);
    try {
      const latest = await readSummary(cache, key, report);
      if (
        latest &&
        (latest.generated_at !== cached?.generated_at ||
          url.searchParams.get("regenerate") !== "1")
      )
        return result({ summary: latest });
      const limiter = await getAnalystLimiter();
      const lease = await limiter.acquire(analystClientId(request));
      if (!lease.acquired)
        return result({ error: "analyst_rate_limited" }, 429);
      try {
        const facts = { ...report, equity: undefined };
        const sections = validateSummary(
          await provider.structured(
            "alpha_radar_strategy_review",
            reviewPrompt(report, locale),
            facts,
            summarySchema,
            report.period === "monthly"
              ? 3200
              : report.period === "weekly"
                ? 2400
                : 1600,
          ),
          report,
        );
        const summary: ReviewSummary = {
          sections,
          generated_at: new Date().toISOString(),
          statistics_cutoff: report.cutoff,
          observed_through: report.observed_through,
          model: provider.model,
          fingerprint: expected,
        };
        await cache.set(key, JSON.stringify(summary), { EX: 30 * 86400 });
        return result({ summary });
      } catch {
        return result({ error: "review_ai_provider_failed" }, 502);
      } finally {
        await limiter.release(lease).catch(() => {});
      }
    } finally {
      await unlock().catch(() => {});
    }
  } catch {
    return result({ error: "review_ai_unavailable" }, 503);
  }
}

export const GET = summary;
export async function POST(request: Request) {
  if (
    request.headers.get("sec-fetch-site") === "cross-site" ||
    request.headers.get("content-type") !== "application/json"
  )
    return result({ error: "invalid_review_request" }, 422);
  return summary(request);
}

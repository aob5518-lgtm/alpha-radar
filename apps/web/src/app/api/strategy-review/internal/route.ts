import { timingSafeEqual } from "node:crypto";

import { createAnalystProvider } from "@/lib/ai/runtime";
import { getAnalystLimiter } from "@/lib/ai/rate-limit";
import { configuredProvider, reviewSettings } from "@/lib/ai/review-settings";

export const dynamic = "force-dynamic";

const limit = { daily: 1200, weekly: 1700, monthly: 2200 };
const fields = [
  "overall",
  "comparisons",
  "losses",
  "risk_and_recovery",
  "suggestions",
];
const schema = {
  type: "object",
  additionalProperties: false,
  required: fields,
  properties: Object.fromEntries(
    fields.map((key) => [key, { type: "string" }]),
  ),
};
const instructions = [
  "你是 Alpha Radar 正式模拟账本的只读复盘助手。所有字段使用简体中文，每段简短。",
  "关键数值由后台账本计算，只能引用输入，不能重新计算、改写或补造统计。",
  "按整体表现、普通与强信号及标的期限差异、失败共性、连亏回撤及影子恢复、下一步研究建议分段。",
  "说明分组样本量。影子盈亏是假设值，不能并入正式模拟盈亏。恢复后的样本不能证明恢复提高了命中率。",
  "失败样本仅供复盘，比较已有胜负证据覆盖。明确区分观察到的相关性和未经验证的原因。",
  "证据不足时明确说明。不能编造行情、失败原因或预测优势。不要给出交易、下注或执行指令。",
].join("\n");

function internalAuthorization(request: Request) {
  const token = process.env.PAPER_REVIEW_INTERNAL_TOKEN ?? "";
  const expected = Buffer.from("Bearer " + token);
  const supplied = Buffer.from(request.headers.get("authorization") ?? "");
  return (
    token.length >= 32 &&
    expected.length === supplied.length &&
    timingSafeEqual(supplied, expected)
  );
}

export async function POST(request: Request) {
  const headers = { "Cache-Control": "no-store" };
  const reply = (data: object, status = 200) =>
    Response.json(data, { headers, status });
  if (!internalAuthorization(request))
    return reply({ error: "internal_only" }, 401);
  try {
    const raw = await request.text();
    if (Buffer.byteLength(raw) > 16_384)
      return reply({ error: "review_input_too_large" }, 413);
    const facts = JSON.parse(raw) as {
      period?: unknown;
      automatic?: unknown;
    } | null;
    const period = facts?.period;
    if (
      !facts ||
      (period !== "daily" && period !== "weekly" && period !== "monthly")
    )
      return reply({ error: "invalid_review_input" }, 422);
    const settings = await reviewSettings();
    if (facts.automatic === true && !settings.automatic)
      return reply({ error: "automatic_review_disabled" }, 409);
    const provider = settings.saved
      ? configuredProvider(settings.config)
      : createAnalystProvider();
    if (!provider) return reply({ error: "review_ai_disabled" }, 503);
    const limiter = await getAnalystLimiter();
    const lease = await limiter.acquire("scheduled-paper-review");
    if (!lease.acquired) return reply({ error: "analyst_rate_limited" }, 429);
    try {
      const output = await provider.structuredWithUsage(
        "alpha_radar_paper_review",
        instructions,
        facts,
        schema,
        limit[period],
      );
      const sections: Record<string, string> = {};
      for (const key of fields) {
        const value = output.value[key];
        if (
          typeof value !== "string" ||
          !value.trim() ||
          value.length > 1000 ||
          (settings.config.api_key && value.includes(settings.config.api_key))
        )
          return reply({ error: "invalid_review_output" }, 502);
        sections[key] = value.trim();
      }
      return reply({ sections, model: provider.model, usage: output.usage });
    } finally {
      await limiter.release(lease).catch(() => {});
    }
  } catch {
    return reply({ error: "review_ai_provider_failed" }, 502);
  }
}

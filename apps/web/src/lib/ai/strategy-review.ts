import { createHash, randomUUID } from "node:crypto";
import { createClient } from "redis";
import type {
  ReviewSummary,
  ReviewSummarySections,
  StrategyReview,
} from "@alpha-radar/types/event-reviews";

const promptVersion = "strategy-review-v1.4";
const fields = [
  "overall",
  "strengths",
  "concerns",
  "limitations",
  "research",
] as const;
const bounds = {
  daily: [200, 400],
  weekly: [400, 700],
  monthly: [600, 1000],
} as const;

export const summarySchema = {
  type: "object",
  additionalProperties: false,
  required: fields,
  properties: Object.fromEntries(
    fields.map((key) => [key, { type: "string" }]),
  ),
};

export function summaryKey(
  report: StrategyReview,
  model: string,
  locale: string,
) {
  const scope = [
    report.session.id,
    report.period,
    report.start,
    report.end,
    report.fingerprint,
    model,
    promptVersion,
    locale,
  ];
  return (
    "alpha-radar:review:ai:" +
    createHash("sha256").update(JSON.stringify(scope)).digest("hex")
  );
}

export function validateSummary(
  value: Record<string, unknown>,
  report: StrategyReview,
) {
  const maximum = bounds[report.period][1];
  const sections: Partial<ReviewSummarySections> = {};
  let length = 0;
  for (const field of fields) {
    const section = value[field];
    if (typeof section !== "string" || !section.trim())
      throw Error("invalid_review_summary");
    sections[field] = section.trim();
    length += [...section].length;
  }
  if (length > maximum * 2) throw Error("review_summary_too_long");
  return sections as ReviewSummarySections;
}

export function reviewPrompt(report: StrategyReview, locale: string) {
  const [minimum, maximum] = bounds[report.period];
  const length =
    locale === "zh-CN"
      ? `${minimum}–${maximum} Chinese characters`
      : `roughly ${Math.floor(minimum / 2)}–${Math.floor(maximum / 2)} English words`;
  const recovery = report.recovery
    ? " Distinguish period paper P&L, shadow hypothetical P&L by order creation period, and separately documented historical counterfactuals. Group post-recovery orders by recovery time, observed across periods up to the stated follow-up cutoff or the next risk episode. Use actual sample counts and distinguish missing orders, pending settlement, and completed outcomes. Do not infer improvements in later hit rates or profitability from one verification hit."
    : "";
  return `Write an Alpha Radar historical paper-strategy review in ${locale}, ${length} total, in the supplied five JSON sections: overall performance, strengths, concerns, risk and data limits, next research priorities. Use only the supplied deterministic statistics and frozen assumptions. Treat absent values as unknown. Cite concrete group names and sample counts where supported. Distinguish the session signal inclusion limit, period funds cutoff, signal outcome observation cutoff and warning observation cutoff. Treat truncated warning outcomes as unknown. Describe warning coverage as based on recorded data. The first persisted warning proves one record at that time. Downtime, failed writes and rollbacks can leave gaps. Refer to unmatched strong signals as having no recorded prior warning. Never infer that a warning did not occur or merge historical replay with actual records. Preserve the distinction between simulated payout and actual returns. Treat Wilson intervals as descriptive and note possible correlation. Never invent prices, macro events, market history, delivery receipts or causal claims. A provider acceptance establishes service acceptance only. Never give live betting instructions, stake sizing, future performance claims, or strategy changes. For tiny or empty samples describe what can be studied next. For open periods respect the comparison's cutoff and same_elapsed flag. Discuss daily contributions and drawdown, weekly condition differences, or monthly concentration and stability according to the report period.${recovery}`;
}

async function connectReviewCache() {
  const client = createClient({
    url: process.env.REDIS_URL ?? "redis://localhost:6379/0",
    socket: { connectTimeout: 1200, reconnectStrategy: false },
    disableOfflineQueue: true,
  });
  client.on("error", () => {});
  await client.connect();
  return client;
}
let connection: ReturnType<typeof connectReviewCache> | undefined;
export function reviewCache() {
  connection ??= connectReviewCache().catch((error: unknown) => {
    connection = undefined;
    throw error;
  });
  return connection;
}

export async function readSummary(
  cache: Awaited<ReturnType<typeof reviewCache>>,
  key: string,
  report: StrategyReview,
) {
  const raw = await cache.get(key);
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as ReviewSummary;
    if (value.fingerprint !== report.fingerprint) return null;
    validateSummary(value.sections, report);
    return value;
  } catch {
    return null;
  }
}

export async function lockSummary(
  cache: Awaited<ReturnType<typeof reviewCache>>,
  key: string,
) {
  const lock = key + ":lock";
  const token = randomUUID();
  if ((await cache.set(lock, token, { NX: true, EX: 45 })) !== "OK")
    return null;
  return async () => {
    await cache.eval(
      "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) else return 0 end",
      { keys: [lock], arguments: [token] },
    );
  };
}

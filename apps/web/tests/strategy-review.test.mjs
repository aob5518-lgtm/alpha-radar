import assert from "node:assert/strict";
import test from "node:test";
import {
  lockSummary,
  readSummary,
  reviewPrompt,
  summaryKey,
  validateSummary,
} from "../src/lib/ai/strategy-review.ts";

const report = {
  session: { id: "review-session" },
  period: "daily",
  start: "2026-12-01T16:00:00Z",
  end: "2026-12-02T16:00:00Z",
  fingerprint: "snapshot-a",
};

test("summary cache isolates period, model, locale and exact statistics fingerprint", async () => {
  const key = summaryKey(report, "model-a", "zh-CN");
  for (const other of [
    summaryKey({ ...report, fingerprint: "snapshot-b" }, "model-a", "zh-CN"),
    summaryKey({ ...report, period: "monthly" }, "model-a", "zh-CN"),
    summaryKey({ ...report, session: { id: "other" } }, "model-a", "zh-CN"),
    summaryKey(report, "model-b", "zh-CN"),
    summaryKey(report, "model-a", "en"),
  ])
    assert.notEqual(key, other);
  const sections = {
    overall: "总体",
    strengths: "优势",
    concerns: "问题",
    limitations: "局限",
    research: "研究重点",
  };
  const saved = { fingerprint: report.fingerprint, sections };
  const cache = { get: async () => JSON.stringify(saved) };
  assert.deepEqual(await readSummary(cache, key, report), saved);
  assert.equal(
    await readSummary(cache, key, { ...report, fingerprint: "changed" }),
    null,
  );
  assert.throws(() => validateSummary({ ...sections, overall: "" }, report));
  assert.throws(() =>
    validateSummary({ ...sections, overall: "样".repeat(1001) }, report),
  );
});

test("concurrent AI generations acquire a single lease and failure permits retry", async () => {
  const values = new Map();
  const cache = {
    async set(key, value, options) {
      assert.equal(options.NX, true);
      assert.ok(options.EX > 30);
      if (values.has(key)) return null;
      values.set(key, value);
      return "OK";
    },
    async eval(_script, { keys: [key], arguments: [token] }) {
      if (values.get(key) === token) values.delete(key);
    },
  };
  const simultaneous = await Promise.all(
    Array.from({ length: 8 }, () => lockSummary(cache, "one")),
  );
  const acquired = simultaneous.filter(Boolean);
  assert.equal(acquired.length, 1);
  await acquired[0]();
  assert.equal(typeof (await lockSummary(cache, "one")), "function");
});

test("AI treats a truncated observation and missing warning records as unknown", () => {
  const prompt = reviewPrompt(report, "zh-CN");
  assert.match(prompt, /truncated warning outcomes as unknown/);
  assert.match(prompt, /no recorded prior warning/);
  assert.match(prompt, /Never infer that a warning did not occur/);
});

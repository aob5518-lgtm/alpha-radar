import assert from "node:assert/strict";
import test from "node:test";
import { calculateTechnicalContext as oracle } from "./fixtures/production-v1/technical-context.ts";
import { calculateTechnicalContext } from "../src/lib/market/technical-context.ts";
import { fixtureHistory, btcId, ethId } from "./helpers/chart-fixtures.mjs";

function sample(interval, id, shape, count = 320) {
  const h = fixtureHistory(interval, id, count);
  h.items = h.items.map((c, i) => {
    const center =
      shape === "up"
        ? 100 + i * 0.3 + Math.sin(i / 5) * 2
        : shape === "down"
          ? 400 - i * 0.3 + Math.sin(i / 5) * 2
          : shape === "drop"
            ? 200 +
              Math.sin(i / 5) * 2 -
              (i > count - 5 ? (i - count + 5) * 6 : 0)
            : shape === "rise"
              ? 200 +
                Math.sin(i / 5) * 2 +
                (i > count - 5 ? (i - count + 5) * 6 : 0)
              : 200 + Math.sin(i / 5) * 8;
    return {
      ...c,
      open: String(center - 0.2),
      high: String(center + 1),
      low: String(center - 1),
      close: String(center),
    };
  });
  return h;
}
for (const id of [btcId, ethId])
  for (const interval of ["15m", "1h"])
    for (const shape of ["up", "down", "range", "drop", "rise"]) {
      test(`Analyst keeps the same structural levels and trend ${id} ${interval} ${shape}`, () => {
        const h = sample(interval, id, shape),
          higher = sample(interval === "15m" ? "1h" : "4h", id, "range");
        const price = Number(h.items.at(-1).close);
        const before = oracle(h.items, price, interval, higher.items, id);
        const after = calculateTechnicalContext(
          h.items,
          price,
          interval,
          higher.items,
        );
        for (const key of Object.keys(after)) {
          assert.deepEqual(after[key], before[key], key);
        }
        assert.ok(after.trend);
        assert.ok(after.supports);
        assert.ok(after.resistances);
        assert.equal("markers" in after, false);
      });
    }

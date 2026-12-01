import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

import {
  activeAlerts,
  readPreferences,
  remaining,
  serverTime,
  signalHref,
} from "../src/lib/event-alerts.ts";

const id = "22c9d286-dca4-4a87-bfb4-b5a8a5534893";
const other = "22c9d286-dca4-4a87-bfb4-b5a8a5534894";
const expiry = new Date("2026-11-29T00:01:00Z").toISOString();

test("active alerts are bounded to their expiry and retain exact signal identities", () => {
  const now = Date.parse(expiry) - 1000;
  const btc = {
    signal_id: id,
    expires_at: expiry,
    symbol: "BTCUSDT",
    horizon_minutes: 10,
  };
  const eth = {
    ...btc,
    signal_id: other,
    symbol: "ETHUSDT",
    horizon_minutes: 30,
  };
  const blocked = { ...eth };
  assert.deepEqual(activeAlerts([eth, btc, blocked], now), [eth, btc]);
  assert.deepEqual(activeAlerts([btc], now + 1000), []);
  assert.equal(signalHref(id), "/event-contracts?signal=" + id);
  assert.equal(signalHref("//outside.test/?token=secret"), "/event-contracts");
});

test("Service Worker serializes no credentials and guards push expiry and click routes", async () => {
  const code = await readFile(
    new URL("../public/event-alert-sw.js", import.meta.url),
    "utf8",
  );
  const handlers = new Map();
  const claims = new Set();
  const shown = [];
  const opened = [];
  const context = {
    Date,
    URL,
    performance,
    fetch: async () => ({
      ok: true,
      json: async () => ({
        signal: {
          signal_id: id,
          expires_at: new Date(Date.now() + 60_000).toISOString(),
        },
        server_now: new Date().toISOString(),
        signals: [
          {
            warning: {
              id,
              expires_at: new Date(Date.now() + 60_000).toISOString(),
              dedup_until: new Date(Date.now() + 180_000).toISOString(),
            },
          },
        ],
      }),
    }),
    claimAlert: (key) => {
      const fresh = !claims.has(key);
      claims.add(key);
      return Promise.resolve(fresh);
    },
    self: {
      location: { origin: "https://radar.example" },
      addEventListener: (kind, callback) => handlers.set(kind, callback),
      registration: {
        showNotification: async (title, options) =>
          shown.push({ title, options }),
      },
      clients: {
        matchAll: async () => [],
        openWindow: async (url) => opened.push(url),
      },
    },
  };
  vm.runInNewContext(code.replace(/^import .*;\n/, ""), context);
  function dispatch(kind, args) {
    let completion;
    handlers.get(kind)({
      ...args,
      waitUntil: (value) => {
        completion = value;
      },
    });
    return completion;
  }
  const payload = {
    signal: id,
    body: "New signal",
    expires: new Date(Date.now() + 60_000).toISOString(),
  };
  const warning = {
    warning: id,
    title: "Early warning",
    body: "Preparing",
    expires: payload.expires,
  };
  await dispatch("push", {
    data: { json: () => ({ ...warning, warning: other }) },
  });
  await dispatch("push", { data: { json: () => warning } });
  await dispatch("push", { data: { json: () => warning } });
  assert.equal(shown.length, 1);
  assert.equal(shown[0].options.tag, "early:" + id);
  assert.equal(shown[0].options.silent, true);
  shown.length = 0;
  await dispatch("push", { data: { json: () => payload } });
  await dispatch("push", { data: { json: () => payload } });
  await dispatch("push", {
    data: {
      json: () => ({
        ...payload,
        expires: new Date(Date.now() - 1000).toISOString(),
      }),
    },
  });
  assert.equal(shown.length, 1);
  assert.equal(shown[0].options.tag, id);
  assert.equal(shown[0].options.silent, false);
  await dispatch("notificationclick", {
    notification: { close() {}, data: shown[0].options.data },
  });
  await dispatch("notificationclick", {
    notification: { close() {}, data: { intent: "//outside.test" } },
  });
  assert.deepEqual(opened, [
    "https://radar.example/event-contracts?signal=" + id,
    "https://radar.example/event-contracts",
  ]);
});

test("countdown uses server time and defaults to a six-second 85% alert", () => {
  const estimatedNow = serverTime(
    { serverAt: Date.parse(expiry) - 2050, requestedAt: 100 },
    150,
  );
  assert.equal(remaining({ expires_at: expiry }, estimatedNow), "00:02");
  assert.deepEqual(readPreferences({}), {
    popup: true,
    sound: false,
    earlySound: true,
    vibration: false,
    volume: 85,
    duration: 6,
  });
  assert.equal(
    readPreferences({ earlySound: false, sound: true }).earlySound,
    false,
  );
  assert.equal(readPreferences({ earlySound: false, sound: true }).sound, true);
  assert.equal(readPreferences({ duration: 10, volume: 125 }).volume, 100);
  assert.equal(readPreferences({ duration: 3 }).duration, 3);
});

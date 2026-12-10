import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";
import * as jsx from "react/jsx-runtime";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";
import zh from "../messages/zh-CN.json" with { type: "json" };

import {
  activeAlerts,
  readPreferences,
  remaining,
  serverTime,
  signalHref,
} from "../src/lib/event-alerts.ts";
import { paperHorizons } from "../../../packages/types/src/event-simulator.ts";

const id = "22c9d286-dca4-4a87-bfb4-b5a8a5534893";
const other = "22c9d286-dca4-4a87-bfb4-b5a8a5534894";
const expiry = new Date("2026-11-29T00:01:00Z").toISOString();

test("monitor cards render frozen terms until expiry and isolate symbol and duration", async () => {
  const source = await readFile(
    new URL("../src/components/event-warning-cards.tsx", import.meta.url),
    "utf8",
  );
  const exports = {};
  vm.runInNewContext(
    ts.transpileModule(source, {
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        jsx: ts.JsxEmit.ReactJSX,
      },
    }).outputText,
    {
      exports,
      require: (name) =>
        name === "@alpha-radar/types/event-simulator" ? { paperHorizons } : jsx,
    },
  );
  const asOf = "2026-11-29T00:00:30Z";
  const confirmed = {
    signal_id: id,
    symbol: "BTCUSDT",
    horizon_minutes: 10,
    direction: "higher",
    score: 92,
    confirmed_at: "2026-11-29T00:00:00Z",
    expires_at: expiry,
  };
  const btc = {
    symbol: "BTCUSDT",
    horizon_minutes: 10,
    state: "DEVELOPING",
    reason: "no_rejection",
    assessment: { score: 68, evidence: { vwap_extension: true }, as_of: asOf },
    potential_direction: "lower",
    state_expires_at: "2026-11-29T00:01:30Z",
    score_expires_at: "2026-11-29T00:01:30Z",
    confirmed,
  };
  const eth = {
    symbol: "ETHUSDT",
    horizon_minutes: 30,
    assessment: { score: null },
    state: "WAITING",
    confirmed: {
      ...confirmed,
      signal_id: other,
      symbol: "ETHUSDT",
      horizon_minutes: 30,
      direction: "lower",
      score: 89,
      expires_at: "2026-11-29T00:02:00Z",
    },
  };
  const render = (now, signals) =>
    renderToStaticMarkup(
      jsx.jsx(exports.SignalMonitorCards, {
        signals,
        now,
        locale: "zh-CN",
        copy: zh.eventContracts.shadow,
      }),
    );
  const slot = (html, identity) =>
    html.match(
      new RegExp(`data-monitor-slot="${identity}"[^>]*>[\\s\\S]*?</article>`),
    )?.[0] ?? assert.fail(`Missing monitor slot ${identity}`);
  const before = render(Date.parse(expiry) - 1, [
    btc,
    eth,
    { ...btc, horizon_minutes: 30 },
    { ...btc, symbol: "ETHUSDT" },
  ]);
  const btc10 = slot(before, "BTCUSDT10");
  assert.match(btc10, /强信号确认/);
  assert.match(btc10, /确认上涨/);
  assert.match(btc10, /aria-valuenow="92"/);
  assert.match(btc10, new RegExp(id));
  assert.match(
    btc10,
    new RegExp(confirmed.confirmed_at.replaceAll(".", "\\.")),
  );
  assert.match(btc10, new RegExp(expiry));
  assert.doesNotMatch(btc10, /潜在下跌|aria-valuenow="68"|评估时间|极端偏离/);
  assert.match(slot(before, "ETHUSDT30"), /确认下跌.*aria-valuenow="89"/);
  assert.doesNotMatch(slot(before, "BTCUSDT30"), /data-confirmed-signal/);
  assert.doesNotMatch(slot(before, "ETHUSDT10"), /data-confirmed-signal/);

  const after = render(Date.parse(expiry), [btc, eth]);
  assert.match(
    slot(after, "BTCUSDT10"),
    /潜在下跌.*aria-valuenow="68".*信号酝酿/,
  );
  assert.match(slot(after, "BTCUSDT10"), new RegExp(asOf));
  assert.doesNotMatch(slot(after, "BTCUSDT10"), /data-confirmed-signal/);
  assert.match(slot(after, "ETHUSDT30"), /强信号确认/);
  assert.match(slot(after, "BTCUSDT60"), /1小时.*模拟测试/);
  assert.match(slot(after, "BTCUSDT1440"), /1天.*模拟测试/);
  assert.match(slot(after, "ETHUSDT60"), /1小时.*模拟测试/);
  const paperDay = {
    ...eth,
    horizon_minutes: 1440,
    ordinary: true,
    confirmed: { ...eth.confirmed, horizon_minutes: 1440, score: 81 },
  };
  assert.match(
    slot(render(Date.parse(expiry), [paperDay]), "ETHUSDT1440"),
    /1天.*模拟测试.*确认下跌.*aria-valuenow="81".*普通信号确认/,
  );
  assert.doesNotMatch(
    slot(
      render(Date.parse(paperDay.confirmed.expires_at), [paperDay]),
      "ETHUSDT1440",
    ),
    /普通信号确认|data-confirmed-signal/,
  );
});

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
  context.fetch = async () => ({
    ok: true,
    json: async () => ({
      server_now: new Date().toISOString(),
      signals: [],
      shock: {
        warnings: [
          {
            id: other,
            expires_at: payload.expires,
            dedup_until: payload.expires,
          },
        ],
      },
      signal: { signal_id: id, expires_at: payload.expires },
    }),
  });
  const volume = {
    data: { json: () => ({ ...warning, warning: other, title: "放量观察" }) },
  };
  await dispatch("push", volume);
  await dispatch("push", volume);
  assert.equal(shown.length, 2);
  assert.equal(shown[1].options.tag, "early:" + other);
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

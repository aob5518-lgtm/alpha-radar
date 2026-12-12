import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";
import * as jsx from "react/jsx-runtime";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const settings = { enabled: true, profit_percent: "1.25", win_target: 5 };
const compiled = (path) =>
  ts.transpileModule(readFileSync(new URL(path, import.meta.url), "utf8"), {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2022,
    },
  }).outputText;
const exports = {};
runInNewContext(compiled("../src/components/profit-protection-settings.tsx"), {
  exports,
  require: () => jsx,
  FormData: class {
    constructor(values) {
      this.values = values;
    }
    has(key) {
      return Object.hasOwn(this.values, key);
    }
    get(key) {
      return this.values[key] ?? null;
    }
  },
});

test("profit settings show editable persisted values and bounded controls", () => {
  const html = renderToStaticMarkup(
    jsx.jsx(exports.ProfitProtectionForm, {
      settings,
      zh: true,
      busy: false,
      saveBlockedReason: null,
      onSave: () => {},
    }),
  );
  assert.match(html, /启用盈利保护/);
  const percent = html.match(/<input[^>]*name="profit_percent"[^>]*>/)?.[0];
  const wins = html.match(/<input[^>]*name="win_target"[^>]*>/)?.[0];
  assert.ok(percent && wins);
  for (const value of [
    'min="0.01"',
    'max="100"',
    'step="0.01"',
    'value="1.25"',
  ])
    assert.ok(percent.includes(value));
  for (const value of ['min="1"', 'max="100"', 'step="1"', 'value="5"'])
    assert.ok(wins.includes(value));
  assert.match(html, /保存盈利保护设置/);
  assert.doesNotMatch(html, /<fieldset[^>]*disabled/);
});

test("unauthorized or busy saves cannot mutate while unauthenticated numbers remain editable", () => {
  let saves = 0;
  for (const [busy, saveBlockedReason] of [
    [true, null],
    [false, "请先授权"],
  ]) {
    const element = exports.ProfitProtectionForm({
      settings,
      zh: true,
      busy,
      saveBlockedReason,
      onSave: () => saves++,
    });
    const html = renderToStaticMarkup(element);
    assert.match(html, /<button[^>]*disabled/);
    if (!busy) assert.doesNotMatch(html, /<fieldset[^>]*disabled/);
    element.props.onSubmit({ preventDefault() {}, currentTarget: {} });
  }
  assert.equal(saves, 0);
});

test("save sends all three fields and retains exact decimal text", () => {
  let saved;
  const element = exports.ProfitProtectionForm({
    settings,
    zh: true,
    busy: false,
    saveBlockedReason: null,
    onSave: (value) => (saved = value),
  });
  element.props.onSubmit({
    preventDefault() {},
    currentTarget: { profit_percent: "0.75", win_target: "7" },
  });
  assert.equal(saved.enabled, false);
  assert.equal(saved.profit_percent, "0.75");
  assert.equal(saved.win_target, 7);
});

test("status uses configured percentage and recovery target, never fixed 3/3", () => {
  const render = (mode, enabled = true) =>
    renderToStaticMarkup(
      jsx.jsx(exports.ProfitProtectionStatus, {
        settings: { ...settings, enabled },
        mode,
        wins: 2,
        zh: true,
      }),
    );
  assert.match(render("normal"), /1.25%/);
  assert.match(render("recovery_shadow"), /2\/5/);
  assert.match(render("protected_paper"), /盈利保护中/);
  assert.match(render("normal", false), /盈利保护已关闭/);
});

test("profit settings proxy keeps operator authentication and same-origin protection", async () => {
  const proxy = {};
  const calls = [];
  runInNewContext(
    compiled("../src/app/api/event-semi-auto/[[...segments]]/route.ts"),
    {
      exports: proxy,
      Request,
      Response,
      Headers,
      URL,
      AbortSignal,
      process: {
        env: {
          EVENT_ALERTS_ENABLED: "true",
          EVENT_SIGNAL_SHADOW_ENABLED: "true",
          EVENT_SIMULATOR_ENABLED: "true",
          API_URL: "http://private-api:8000",
        },
      },
      require: () => ({}),
      fetch: async (url, options) => {
        calls.push([String(url), options]);
        return Response.json(settings);
      },
    },
  );
  const context = {
    params: Promise.resolve({
      segments: ["simulator", "profit-protection-settings"],
    }),
  };
  const headers = {
    host: "radar.test",
    origin: "https://radar.test",
    "sec-fetch-site": "same-origin",
    "content-type": "application/json",
  };
  const request = (extra = {}) =>
    new Request(
      "https://radar.test/api/event-semi-auto/simulator/profit-protection-settings",
      {
        method: "PUT",
        headers: { ...headers, ...extra },
        body: JSON.stringify({ session_id: "fixture", settings }),
      },
    );
  assert.equal((await proxy.PUT(request(), context)).status, 401);
  const cookie = "__Secure-alpha_radar_operator=" + "a".repeat(43);
  assert.equal(
    (
      await proxy.PUT(
        request({ cookie, origin: "https://outside.test" }),
        context,
      )
    ).status,
    403,
  );
  assert.equal((await proxy.PUT(request({ cookie }), context)).status, 200);
  assert.equal(calls.length, 1);
  assert.equal(
    calls[0][0],
    "http://private-api:8000/api/v1/event-simulator/profit-protection-settings",
  );
  assert.equal(
    calls[0][1].headers.get("x-alpha-radar-operator-session"),
    "a".repeat(43),
  );
  assert.equal(calls[0][1].headers.get("authorization"), null);
});

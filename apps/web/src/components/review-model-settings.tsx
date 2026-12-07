"use client";

import { useRef, useState, type FormEvent } from "react";
import { paperOperatorApi } from "@/lib/event-operator-session";
import type { ReviewModelView } from "@/lib/ai/review-settings";

const endpoint = paperOperatorApi + "/review-model";
const button = "rounded border px-3 py-1.5 text-sm disabled:opacity-40";
const input = "mt-1 block w-full rounded border bg-transparent p-2";

export function ReviewModelSettings({
  authenticated,
  onSaved,
}: {
  authenticated: boolean;
  onSaved: () => void;
}) {
  const [opened, setOpened] = useState(false);
  const [settings, setSettings] = useState<ReviewModelView>();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const requestInProgress = useRef(false);
  const apiKey = useRef<HTMLInputElement>(null);
  const form = useRef<HTMLFormElement>(null);

  async function request(action: "load" | "save" | "test") {
    if (!authenticated || requestInProgress.current) return;
    const fields =
      action === "load" || !form.current ? null : new FormData(form.current);
    if (action !== "load" && !fields) return;
    requestInProgress.current = true;
    setBusy(true);
    setMessage("");
    try {
      const response = await fetch(
        endpoint + (action === "test" ? "/test" : ""),
        {
          method:
            action === "load" ? "GET" : action === "test" ? "POST" : "PUT",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: fields
            ? JSON.stringify({
                base_url: fields.get("base_url"),
                model_id: fields.get("model_id"),
                api_key: fields.get("api_key"),
                automatic: fields.has("automatic"),
              })
            : undefined,
          signal: AbortSignal.timeout(action === "test" ? 35_000 : 8_000),
        },
      );
      if (!response.ok) {
        const sessionExpired =
          response.status === 401 || response.status === 403;
        const missingKey =
          response.status === 422 &&
          ((await response.json()) as { error?: string }).error ===
            "api_key_required";
        setMessage(
          sessionExpired
            ? "请重新授权此浏览器。"
            : missingKey
              ? "首次配置或更换 API Base URL 时，请输入 API Key。"
              : response.status === 422
                ? "请输入有效的 HTTPS API Base URL、API Key 和 Model ID。"
                : response.status === 429
                  ? "测试过于频繁，请稍后重试。"
                  : action === "test"
                    ? "连接测试失败。请核对服务地址、密钥和模型。"
                    : "暂时无法读取或保存模型设置。",
        );
        return;
      }
      if (action === "test") {
        setMessage("连接测试成功。");
        return;
      }
      setSettings((await response.json()) as ReviewModelView);
      if (action === "save") {
        if (apiKey.current) apiKey.current.value = "";
        setMessage("已保存，后续复盘立即使用新设置。");
        onSaved();
      }
    } catch {
      setMessage("模型设置请求失败，请稍后重试。");
    } finally {
      requestInProgress.current = false;
      setBusy(false);
    }
  }

  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void request("save");
  }

  return (
    <div className="space-y-2">
      <button
        type="button"
        className={button}
        disabled={busy}
        aria-expanded={opened}
        onClick={() => {
          setOpened(!opened);
          setMessage("");
          if (!opened && authenticated) void request("load");
          else setSettings(undefined);
        }}
      >
        AI模型设置
      </button>
      {opened && !authenticated && <p>请先使用事件提醒授权此浏览器。</p>}
      {opened && authenticated && !settings && !busy && (
        <button
          type="button"
          className={button}
          onClick={() => void request("load")}
        >
          重新读取
        </button>
      )}
      {opened && authenticated && settings && (
        <form
          ref={form}
          onSubmit={save}
          className="space-y-2 rounded border p-3 text-sm"
        >
          <div className="grid gap-2 sm:grid-cols-2">
            <label>
              API Base URL
              <input
                className={input}
                name="base_url"
                type="url"
                required
                maxLength={1024}
                defaultValue={settings.base_url}
                placeholder="https://api.openai.com/v1"
              />
            </label>
            <label>
              Model ID
              <input
                className={input}
                name="model_id"
                required
                maxLength={200}
                defaultValue={settings.model_id}
              />
            </label>
          </div>
          <label className="block">
            API Key
            <input
              className={input}
              name="api_key"
              type="password"
              ref={apiKey}
              autoComplete="new-password"
              maxLength={2048}
              placeholder={
                settings.has_key ? "已配置，留空保留" : "输入 API Key"
              }
            />
          </label>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              name="automatic"
              defaultChecked={settings.automatic}
            />
            自动生成每日、每周、每月复盘
          </label>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              className={button}
              disabled={busy}
              onClick={() => {
                if (form.current?.reportValidity()) void request("test");
              }}
            >
              测试连接
            </button>
            <button className={button} disabled={busy}>
              保存设置
            </button>
          </div>
        </form>
      )}
      {opened && (message || busy) && (
        <p role="status">{busy ? "处理中…" : message}</p>
      )}
    </div>
  );
}

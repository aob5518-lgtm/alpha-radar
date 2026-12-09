"use client";

import type {
  PaperReview,
  ReviewPeriod,
} from "@alpha-radar/types/event-reviews";
import { useEffect, useRef, useState } from "react";
import { paperOperatorApi } from "@/lib/event-operator-session";
import { ReviewModelSettings } from "./review-model-settings";

const periods: Record<ReviewPeriod, string> = {
  daily: "每日AI复盘",
  weekly: "每周AI复盘",
  monthly: "每月AI复盘",
};
const headings = {
  overall: "整体表现",
  comparisons: "分组比较",
  losses: "失败案例与证据",
  risk_and_recovery: "连亏、回撤与影子恢复",
  suggestions: "下一阶段建议",
} as const;
const endpoint = "/api/v1/event-reviews/ai";
const button = "rounded border px-3 py-1.5 text-sm disabled:opacity-40";
const format = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const localTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Kuala_Lumpur",
  dateStyle: "short",
  timeStyle: "short",
});

function value(raw: string | null, percent = false) {
  return raw === null
    ? "—"
    : format.format(Number(raw) * (percent ? 100 : 1)) + (percent ? "%" : "");
}

export function StrategyReviewPanel({
  sessionId,
  authenticated,
}: {
  sessionId: string;
  authenticated: boolean;
}) {
  const [period, setPeriod] = useState<ReviewPeriod>("daily");
  const [date, setDate] = useState("");
  const [snapshot, setSnapshot] = useState<{
    key: string;
    data: PaperReview | null;
  }>();
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const submitting = useRef(false);
  const query = new URLSearchParams({ session_id: sessionId, period });
  if (date) query.set("date", date);
  const key = query.toString();
  const data = snapshot?.key === key ? snapshot.data : undefined;

  useEffect(() => {
    const controller = new AbortController();
    fetch(endpoint + "?" + key, {
      cache: "no-store",
      signal: controller.signal,
    })
      .then(async (response) => {
        if (!response.ok) throw new Error("review unavailable");
        const data = (await response.json()) as PaperReview;
        if (!controller.signal.aborted) setSnapshot({ key, data });
      })
      .catch(() => {
        if (!controller.signal.aborted) setSnapshot({ key, data: null });
      });
    return () => controller.abort();
  }, [key, revision]);

  useEffect(() => {
    if (data?.state !== "running") return;
    const timer = setTimeout(
      () => setRevision((previous) => previous + 1),
      3000,
    );
    return () => clearTimeout(timer);
  }, [data, revision]);

  async function generate() {
    if (!data || submitting.current) return;
    if (!authenticated) return;
    submitting.current = true;
    setBusy(true);
    setMessage("");
    try {
      const response = await fetch(paperOperatorApi + "/review", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          session_id: sessionId,
          period,
          date: data.date,
          expected_attempt: data.attempt,
        }),
      });
      if (response.status === 401 || response.status === 403) {
        setMessage("请重新授权此浏览器。");
        return;
      }
      if (!response.ok) throw new Error("review unavailable");
      const result = (await response.json()) as PaperReview;
      setSnapshot({ key, data: result });
      if (result.attempt === data.attempt && result.state !== "running")
        setMessage("请求未启动新生成。请等待一分钟后再试。");
    } catch {
      setMessage("暂时无法确认生成状态，已刷新复盘记录。");
      setRevision((previous) => previous + 1);
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  }

  const performance = data?.stats.performance;
  return (
    <section
      data-strategy-review
      className="space-y-4 rounded-md border bg-[var(--panel)] p-4"
    >
      <nav aria-label="模拟策略AI复盘" className="flex flex-wrap gap-2">
        {(Object.keys(periods) as ReviewPeriod[]).map((type) => (
          <button
            type="button"
            className={button + (period === type ? " border-teal-500" : "")}
            key={type}
            disabled={busy}
            aria-pressed={period === type}
            onClick={() => {
              setPeriod(type);
              setDate("");
              setMessage("");
            }}
          >
            {periods[type]}
          </button>
        ))}
      </nav>
      <ReviewModelSettings
        authenticated={authenticated}
        onSaved={() => setRevision((previous) => previous + 1)}
      />
      {data === undefined && <p role="status">正在读取复盘…</p>}
      {data === null && (
        <button
          className={button}
          onClick={() => setRevision((previous) => previous + 1)}
        >
          读取失败，重试
        </button>
      )}
      {data && performance && (
        <>
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <button
              className={button}
              disabled={busy}
              onClick={() => {
                setDate(data.previous_date);
                setMessage("");
              }}
            >
              上一期
            </button>
            <time dateTime={data.date}>{data.date}</time>
            <span>起 · UTC+8</span>
            <button
              className={button}
              disabled={busy || !data.closed}
              onClick={() => {
                setDate(data.next_date);
                setMessage("");
              }}
            >
              下一期
            </button>
          </div>
          <dl className="grid grid-cols-2 gap-2 text-sm sm:grid-cols-3 lg:grid-cols-6">
            {[
              [
                "胜／负",
                `${performance.valid.wins}／${performance.valid.losses}`,
              ],
              ["作废／待结算", `${performance.voids}／${performance.pending}`],
              ["命中率", value(performance.valid.win_rate, true)],
              [
                "正式盈亏",
                value(performance.net_pnl) +
                  (performance.net_pnl === null ? "" : " USDT"),
              ],
              ["最大回撤", value(performance.max_drawdown, true)],
              ["期内最长连亏", performance.valid.longest_loss ?? "—"],
            ].map(([label, result]) => (
              <div className="rounded border p-2" key={label}>
                <dt className="text-[var(--muted)]">{label}</dt>
                <dd className="font-mono">{result}</dd>
              </div>
            ))}
          </dl>
          <details className="text-sm">
            <summary className="cursor-pointer">分组与影子单统计</summary>
            <ul className="mt-2 space-y-1">
              {data.stats.groups.map((group) => (
                <li key={group.key}>
                  {group.key} · {group.wins} 胜 {group.losses} 负 · 胜率{" "}
                  {value(group.win_rate, true)} · 盈亏 {value(group.net_pnl)}
                </li>
              ))}
              {(
                [
                  ["手动影子", data.stats.manual_shadow],
                  ["自动影子", data.stats.automatic_shadow],
                  ["期限影子", data.stats.horizon_shadow],
                ] as const
              ).map(
                ([name, stats]) =>
                  stats && (
                    <li key={name}>
                      {name} · {stats.wins} 胜 {stats.losses} 负 · {stats.voids}{" "}
                      作废 · {stats.pending} 待结算 · 假设盈亏{" "}
                      {value(stats.hypothetical_pnl)}
                    </li>
                  ),
              )}
            </ul>
          </details>
          {data.report && (
            <div className="space-y-3 text-sm">
              <p className="text-[var(--muted)]">
                {data.report.model} · 生成于{" "}
                {localTime.format(new Date(data.report.generated_at))} ·
                账本截止{" "}
                {localTime.format(new Date(data.report.statistics_cutoff))}
                {data.report.usage &&
                  ` · Token 输入 ${data.report.usage.input_tokens}／输出 ${data.report.usage.output_tokens}`}
              </p>
              {(Object.keys(headings) as (keyof typeof headings)[]).map(
                (name) => (
                  <section key={name}>
                    <h3 className="font-semibold">{headings[name]}</h3>
                    <p className="mt-1 whitespace-pre-line">
                      {data.report?.sections[name]}
                    </p>
                  </section>
                ),
              )}
            </div>
          )}
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <button
              type="button"
              className={button}
              disabled={
                busy ||
                !authenticated ||
                data.state === "running" ||
                !data.closed ||
                !data.configured
              }
              onClick={() => void generate()}
            >
              {busy || data.state === "running"
                ? "生成中…"
                : data.report
                  ? "重新生成"
                  : "手动生成"}
            </button>
            {!data.closed && <span>本期尚未结束。</span>}
            {!data.configured && <span>AI 模型尚未配置。</span>}
            {data.state === "failed" && (
              <span role="status">上次生成失败，可手动重试。</span>
            )}
            {data.closed && data.configured && data.state === "absent" && (
              <span>本期暂无已保存的报告。</span>
            )}
            {message && <span role="status">{message}</span>}
          </div>
        </>
      )}
    </section>
  );
}

"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import type {
  CalendarRow,
  ReviewGroup,
  ReviewPeriod,
  ReviewSummary,
  StrategyReview,
} from "@alpha-radar/types/event-reviews";
import type { Locale } from "@/lib/i18n/config";

const periods = {
  daily: ["每日", "Daily"],
  weekly: ["每周", "Weekly"],
  monthly: ["每月", "Monthly"],
} as const;
const sections = {
  overall: ["整体表现", "Overall performance"],
  strengths: ["策略优势", "Strengths"],
  concerns: ["潜在问题", "Concerns"],
  limitations: ["风险与数据局限", "Risk and data limits"],
  research: ["下一周期研究重点", "Next research priorities"],
} as const;
const muted = "text-xs text-[var(--muted)]";
const button =
  "rounded border px-2.5 py-1.5 text-xs disabled:opacity-40 sm:text-sm";
type Copy = (zh: string, en: string) => string;

function formatting(locale: Locale) {
  const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 });
  const money = new Intl.NumberFormat(locale, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  const date = new Intl.DateTimeFormat(locale, {
    timeZone: "Asia/Kuala_Lumpur",
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
  return {
    amount: (v: string | null) =>
      v === null ? "—" : money.format(Number(v)) + " USDT",
    percent: (v: string | null) =>
      v === null ? "—" : money.format(Number(v) * 100) + "%",
    time: (v: string | null) => (v === null ? "—" : date.format(new Date(v))),
    number: (v: string | number | null) =>
      v === null ? "—" : number.format(Number(v)),
  };
}
type Format = ReturnType<typeof formatting>;

function Metrics({ values }: { values: [string, ReactNode][] }) {
  return (
    <dl className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-5">
      {values.map(([label, value]) => (
        <div key={label} className="min-w-0 rounded border p-2">
          <dt className={muted}>{label}</dt>
          <dd className="mt-1 text-sm font-semibold break-words tabular-nums">
            {value ?? "—"}
          </dd>
        </div>
      ))}
    </dl>
  );
}

function Pnl({
  value,
  format,
  t,
}: {
  value: string | null;
  format: Format;
  t: Copy;
}) {
  const number = Number(value);
  const color =
    number > 0 ? "text-emerald-400" : number < 0 ? "text-red-400" : "";
  return (
    <span className={color}>
      {number > 0
        ? t("盈利 ", "Profit ")
        : number < 0
          ? t("亏损 ", "Loss ")
          : ""}
      {format.amount(value)}
    </span>
  );
}

const groupTitle: Record<string, readonly [string, string]> = {
  combinations: ["策略组合表现", "Strategy combinations"],
  markets: ["按标的", "By market"],
  horizons: ["按期限", "By horizon"],
  scores: ["证据评分", "Evidence scores"],
  directions: ["方向", "Direction"],
  regimes: ["市场环境", "Market regime"],
  time_bands: ["固定 UTC+8 时段", "Fixed UTC+8 time bands"],
  evidence: ["冻结技术证据", "Frozen technical evidence"],
  higher: ["上涨", "Higher"],
  lower: ["下跌", "Lower"],
  ranging: ["震荡", "Ranging"],
  weak_trend: ["弱趋势", "Weak trend"],
  strong_trend: ["强趋势", "Strong trend"],
  reversal: ["反转", "Reversal"],
  unknown: ["未知", "Unknown"],
  deviation: ["极端偏离", "Deviation"],
  rsi_divergence: ["RSI 背离", "RSI divergence"],
  momentum_deceleration: ["动能减速", "Momentum deceleration"],
  volume_exhaustion: ["成交量衰竭", "Volume exhaustion"],
  rejection: ["价格拒绝", "Price rejection"],
  failed_breakout: ["假突破", "Failed breakout"],
  structure: ["结构位置", "Structural location"],
  trend_conflict: ["趋势冲突", "Trend conflict"],
};

function Groups({
  name,
  rows,
  format: f,
  t,
}: {
  name: string;
  rows: ReviewGroup[];
  format: Format;
  t: Copy;
}) {
  const headers = [
    t("分组", "Group"),
    t("样本（命中/未中）", "Sample (W/L)"),
    t("命中率", "Hit rate"),
    t("净盈亏", "Net P&L"),
    t("下注回报", "Stake ROI"),
    t("笔均", "Mean"),
    t("最长连亏", "Loss streak"),
  ];
  const interval = rows.some((row) => row.wilson_95 !== null);
  if (interval) headers.push("Wilson 95%");
  return (
    <div className="min-w-0">
      <h4 className="mb-2 text-sm font-medium">
        {t(...(groupTitle[name] ?? [name, name]))}
      </h4>
      <div className="overflow-x-auto rounded border">
        <table className="w-full text-left text-xs">
          <thead>
            <tr>
              {headers.map((label) => (
                <th key={label} scope="col" className="border-b px-2 py-1.5">
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.key} className="border-b last:border-b-0">
                <th scope="row" className="px-2 py-1.5 whitespace-nowrap">
                  {groupTitle[row.key]
                    ? t(groupTitle[row.key]![0], groupTitle[row.key]![1])
                    : row.key.replace(/^(\w+):(10|30)$/, "$1 · $2m")}
                </th>
                <td className="px-2">
                  {row.samples} ({row.wins}/{row.losses})
                </td>
                <td className="px-2">{f.percent(row.win_rate)}</td>
                <td className="px-2">
                  <Pnl value={row.net_pnl} format={f} t={t} />
                </td>
                <td className="px-2">{f.percent(row.stake_return)}</td>
                <td className="px-2">{f.amount(row.mean_pnl)}</td>
                <td className="px-2">{row.longest_loss ?? "—"}</td>
                {interval && (
                  <td className="px-2">
                    {row.wilson_95?.map(f.percent).join(" – ") ?? "—"}
                  </td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function Calendar({
  rows,
  title,
  f,
  t,
}: {
  rows: CalendarRow[];
  title: string;
  f: Format;
  t: Copy;
}) {
  if (!rows.length) return null;
  return (
    <div className="space-y-1">
      <h4 className="text-sm font-medium">{title}</h4>
      <ul className="grid gap-1 sm:grid-cols-2">
        {rows.map((row) => (
          <li
            className="flex flex-wrap justify-between gap-x-2 rounded border px-2 py-1 text-xs"
            key={row.start}
          >
            <span>
              {row.start}
              {title === t("月内分周", "Weeks within the month")
                ? " → " + row.end
                : ""}
            </span>
            <span>
              {row.settled} {t("笔结算", "settled")}
            </span>
            <Pnl value={row.net_pnl} format={f} t={t} />
            <span>{f.percent(row.period_return)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function Details({
  report: r,
  f,
  t,
}: {
  report: StrategyReview;
  f: Format;
  t: Copy;
}) {
  const p = r.performance,
    c = r.calendar,
    q = r.signal_quality,
    w = r.warnings,
    a = r.alerts;
  const latency = (data: StrategyReview["alerts"]["to_queue"]) =>
    `${f.number(data.median_seconds)} / ${f.number(data.p90_seconds)} / ${f.number(data.max_seconds)} ${t("秒", "s")} · n=${data.samples}`;
  return (
    <>
      {r.recovery && (
        <details className="space-y-3 rounded border p-2.5">
          <summary className="cursor-pointer text-sm font-medium">
            {t("动态风控与影子恢复", "Dynamic risk and shadow recovery")}
          </summary>
          <p className="text-xs break-words">
            {r.recovery.previous_version} → {r.recovery.version}
          </p>
          <Metrics
            values={[
              [
                t("触发／恢复／未结束", "Entered / recovered / ongoing"),
                `${r.recovery.entered} / ${r.recovery.recovered} / ${r.recovery.ongoing}`,
              ],
              [
                t("阻断分钟", "Blocked minutes"),
                f.number(r.recovery.blocked_seconds / 60),
              ],
              [
                t("转入影子／跳过", "Shadowed / skipped"),
                `${r.recovery.shadow.wins + r.recovery.shadow.losses + r.recovery.shadow.voids + r.recovery.shadow.pending} / ${r.recovery.shadow_candidates_skipped}`,
              ],
              [
                t(
                  "影子命中／未命中／作废／待结算",
                  "Shadow hits / misses / voids / pending",
                ),
                `${r.recovery.shadow.wins} / ${r.recovery.shadow.losses} / ${r.recovery.shadow.voids} / ${r.recovery.shadow.pending}`,
              ],
              [
                t("影子命中率", "Shadow hit rate"),
                r.recovery.shadow.wins + r.recovery.shadow.losses
                  ? `${((100 * r.recovery.shadow.wins) / (r.recovery.shadow.wins + r.recovery.shadow.losses)).toFixed(2)}%`
                  : "—",
              ],
              [
                t("影子假设净盈亏", "Hypothetical shadow P&L"),
                f.amount(r.recovery.shadow.hypothetical_pnl),
              ],
              [
                t(
                  "恢复首笔 胜／负／作废／待结",
                  "First after recovery W / L / Void / Pending",
                ),
                r.recovery.first.samples
                  ? `${r.recovery.first.wins} / ${r.recovery.first.losses} / ${r.recovery.first.voids} / ${r.recovery.first.pending} · n=${r.recovery.first.samples} · ${f.amount(r.recovery.first.net_pnl)}`
                  : "—",
              ],
              [
                t(
                  "恢复前三笔 胜／负／作废／待结",
                  "First three after recovery W / L / Void / Pending",
                ),
                r.recovery.first_three.samples
                  ? `${r.recovery.first_three.wins} / ${r.recovery.first_three.losses} / ${r.recovery.first_three.voids} / ${r.recovery.first_three.pending} · n=${r.recovery.first_three.samples} · ${f.amount(r.recovery.first_three.net_pnl)}`
                  : "—",
              ],
              [
                t(
                  "恢复后无订单／不足三笔",
                  "Recoveries with no orders / fewer than three",
                ),
                `${r.recovery.recoveries_without_orders} / ${r.recovery.recoveries_with_fewer_than_three}`,
              ],
              ...Object.entries(r.recovery.normal_orders_by_version).map(
                ([version, count]): [string, number] => [version, count],
              ),
            ]}
          />
          <p className="text-xs text-[var(--muted)]">
            {t(
              "影子单按创建时间归入本周期，结果取周期资金截止时点。后续表现按本周期的恢复事件归组，可跨周期观察。",
              "Shadow orders belong to the period of creation, with outcomes as of the funds cutoff. Follow-up groups by recovery time and can span periods.",
            )}{" "}
            {t("后续观察截止", "Follow-up observed through")}{" "}
            {f.time(r.recovery.follow_up_observed_through)}
          </p>
        </details>
      )}
      <details className="space-y-3 rounded border p-2.5">
        <summary className="cursor-pointer text-sm font-medium">
          {t("资金、风险与分组分析", "Capital, risk and breakdowns")}
        </summary>
        <Metrics
          values={[
            [t("期初模拟余额", "Opening balance"), f.amount(p.opening)],
            [t("期末模拟余额", "Closing balance"), f.amount(p.closing)],
            [t("周期内开单", "Opened in period"), p.opened],
            [t("周期内结算", "Settled in period"), p.settled],
            [t("作废", "Voided"), p.voids],
            [t("期末未结算", "Open at cutoff"), p.pending],
            [
              t("有效结算下注金额", "Valid settled stake"),
              f.amount(p.valid.stake),
            ],
            [
              t("下注资金回报率", "Return on stake"),
              f.percent(p.valid.stake_return),
            ],
            [t("单笔平均盈亏", "Mean P&L"), f.amount(p.valid.mean_pnl)],
            [t("平均盈利", "Average win"), f.amount(p.mean_win)],
            [t("平均亏损", "Average loss"), f.amount(p.mean_loss)],
            [
              t("利润因子", "Profit factor"),
              p.profit_factor_reason === "no_losses"
                ? t("无亏损，暂不可计算", "Unavailable without losses")
                : f.number(p.profit_factor),
            ],
            [t("最大回撤时点", "Drawdown timestamp"), f.time(p.drawdown_at)],
            [t("期初延续连亏", "Loss streak carried in"), p.carried_loss],
            [
              t("跨周期延续连亏", "Continuing loss streak"),
              p.cross_period_loss,
            ],
            [t("期末连亏", "Loss streak at cutoff"), p.loss_streak_at_end],
            [
              t("冻结模拟总赔付倍数", "Fixed simulated payout"),
              f.number(p.fixed_payout),
            ],
            [
              t("盈亏平衡命中率", "Break-even hit rate"),
              f.percent(p.breakeven),
            ],
            [
              t("经验单位资金净收益", "Observed EV per unit"),
              f.percent(p.observed_ev),
            ],
            ...(p.valid.wilson_95
              ? [
                  [
                    t("整体命中率 Wilson 95%", "Overall hit rate Wilson 95%"),
                    p.valid.wilson_95.map(f.percent).join(" – "),
                  ] as [string, string],
                ]
              : []),
          ]}
        />
        <p className={muted}>
          {t(
            "回撤基于已结算资金曲线。经验收益仅适用于统一的冻结模拟赔付倍数。评分是证据强度，Wilson 区间是描述性参考，样本可能相关。",
            "Drawdown uses settled equity. Observed EV requires identical frozen simulated payouts. Scores measure evidence, and Wilson intervals are descriptive with potentially correlated samples.",
          )}
        </p>
        {r.period !== "daily" && (
          <Calendar
            rows={c.daily}
            title={t("逐日结算", "By settlement day")}
            f={f}
            t={t}
          />
        )}
        {r.period === "monthly" && (
          <>
            <Calendar
              rows={c.weekly}
              title={t("月内分周", "Weeks within the month")}
              f={f}
              t={t}
            />
            <Metrics
              values={[
                [t("盈利天数", "Profitable days"), c.winning_days],
                [t("亏损天数", "Losing days"), c.losing_days],
                [t("结算持平天数", "Flat settled days"), c.flat_days],
                [t("无结算天数", "No-settlement days"), c.no_settlement_days],
                [
                  t("活跃结算日盈利占比", "Profitable share of settled days"),
                  f.percent(c.active_win_share),
                ],
              ]}
            />
          </>
        )}
        {Object.entries(r.groups)
          .filter(([key]) => key !== "combinations")
          .map(([key, rows]) => (
            <Groups key={key} name={key} rows={rows} format={f} t={t} />
          ))}
        <p className={muted}>
          {t(
            "组合、标的及期限按结算归属。评分、方向、环境、证据及时段按信号生成归属，结果截至观察时点。固定时段使用 UTC+8。不同分组可能受标的、期限和行情分布影响。",
            "Combinations, markets and horizons use settlement time. Score, direction, regime, evidence and time bands use signal generation with outcomes through the observation cutoff. Fixed bands use UTC+8. Market, horizon and regime mix can confound group differences.",
          )}
        </p>
      </details>
      <details className="space-y-3 rounded border p-2.5">
        <summary className="cursor-pointer text-sm font-medium">
          {t("信号、预警与提醒", "Signals, warnings and delivery")}
        </summary>
        <Metrics
          values={[
            [t("正式 STRONG 信号", "Frozen STRONG signals"), q.total],
            [t("代理结算有效样本", "Resolved proxy samples"), q.resolved],
            [
              t("代理结算命中 / 未命中", "Proxy hits / misses"),
              `${q.wins} / ${q.losses}`,
            ],
            [t("信号方向命中率", "Signal hit rate"), f.percent(q.win_rate)],
            [t("信号待结算", "Pending signals"), q.pending],
            [t("代理结算数据缺失", "Missing proxy data"), q.missing],
            [
              t("模拟接受 / 跳过 / 未知", "Paper accepted / skipped / unknown"),
              `${q.accepted} / ${q.skipped} / ${q.unknown}`,
            ],
            [
              t("已知决策接受率", "Acceptance among known decisions"),
              f.percent(q.acceptance),
            ],
            [
              t("模拟器 STRONG 命中率", "Paper STRONG hit rate"),
              `${f.percent(q.paper_win_rate)} · n=${q.paper_wins + q.paper_losses}`,
            ],
            [t("提前预警", "Early warnings"), w.count],
            [t("已转正式强信号", "Converted warnings"), w.converted],
            [t("未转化", "Unconverted warnings"), w.unconverted],
            [t("仍在观察", "Still observing"), w.observing],
            [
              t(
                "观察截断 · 结果未知",
                "Observation truncated · outcome unknown",
              ),
              w.truncated,
            ],
            [
              t(
                "未记录到提前预警的强信号",
                "Strong signals with no recorded prior warning",
              ),
              w.strong_without_recorded_warning,
            ],
            [
              t("已完成观察的预警转化率", "Conversion among mature warnings"),
              f.percent(w.conversion_rate),
            ],
            [
              t(
                "基于已记录数据的预警覆盖率",
                "Warning coverage based on recorded data",
              ),
              f.percent(w.recorded_strong_coverage),
            ],
            [
              t("平均 / 中位提前秒数", "Mean / median lead seconds"),
              `${f.number(w.mean_lead_seconds)} / ${f.number(w.lead.median_seconds)}`,
            ],
            [t("正式提醒入队", "Alert queue entries"), a.queued],
            [t("推送尝试", "Push attempts"), a.attempts],
            [
              t(
                "服务接受 / 失败 / 过期",
                "Provider accepted / failed / expired",
              ),
              `${a.accepted} / ${a.failed} / ${a.expired}`,
            ],
            [
              t("未生成设备投递记录", "Alerts without device delivery rows"),
              a.without_delivery_rows,
            ],
            [
              t(
                "生成至入队 · 中位/P90/最大",
                "Signal to queue · median/P90/max",
              ),
              latency(a.to_queue),
            ],
            [
              t(
                "入队至服务接受 · 中位/P90/最大",
                "Queue to provider · median/P90/max",
              ),
              latency(a.to_provider),
            ],
          ]}
        />
        <p className={muted}>
          {t("周期资金结算截止", "Period settlement cutoff")} {f.time(r.cutoff)}{" "}
          · {t("会话信号纳入截止", "Session signal inclusion cutoff")}{" "}
          {f.time(r.signal_scope_until)} ·{" "}
          {t("信号结果观察截止", "Signal outcome observation cutoff")}{" "}
          {f.time(r.observed_through)} ·{" "}
          {t("预警观察截止", "Warning observation cutoff")}{" "}
          {f.time(w.observed_through)}
        </p>
        <p className={muted}>
          {w.first_recorded_at
            ? `${t("最早预警记录", "First persisted warning")} ${f.time(w.first_recorded_at)}。`
            : t(
                "此周期的预警记录情况未知。",
                "Warning records for this period are unknown. ",
              )}
          {t(
            "首条记录仅证明该时点有记录。停机、写入失败和回滚均可能留下缺口。缺少记录时，预警是否发生未知。统计仅用实际持久化记录。",
            "The first record establishes one observation at that time. Downtime, failed writes and rollbacks can leave gaps. A missing record leaves occurrence unknown. Statistics use persisted observations only.",
          )}
        </p>
        {Object.keys(q.skip_reasons).length > 0 && (
          <p className={muted}>
            {t("实际跳过原因", "Recorded skip reasons")} ·{" "}
            {Object.entries(q.skip_reasons)
              .map(([k, v]) => `${k} ${v}`)
              .join(" · ")}
          </p>
        )}
        {w.lead_buckets && (
          <p className={muted}>
            {t("提前时间分布", "Lead time distribution")} ·{" "}
            {Object.entries(w.lead_buckets)
              .map(([k, v]) => `${k} ${v}`)
              .join(" · ")}
          </p>
        )}
        <p className={muted}>
          {t(
            "服务接受表示推送服务已接收请求。手机显示需要独立证据。未转化预警属于观察结果。",
            "Provider acceptance confirms API receipt. Device display needs separate evidence. An unconverted warning is an observation outcome.",
          )}
        </p>
      </details>
    </>
  );
}

export function StrategyReviewPanel({
  locale,
  sessionId,
  settled,
  opened,
  renderCurve,
}: {
  locale: Locale;
  sessionId: string;
  settled: number;
  opened: number;
  renderCurve: (
    points: StrategyReview["equity"],
    title: string,
    timestamp: Pick<Format, "time" | "amount">,
  ) => ReactNode;
}) {
  const zh = locale === "zh-CN";
  const t: Copy = (cn, en) => (zh ? cn : en);
  const f = formatting(locale);
  const [period, setPeriod] = useState<ReviewPeriod>("daily");
  const [anchor, setAnchor] = useState("");
  const [report, setReport] = useState<StrategyReview | null>(null);
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);
  const lastRefresh = useRef(0);
  const [ai, setAi] = useState<ReviewSummary | null>(null);
  const [aiMessage, setAiMessage] = useState("");
  const [generating, setGenerating] = useState(false);
  const params = new URLSearchParams({ session_id: sessionId, period });
  if (anchor) params.set("date", anchor);
  const query = params.toString();
  const scopedReport =
    report?.period === period &&
    (!anchor || (anchor >= report.date && anchor <= report.current_date))
      ? report
      : null;
  const fingerprint = scopedReport?.fingerprint;
  const summaryQuery =
    fingerprint && scopedReport
      ? new URLSearchParams({
          session_id: sessionId,
          period,
          date: scopedReport.date,
          locale,
          fingerprint,
        }).toString()
      : "";

  useEffect(() => {
    const abort = new AbortController();
    const fresh = retry !== lastRefresh.current;
    void fetch(
      "/api/v1/event-reviews?" + query + (fresh ? "&refresh=true" : ""),
      {
        signal: abort.signal,
        cache: "no-store",
      },
    )
      .then(async (response) => {
        if (!response.ok) throw Error("review_failed");
        const body = (await response.json()) as StrategyReview;
        if (!abort.signal.aborted) {
          setReport(body);
          setError(false);
        }
      })
      .catch(() => {
        if (!abort.signal.aborted) setError(true);
      })
      .finally(() => {
        if (!abort.signal.aborted) lastRefresh.current = retry;
      });
    return () => abort.abort();
  }, [query, opened, settled, retry]);

  useEffect(() => {
    if (!summaryQuery) return;
    const abort = new AbortController();
    void fetch("/api/strategy-review?" + summaryQuery, {
      signal: abort.signal,
      cache: "no-store",
    })
      .then(async (response) => {
        if (!response.ok) return;
        const body = (await response.json()) as {
          summary: ReviewSummary | null;
        };
        if (!abort.signal.aborted)
          setAi((current) =>
            current?.fingerprint === fingerprint ? current : body.summary,
          );
      })
      .catch(() => {});
    return () => abort.abort();
  }, [summaryQuery, fingerprint]);

  async function generate(regenerate: boolean) {
    if (!summaryQuery || generating) return;
    setGenerating(true);
    setAiMessage("");
    try {
      const response = await fetch(
        "/api/strategy-review?" +
          summaryQuery +
          (regenerate ? "&regenerate=1" : ""),
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
          signal: AbortSignal.timeout(42000),
        },
      );
      const body = (await response.json()) as {
        summary?: ReviewSummary;
        error?: string;
      };
      if (!response.ok || !body.summary) {
        setAiMessage(body.error ?? "review_ai_unavailable");
        if (body.error === "review_updated") refreshReview();
      } else {
        setAi(body.summary);
      }
    } catch {
      setAiMessage("review_ai_unavailable");
    } finally {
      setGenerating(false);
    }
  }

  const visibleAi = ai?.fingerprint === fingerprint ? ai : null;
  const p = scopedReport?.performance;
  const sampleNotes = {
    insufficient: t("样本不足（<30）", "Limited sample (<30)"),
    initial: t("初步观察（30–99）", "Preliminary (30–99)"),
    research: t(
      "具备进一步分析基础（100–299）",
      "Ready for follow-up research (100–299)",
    ),
    extended: t(
      "可开展稳定性研究（≥300）",
      "Suitable for deeper research (≥300)",
    ),
  };

  function refreshReview() {
    setReport(null);
    setError(false);
    setRetry((count) => count + 1);
  }

  function navigate(value: string, nextPeriod = period) {
    if (value === anchor && nextPeriod === period) {
      refreshReview();
      return;
    }
    setAnchor(value);
    setPeriod(nextPeriod);
    setReport(null);
    setError(false);
    setAiMessage("");
  }

  return (
    <section
      data-strategy-review
      className="min-w-0 space-y-3 rounded-md border bg-[var(--panel)] p-3 sm:p-4"
      aria-label={t("周期复盘", "Strategy review")}
    >
      <h2 className="font-semibold">{t("周期复盘", "Strategy review")}</h2>
      <div
        className="flex flex-wrap gap-2"
        role="group"
        aria-label={t("统计周期", "Review period")}
      >
        {(Object.keys(periods) as ReviewPeriod[]).map((key) => (
          <button
            type="button"
            key={key}
            className={
              button + (period === key ? " bg-white/10 font-semibold" : "")
            }
            aria-pressed={period === key}
            onClick={() => {
              if (period !== key) navigate("", key);
            }}
          >
            {t(periods[key][0], periods[key][1])}
          </button>
        ))}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          className={button}
          disabled={
            !scopedReport ||
            Date.parse(scopedReport.start) <=
              Date.parse(scopedReport.session.started_at)
          }
          onClick={() => navigate(scopedReport?.previous_date ?? "")}
        >
          {t("上一周期", "Previous")}
        </button>
        <button type="button" className={button} onClick={() => navigate("")}>
          {t("当前周期", "Current")}
        </button>
        <button
          type="button"
          className={button}
          onClick={refreshReview}
          disabled={!scopedReport}
        >
          {t("刷新复盘", "Refresh review")}
        </button>
        <button
          type="button"
          className={button}
          disabled={!scopedReport?.next_date}
          onClick={() => navigate(scopedReport?.next_date ?? "")}
        >
          {t("下一周期", "Next")}
        </button>
        <input
          aria-label={t("选择复盘日期", "Select review date")}
          type="date"
          value={anchor || scopedReport?.date || ""}
          max={scopedReport?.current_date}
          onChange={(event) => {
            if (event.target.validity.valid) navigate(event.target.value);
          }}
          className="max-w-full min-w-0 rounded border bg-transparent px-2 py-1 text-xs"
        />
      </div>
      {error && (
        <p role="alert" className="text-sm text-amber-300">
          {t("复盘暂不可用。", "Review is unavailable.")}{" "}
          <button type="button" className={button} onClick={refreshReview}>
            {t("重试", "Retry")}
          </button>
        </p>
      )}
      {!scopedReport && !error && (
        <p role="status" className={muted}>
          {t("正在读取完整账本…", "Loading the ledger…")}
        </p>
      )}
      {scopedReport && p && (
        <>
          <p className={muted}>
            UTC+8 · {f.time(scopedReport.start)} → {f.time(scopedReport.end)} ·{" "}
            {scopedReport.in_progress
              ? t("进行中 · 截至", "In progress · as of") +
                " " +
                f.time(scopedReport.cutoff)
              : t("完整周期", "Completed period")}
          </p>
          <Metrics
            values={[
              [
                t("周期净盈亏", "Net P&L"),
                <Pnl key="net" value={p.net_pnl} format={f} t={t} />,
              ],
              [t("模拟收益率", "Paper return"), f.percent(p.period_return)],
              [t("命中率", "Hit rate"), f.percent(p.valid.win_rate)],
              [
                t("有效样本", "Valid sample"),
                `${p.valid.samples} (${p.valid.wins}/${p.valid.losses})`,
              ],
              [t("最大回撤", "Maximum drawdown"), f.percent(p.max_drawdown)],
              [t("已结算", "Settled"), p.settled],
              [t("最长连亏", "Longest loss streak"), p.valid.longest_loss],
              [
                t("正式强信号", "Strong signals"),
                scopedReport.signal_quality.total,
              ],
              [t("提前预警", "Early warnings"), scopedReport.warnings.count],
            ]}
          />
          <p className="text-xs text-amber-300">
            {sampleNotes[scopedReport.sample_level]}
            {p.settled === 0
              ? t(" · 本周期没有结算记录", " · No settlements in this period")
              : ""}
          </p>
          {scopedReport.comparison ? (
            <p className={muted}>
              {t("上一周期", "Previous period")} ·{" "}
              {scopedReport.comparison.same_elapsed
                ? t("同样经过时长", "Same elapsed time")
                : t("完整周期", "Full period")}{" "}
              · {f.amount(scopedReport.comparison.performance.net_pnl)} ·{" "}
              {f.percent(scopedReport.comparison.performance.period_return)} ·{" "}
              {t("截至", "through")} {f.time(scopedReport.comparison.cutoff)}
            </p>
          ) : (
            <p className={muted}>
              {t(
                "上一周期没有可同比的数据。",
                "Comparable prior-period data is unavailable.",
              )}
            </p>
          )}
          {scopedReport.equity.length > 0 &&
            renderCurve(
              scopedReport.equity,
              t("周期已结算资金曲线", "Settled-equity curve"),
              f,
            )}
          <Groups
            name="combinations"
            rows={scopedReport.groups.combinations ?? []}
            format={f}
            t={t}
          />
          <Details report={scopedReport} f={f} t={t} />
          <details className="space-y-2 rounded border p-2.5">
            <summary className="cursor-pointer text-sm font-medium">
              {t("复盘归属与模拟设置", "Session and simulation settings")}
            </summary>
            <p className={muted}>
              {t("会话", "Session")}{" "}
              <span className="break-all">{scopedReport.session.id}</span> ·{" "}
              {f.time(scopedReport.session.started_at)}
            </p>
            <p className={muted}>
              {[
                scopedReport.session.strategy_version,
                scopedReport.session.signal_version,
                scopedReport.session.settlement_version,
              ].join(" · ")}
            </p>
            <p className={muted}>
              {t("冻结研究代理结算来源", "Frozen proxy settlement source")} ·{" "}
              {scopedReport.session.sources.join(", ") || "—"}
            </p>
            <pre className="overflow-x-auto text-xs">
              {JSON.stringify(scopedReport.session.settings, null, 2)}
            </pre>
          </details>
          <details className="space-y-3 rounded border p-2.5">
            <summary className="cursor-pointer text-sm font-medium">
              {t("AI 复盘总结", "AI review summary")}
            </summary>
            <button
              type="button"
              className={button}
              disabled={generating}
              onClick={() => void generate(Boolean(visibleAi))}
            >
              {generating
                ? t("正在生成…", "Generating…")
                : visibleAi
                  ? t("重新生成", "Regenerate")
                  : t("生成AI复盘", "Generate AI review")}
            </button>
            {aiMessage && (
              <p role="status" className="text-sm text-amber-300">
                {aiMessage === "review_ai_running"
                  ? t(
                      "该快照正在生成，请稍后重试。",
                      "This snapshot is being generated.",
                    )
                  : aiMessage === "review_updated"
                    ? t(
                        "统计已更新，请基于新快照重试。",
                        "Statistics changed. Retry on the new snapshot.",
                      )
                    : t(
                        "AI 暂不可用，统计照常显示。",
                        "AI is unavailable. The statistics are still available.",
                      )}
              </p>
            )}
            {visibleAi && (
              <>
                <p className={muted}>
                  {t("生成", "Generated")} {f.time(visibleAi.generated_at)} ·{" "}
                  {t("统计截止", "Statistics cutoff")}{" "}
                  {f.time(visibleAi.statistics_cutoff)} ·{" "}
                  {t("信号结果观察截止", "Signal outcome observation cutoff")}{" "}
                  {f.time(visibleAi.observed_through)} · {visibleAi.model}
                </p>
                {Object.entries(sections).map(([key, label]) => (
                  <div key={key}>
                    <h4 className="text-sm font-semibold">
                      {t(label[0], label[1])}
                    </h4>
                    <p className="mt-1 text-sm leading-relaxed">
                      {
                        visibleAi.sections[
                          key as keyof ReviewSummary["sections"]
                        ]
                      }
                    </p>
                  </div>
                ))}
              </>
            )}
          </details>
        </>
      )}
    </section>
  );
}

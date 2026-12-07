import type {
  EarlyWarning,
  MonitorSignal,
} from "@alpha-radar/types/event-alerts";
import { paperHorizons } from "@alpha-radar/types/event-simulator";
import type { Locale } from "@/lib/i18n/config";
import type { Messages } from "@/lib/i18n/messages";

type ShadowCopy = Messages["eventContracts"]["shadow"];
type Context = { copy: ShadowCopy; locale: Locale };

function reasonText(reason: string, { copy, locale }: Context) {
  const zh = locale === "zh-CN";
  const labels: Record<string, string> = {
    no_rejection: zh ? "等待价格拒绝确认" : "Awaiting price rejection",
    observation_only: zh ? "等待更完整的证据" : "Awaiting stronger evidence",
    ordinary_signal: zh ? "普通信号" : "Ordinary signal",
    awaiting_official_alert: zh
      ? "等待正式提醒记录"
      : "Awaiting a frozen signal alert",
    acceleration: zh ? "原方向仍在加速" : "Original move is accelerating",
    evidence_unavailable: zh
      ? "阻断证据暂不可用"
      : "Safety evidence unavailable",
    direction_unknown: zh ? "方向未知" : "Direction unknown",
    awaiting_next_close: zh
      ? "等待下一根确认K线收盘。"
      : "Waiting for the next confirmation candle to close.",
  };
  return (
    labels[reason] ??
    Object.entries(copy.reasons).find(([key]) => key === reason)?.[1] ??
    copy.reasons.warming_up
  );
}

function directionText(
  direction: MonitorSignal["potential_direction"],
  locale: Locale,
  confirmed = false,
) {
  const zh = locale === "zh-CN";
  if (confirmed) {
    if (direction === "higher") return zh ? "确认上涨" : "Confirmed rise";
    if (direction === "lower") return zh ? "确认下跌" : "Confirmed decline";
  }
  if (direction === "higher") return zh ? "潜在上涨" : "Potential rise";
  if (direction === "lower") return zh ? "潜在下跌" : "Potential decline";
  return zh ? "方向未知" : "Direction unknown";
}

export function availableWarnings(signals: MonitorSignal[], now: number) {
  return signals.flatMap(({ warning }) =>
    warning && Date.parse(warning.expires_at) > now ? [warning] : [],
  );
}

export function WarningBanner({
  warning,
  ...context
}: Context & { warning: EarlyWarning }) {
  const zh = context.locale === "zh-CN";
  return (
    <article
      className="min-w-0 rounded-md border border-amber-400/50 bg-amber-500/10 px-3 py-2"
      data-early-warning={warning.id}
    >
      <p className="text-xs font-medium text-amber-300">
        {zh ? "提前预警" : "Early warning"}
      </p>
      <h2 className="flex flex-wrap gap-x-2 text-sm font-semibold">
        <span>
          {warning.symbol} · {warning.horizon_minutes}m
        </span>
        <span>
          {directionText(warning.direction, context.locale)} · {warning.score}
          /100
        </span>
      </h2>
      <p className="text-xs text-[var(--muted)]">
        {reasonText(warning.reason, context)}
      </p>
    </article>
  );
}

const slots = (["BTCUSDT", "ETHUSDT"] as const).flatMap((symbol) =>
  paperHorizons.map((horizon) => [symbol, horizon] as const),
);

export function SignalMonitorCards({
  signals,
  now,
  ...context
}: Context & { signals: MonitorSignal[]; now: number }) {
  const zh = context.locale === "zh-CN";
  const labels = {
    WAITING: zh ? "等待信号" : "Waiting",
    DEVELOPING: zh ? "信号酝酿" : "Developing",
    WATCH: zh ? "重点观察" : "Watch",
    CONFIRMED: zh ? "强信号确认" : "Strong signal confirmed",
    BLOCKED: zh ? "条件受限" : "Blocked",
  };
  return (
    <div className="grid grid-cols-2 gap-2 lg:grid-cols-4">
      {slots.map(([symbol, horizon]) => {
        const paper = horizon > 30;
        const duration =
          horizon === 60
            ? zh
              ? "1小时"
              : "1h"
            : horizon === 1440
              ? zh
                ? "1天"
                : "1d"
              : `${horizon}m`;
        const item = signals.find(
          (row) => row.symbol === symbol && row.horizon_minutes === horizon,
        );
        const frozen = item?.confirmed;
        const confirmed =
          frozen &&
          frozen.symbol === symbol &&
          frozen.horizon_minutes === horizon &&
          Date.parse(frozen.expires_at) > now
            ? frozen
            : null;
        const assessment = item?.assessment;
        const fresh = Boolean(
          item?.score_expires_at && Date.parse(item.score_expires_at) > now,
        );
        const expiredState =
          item?.state_expires_at != null &&
          Date.parse(item.state_expires_at) <= now;
        const state = confirmed
          ? "CONFIRMED"
          : expiredState
            ? "BLOCKED"
            : (item?.state ?? "WAITING");
        const score = confirmed
          ? confirmed.score
          : fresh
            ? (assessment?.score ?? null)
            : null;
        const evidence = fresh ? assessment?.evidence : undefined;
        const displayedTime = confirmed?.confirmed_at ?? assessment?.as_of;
        const direction = directionText(
          confirmed?.direction ??
            (fresh ? (item?.potential_direction ?? null) : null),
          context.locale,
          confirmed !== null,
        );
        const flags = [
          [
            zh ? "极端偏离" : "Deviation",
            ["bollinger_extreme", "vwap_extension", "atr_impulse"],
          ],
          [
            zh ? "动能衰竭" : "Exhaustion",
            ["rsi_divergence", "momentum_deceleration", "volume_exhaustion"],
          ],
          [
            zh ? "价格拒绝" : "Rejection",
            ["wick_rejection", "band_reentry", "failed_breakout"],
          ],
        ] as const;
        return (
          <article
            className="min-w-0 rounded-md border bg-[var(--panel)] p-2.5 sm:p-3"
            key={symbol + horizon}
            data-monitor-slot={symbol + horizon}
            data-confirmed-signal={confirmed?.signal_id}
          >
            <h2 className="text-sm font-semibold">
              {symbol} · {duration}
              {paper && (
                <small className="ml-2 text-[var(--muted)]">
                  {zh ? "模拟测试" : "Paper test"}
                </small>
              )}
            </h2>
            <div className="text-xs text-[var(--muted)]">{direction}</div>
            <p
              className="mt-1 flex items-baseline gap-1 text-xs text-[var(--muted)]"
              aria-label={zh ? "证据评分" : "Evidence score"}
            >
              <strong className="text-2xl text-[var(--foreground)] tabular-nums">
                {score ?? "—"}
              </strong>{" "}
              / 100
            </p>
            <div
              role={score === null ? undefined : "progressbar"}
              aria-label={zh ? "证据评分" : "Evidence score"}
              aria-valuenow={score ?? undefined}
              className="my-1 h-1 overflow-hidden rounded-full bg-[var(--border)]"
            >
              {score !== null && (
                <div
                  className="h-full rounded-full bg-amber-400"
                  style={{ width: score + "%" }}
                />
              )}
            </div>
            <p
              className={
                state === "WATCH" || state === "DEVELOPING"
                  ? "text-sm font-medium text-amber-300"
                  : "text-sm font-medium"
              }
            >
              {state === "CONFIRMED" && paper && item?.ordinary
                ? zh
                  ? "普通信号确认"
                  : "Ordinary signal confirmed"
                : labels[state]}
            </p>
            {state !== "CONFIRMED" && (
              <p className="mt-1 text-xs text-[var(--muted)]">
                {reasonText(
                  expiredState ? "stale_data" : (item?.reason ?? "warming_up"),
                  context,
                )}
              </p>
            )}
            {!confirmed && (
              <dl className="mt-1 space-y-0.5 text-xs text-[var(--muted)]">
                {flags.map(([label, keys]) => (
                  <div key={label} className="flex justify-between gap-1">
                    <dt>{label}</dt>
                    <dd>
                      {keys.some((key) => evidence?.[key] === true)
                        ? zh
                          ? "有证据"
                          : "Present"
                        : keys.every((key) => evidence?.[key] === false)
                          ? zh
                            ? "未出现"
                            : "Absent"
                          : "—"}
                    </dd>
                  </div>
                ))}
              </dl>
            )}
            <p className="mt-1 text-xs text-[var(--muted)]">
              {confirmed
                ? zh
                  ? "确认时间"
                  : "Confirmed at"
                : zh
                  ? "评估时间"
                  : "Assessed"}{" "}
              {displayedTime ? (
                <time dateTime={displayedTime}>
                  {new Date(displayedTime).toLocaleTimeString(context.locale)}
                </time>
              ) : (
                "—"
              )}
            </p>
            {confirmed && (
              <p className="mt-1 text-xs text-[var(--muted)]">
                {zh ? "参考有效至" : "Reference valid until"}{" "}
                <time dateTime={confirmed.expires_at}>
                  {new Date(confirmed.expires_at).toLocaleTimeString(
                    context.locale,
                  )}
                </time>
              </p>
            )}
          </article>
        );
      })}
    </div>
  );
}

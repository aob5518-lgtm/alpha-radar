import type { SignalAlert } from "@alpha-radar/types/event-alerts";
import { remaining } from "@/lib/event-alerts";
import type { Locale } from "@/lib/i18n/config";

export function EventSignalCard({
  signal,
  now,
  locale,
  popup = false,
  children,
}: {
  signal: SignalAlert;
  now: number;
  locale: Locale;
  popup?: boolean;
  children?: React.ReactNode;
}) {
  const zh = locale === "zh-CN";
  const up = signal.direction === "higher";
  const expired = Date.parse(signal.expires_at) <= now;
  const method =
    signal.entry_rule === "horizon-pullback-30m-v1"
      ? zh
        ? "趋势回踩"
        : "Trend pullback"
      : signal.entry_rule === "horizon-reversal-10m-v1"
        ? zh
          ? "衰竭反转"
          : "Exhaustion reversal"
        : zh
          ? "放量反转"
          : "Volume reversal";
  return (
    <article
      id={(popup ? "popup-" : "signal-") + signal.signal_id}
      data-signal-id={signal.signal_id}
      data-expired={expired}
      tabIndex={-1}
      className="scroll-mt-20 rounded-lg border bg-[var(--panel)] p-4 sm:p-5"
    >
      <h2 className="text-2xl font-bold tracking-tight">{signal.symbol}</h2>
      <p
        className={`mt-1 text-3xl font-extrabold sm:text-4xl ${up ? "text-emerald-300" : "text-rose-300"}`}
      >
        <span aria-hidden>{up ? "↗" : "↘"}</span>{" "}
        {up ? (zh ? "上涨 HIGHER" : "HIGHER") : zh ? "下跌 LOWER" : "LOWER"}
      </p>
      <dl className="mt-3 grid grid-cols-[1fr_auto] gap-x-3 gap-y-1 text-sm">
        <dt>{zh ? "合约期限" : "Contract duration"}</dt>
        <dd className="text-right font-semibold">
          {signal.horizon_minutes} {zh ? "分钟" : "min"}
        </dd>
        <dt>{signal.route ? method : zh ? "证据评分" : "Evidence score"}</dt>
        <dd className="text-right font-semibold">
          {signal.route === "paper"
            ? zh
              ? "正式模拟已开仓"
              : "Paper entry"
            : signal.route === "shadow"
              ? zh
                ? "影子单已开仓"
                : "Shadow entry"
              : `${signal.score}/100`}
        </dd>
        <dt className="self-center">
          {zh ? "信号参考有效时间" : "Signal reference window"}
        </dt>
        <dd className="text-right text-xl font-bold tabular-nums">
          {expired ? (zh ? "已过期" : "Expired") : remaining(signal, now)}
        </dd>
      </dl>
      {children && <div className="mt-3 flex flex-wrap gap-2">{children}</div>}
    </article>
  );
}

import type { ShockBoard } from "@alpha-radar/types/event-alerts";
import type { Locale } from "@/lib/i18n/config";

const reasons: Record<string, [string, string]> = {
  half_wait_turn: ["等待永续和指数同时回转", "Waiting for both prices to turn"],
  half_passed: [
    "价格已回转过半，本根跳过",
    "Reversal beyond halfway · skipped",
  ],
  waiting_volume: ["等待放量", "Waiting for volume"],
  volume_unavailable: ["缺少量能基准", "Volume baseline unavailable"],
  both_extremes: ["双向突破，跳过", "Both extremes broken · skipped"],
  no_breakout: ["已放量，尚未突破前高或前低", "Volume surge · no breakout"],
  rsi_not_extreme: [
    "已放量，RSI 未到超买或超卖",
    "Volume surge · RSI outside reversal range",
  ],
  qualified: ["反转预警已触发", "Reversal detected"],
  first_alert_only: ["本周期仅取首次预警", "First alert only"],
  alert_outside_band: ["预警时价格已离开针尖", "Price outside band at alert"],
  request_outside_band: [
    "请求时价格已离开针尖",
    "Price outside band at request",
  ],
  quote_gap: ["实时价格或时间覆盖不足", "Insufficient quote coverage"],
  new_extreme: ["出现新极值，跳过", "New extreme · skipped"],
  requested: ["已请求，等待开仓价格", "Requested · awaiting opening price"],
  opened: ["已开仓", "Opened"],
  observation_only: ["仅观察", "Observation only"],
  missing_open: ["开仓秒缺价，未开仓", "Opening price missing"],
  missing_expiry: ["已开仓，到期秒缺价", "Expiry price missing"],
  win: ["已结算 · 命中", "Settled · win"],
  loss: ["已结算 · 未命中", "Settled · loss"],
  tie: ["已结算 · 平局", "Settled · tie"],
  overlap: ["同期限持仓重叠", "Overlapping position"],
  manual_pause: ["手动暂停", "Manually paused"],
  insufficient_bankroll: ["可用模拟资金不足", "Insufficient paper funds"],
  daily_loss_limit: ["当日亏损上限", "Daily loss limit"],
  max_active_bets: ["已达持仓上限", "Position limit"],
  recovery_pending: ["等待影子单结算", "Pending shadow entry"],
  recovery_draining: ["等待在途订单结算", "Waiting for open orders"],
  cooldown: ["冷却中", "Cooldown"],
  horizon_disabled: ["期限已关闭", "Horizon disabled"],
  ineligible: ["超出账户准入范围", "Ineligible for account"],
  before_shadow: ["早于影子模式开始时间", "Before shadow start"],
  reconciliation: ["等待账本核对", "Ledger reconciliation"],
  day_changed: ["跨日，跳过", "Day changed · skipped"],
};

export function ShockActivity({
  board,
  locale,
}: {
  board: ShockBoard;
  locale: Locale;
}) {
  const zh = locale === "zh-CN";
  const label = (value: string) => reasons[value]?.[zh ? 0 : 1] ?? value;
  const time = (value: string) =>
    new Intl.DateTimeFormat(locale, {
      timeZone: "Asia/Kuala_Lumpur",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(new Date(value));
  return (
    <section className="space-y-2" data-shock-activity>
      <h2 className="font-semibold">
        {zh ? "放量反转监控" : "Volume reversal monitor"}
      </h2>
      <p className="text-xs text-[var(--muted)]">
        {board.scan_at
          ? `${time(board.scan_at)} UTC+8`
          : zh
            ? "等待新鲜扫描数据"
            : "Awaiting fresh scan"}
      </p>
      <div className="grid grid-cols-2 gap-2 lg:grid-cols-4">
        {board.slots.map((s) => (
          <article
            key={s.symbol + s.period}
            className="rounded border p-2 text-sm"
          >
            <strong>
              {s.symbol} · {s.period}m → {s.horizon}m
            </strong>
            <p>
              {s.multiple.toFixed(2)}× · RSI {s.rsi.toFixed(1)}
            </p>
            <p>{label(s.reason)}</p>
            {s.horizon > 30 && <small>{label("observation_only")}</small>}
          </article>
        ))}
      </div>
      <details>
        <summary>
          {zh
            ? "最近反转预警及模拟处理"
            : "Recent reversal alerts and decisions"}{" "}
          ({board.recent.length})
        </summary>
        {!board.recent.length && (
          <p>{zh ? "暂无反转预警记录" : "No reversal alerts recorded"}</p>
        )}
        <ul className="max-h-72 space-y-1 overflow-auto text-sm">
          {board.recent.map((r) => (
            <li key={r.id}>
              {time(r.at)} · {r.symbol} · {r.horizon}m ·{" "}
              {r.direction === "higher"
                ? zh
                  ? "看涨"
                  : "Higher"
                : zh
                  ? "看跌"
                  : "Lower"}{" "}
              · {r.multiple.toFixed(2)}× · RSI {r.rsi.toFixed(1)} ·{" "}
              {label(r.status)}
              {["opened", "win", "loss", "tie", "missing_expiry"].includes(
                r.status,
              ) &&
                (r.route === "paper"
                  ? zh
                    ? " · 正式模拟"
                    : " · Paper"
                  : zh
                    ? " · 影子单"
                    : " · Shadow")}
            </li>
          ))}
        </ul>
      </details>
    </section>
  );
}

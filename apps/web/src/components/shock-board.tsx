import type { ShockBoard } from "@alpha-radar/types/event-alerts";
import type { Locale } from "@/lib/i18n/config";

const reasons: Record<string, [string, string]> = {
  restart_gap: [
    "连接或进程重启，本次预警终止",
    "Connection/process restarted · setup ended",
  ],
  warming_up: ["正在连续预热，尚不接单", "Warming up · entries disabled"],
  data_gap: ["分钟数据中断，重新预热", "Minute gap · warming up"],
  late_signal: ["确认数据到达过晚，跳过", "Late confirmation · skipped"],
  setup: ["已预警，等待确认（尚未下注）", "Setup · awaiting confirmation"],
  waiting_reclaim: [
    "已放量，等待收回结构及反转确认",
    "Shock armed · waiting for reclaim",
  ],
  rsi_episode_wait: [
    "等待新的RSI极值事件或复位",
    "Waiting for a new RSI episode",
  ],
  no_structure_break: ["尚未突破3分钟局部结构", "No 3m structure break"],
  waiting_pullback: [
    "趋势已确认，等待5分钟回踩",
    "Trend confirmed · waiting for 5m pullback",
  ],
  waiting_resume: [
    "回踩已记录，等待1分钟重新启动",
    "Pullback armed · waiting for 1m resumption",
  ],
  trend_unclear: [
    "15分钟与30分钟趋势不明确或不同向",
    "15m/30m trend unclear or conflicting",
  ],
  trend_changed: ["趋势改变，候选失效", "Trend changed · setup invalidated"],
  structure_invalid: [
    "结构已破坏，候选失效",
    "Structure broken · setup invalidated",
  ],
  setup_timeout: ["等待确认超时，本次放弃", "Confirmation timed out · skipped"],
  price_chased: [
    "回转已过追价上限，本次放弃",
    "Reversal beyond entry limit · skipped",
  ],
  observation_waiting: [
    "原版观察预热中，不参与资金",
    "Legacy observation warming up",
  ],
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
  position_busy: ["已有在途单，跳过本信号", "Position occupied"],
  before_position_closed: [
    "信号早于上一仓结束",
    "Signal preceded the last close",
  ],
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
        {board.version === "event-horizon-paper-v1"
          ? zh
            ? "分周期策略监控"
            : "Horizon strategy monitor"
          : zh
            ? "放量反转监控"
            : "Volume reversal monitor"}
      </h2>
      <p className="text-xs text-[var(--muted)]">
        {board.scan_at
          ? `${time(board.scan_at)} UTC+8`
          : zh
            ? "等待新鲜扫描数据"
            : "Awaiting fresh scan"}
      </p>
      {(board.strategies ?? []).length > 0 && (
        <div className="grid gap-2 sm:grid-cols-2" data-horizon-performance>
          {board.strategies?.map((s) => (
            <article key={s.strategy} className="rounded border p-2 text-sm">
              <strong>
                {s.horizon}m · {zh ? "本版正式模拟" : "This version · Paper"}
              </strong>
              <p>
                {zh ? "胜 / 负 / 待结算 / 作废" : "Win / Loss / Pending / Void"}
                : {s.win} / {s.loss} / {s.pending} / {s.void}
              </p>
              <p>
                {zh ? "命中率" : "Win rate"}:{" "}
                {s.win_rate === null
                  ? "—"
                  : (Number(s.win_rate) * 100).toFixed(1) + "%"}{" "}
                · {zh ? "净盈亏" : "Net P&L"}: {Number(s.net_pnl).toFixed(2)}{" "}
                USDT
              </p>
              <small>
                {zh
                  ? "仅统计本版正式订单，不含旧版及影子单"
                  : "Current-version paper only; excludes legacy and shadow"}
              </small>
            </article>
          ))}
        </div>
      )}
      <div className="grid grid-cols-2 gap-2 lg:grid-cols-4">
        {board.slots.map((s) => (
          <article
            key={s.symbol + s.period}
            className="rounded border p-2 text-sm"
          >
            <strong>
              {s.symbol} · {s.period}m → {s.horizon}m
            </strong>
            {s.strategy === "horizon-reversal-10m-v1" && (
              <p>
                {zh
                  ? "5m环境 · 3m结构 · 1m衰竭反转"
                  : "5m context · 3m structure · 1m reversal"}
              </p>
            )}
            {s.strategy === "horizon-pullback-30m-v1" && (
              <p>
                {zh
                  ? "15m/30m趋势 · 5m回踩 · 1m确认"
                  : "15m/30m trend · 5m pullback · 1m confirmation"}
              </p>
            )}
            {s.environment && (
              <small>
                {zh ? "环境" : "Context"}:{" "}
                {(
                  {
                    up: zh ? "上涨" : "Up",
                    down: zh ? "下跌" : "Down",
                    range: zh ? "震荡/不同向" : "Range / conflicting",
                    unknown: zh ? "等待预热" : "Warming up",
                  } as Record<string, string>
                )[s.environment] ?? s.environment}
              </small>
            )}
            <p>
              {s.multiple.toFixed(2)}× · RSI {s.rsi.toFixed(1)}
            </p>
            <p>{label(s.reason)}</p>
            {s.horizon > 30 && (
              <small>
                {zh
                  ? "原版仅观察；新大周期规则未启用"
                  : "Legacy observation; new long-horizon rules inactive"}
              </small>
            )}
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

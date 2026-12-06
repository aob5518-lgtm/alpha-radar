"use client";

import type {
  Recovery,
  ShadowOrder,
  SimulatorSession,
} from "@alpha-radar/types/event-simulator";
import { useEffect, useState } from "react";
import type { Locale } from "@/lib/i18n/config";

export function EventRecoveryPanel({
  recovery,
  session,
  locale,
}: {
  recovery: Recovery;
  session: SimulatorSession;
  locale: Locale;
}) {
  const active = recovery.active_bet;
  const activeOrderId = active?.id;
  const [now, setNow] = useState(0);
  useEffect(() => {
    if (!activeOrderId) return;
    const update = () => setNow(Date.now());
    update();
    const timer = setInterval(update, 1000);
    return () => clearInterval(timer);
  }, [activeOrderId]);
  const t = (zh: string, en: string) => (locale === "zh-CN" ? zh : en);
  const time = new Intl.DateTimeFormat(locale, {
    timeZone: "Asia/Kuala_Lumpur",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
  const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 6 });
  const mode = {
    normal: t("正常模拟模式", "Normal paper mode"),
    draining: t("等待已有正常订单结算", "Waiting for existing paper orders"),
    shadow: t("影子验证模式", "Shadow verification"),
    archived: t("会话已归档", "Session archived"),
  };
  const outcomes = {
    active: t("待结算", "Pending"),
    win: t("命中", "Hit"),
    loss: t("未命中", "Miss"),
    void: t("作废", "Void"),
  };
  const terms = (bet: ShadowOrder) =>
    `${bet.symbol} · ${bet.horizon_minutes}m · ${bet.direction === "higher" ? t("上涨", "Higher") : t("下跌", "Lower")} · ${bet.score}/100`;
  const { wins, losses, voids, pending } = recovery.totals;
  const size = wins + losses + voids + pending;
  const remaining =
    active && now
      ? Math.max(0, Math.ceil((Date.parse(active.expiry_at) - now) / 1000))
      : null;
  return (
    <section
      className="space-y-2 rounded border p-3 text-sm"
      data-recovery-state={recovery.state}
    >
      <h3 className="font-semibold">
        {session.manual_shadow_at
          ? t("手动影子", "Manual shadow")
          : session.status === "paused"
            ? t("手动暂停", "Manually paused")
            : recovery.state === "normal" && session.daily_limit_reached
              ? t("日亏损风控阻断", "Daily loss limit")
              : mode[recovery.state]}
      </h3>
      {session.manual_shadow_at ? (
        <p>
          {t(
            "点击「恢复模拟」结束手动影子模式。",
            "Select Resume paper betting to end manual shadow mode.",
          )}
        </p>
      ) : recovery.triggered_at ? (
        <p>
          {recovery.trigger_reason === "legacy_cooldown"
            ? t("承接旧版冷却阻断", "Inherited legacy cooldown")
            : t("连亏触发", "Triggered by loss streak")}
          {" · "}
          {time.format(new Date(recovery.triggered_at))}
          {" · "}
          {t(
            "恢复条件：一笔影子单结算命中",
            "Resumes after one settled shadow hit",
          )}
        </p>
      ) : recovery.state === "normal" ? (
        <p>
          {t("当前风控连亏", "Current risk loss streak")} {recovery.loss_count}/
          {recovery.loss_limit}
        </p>
      ) : null}
      {session.daily_limit_reached &&
        recovery.state === "normal" &&
        recovery.recovered_at && (
          <p>
            {t(
              "影子验证通过，正常模拟仍受日亏损风控限制",
              "Shadow verification passed. The daily limit still blocks paper orders.",
            )}
          </p>
        )}
      <p className="text-xs text-[var(--muted)]">
        {t(
          "复盘日界线 UTC+8 00:00 · 风控日界线 UTC+8 08:00",
          "Review day UTC+8 00:00 · Risk day UTC+8 08:00",
        )}
      </p>
      {active && (
        <div
          className="space-y-1 rounded border p-2"
          data-shadow-order={active.id}
        >
          <p className="font-medium">
            {terms(active)}
            {active.manual && t(" · 手动", " · Manual")}
          </p>
          <p>
            {t("参考价", "Reference")}{" "}
            {number.format(Number(active.reference_price))} ·{" "}
            {remaining !== null && remaining > 0
              ? `${remaining} ${t("秒后到期", "s to expiry")}`
              : outcomes.active}
          </p>
          <p className="text-xs">
            {time.format(new Date(active.created_at))} →{" "}
            {time.format(new Date(active.expiry_at))}
          </p>
          <p className="text-xs">
            {t(
              "影子验证单，不计入正常模拟账户盈亏。",
              "Shadow verification order. Excluded from the paper bankroll.",
            )}
          </p>
        </div>
      )}
      <details className="space-y-2">
        <summary className="cursor-pointer">
          {t("影子历史", "Shadow history")} · {size}
        </summary>
        <p className="text-xs">
          {outcomes.win} {wins} · {outcomes.loss} {losses} · {outcomes.void}{" "}
          {voids} · {outcomes.active} {pending}
          {" · "}
          {t("命中率", "Hit rate")}{" "}
          {wins + losses
            ? `${((wins * 100) / (wins + losses)).toFixed(2)}%`
            : "—"}
          {" · "}
          {t("恢复次数", "Recoveries")} {recovery.recovery_count}
        </p>
        <p className="text-xs">
          {t("假设净盈亏", "Hypothetical P&L")}{" "}
          {number.format(Number(recovery.totals.hypothetical_pnl))} USDT
        </p>
        {recovery.history.map((bet) => (
          <p key={bet.id} className="border-t pt-1 text-xs">
            {terms(bet)}
            {bet.manual && t(" · 手动", " · Manual")} · {outcomes[bet.status]} ·{" "}
            {time.format(new Date(bet.created_at))}
          </p>
        ))}
      </details>
    </section>
  );
}

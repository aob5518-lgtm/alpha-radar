"use client";

import type {
  MoneyManagementSettings,
  SimulatorSession,
} from "@alpha-radar/types/event-simulator";
import { useState, type FormEvent } from "react";

const input =
  "w-full rounded border bg-[var(--background)] px-2 py-1.5 text-sm";

export function PaperMoneyManagement({
  session,
  zh,
  disabled,
  onSave,
}: {
  session: SimulatorSession;
  zh: boolean;
  disabled: boolean;
  onSave: (settings: MoneyManagementSettings) => void;
}) {
  const settings = session.settings_snapshot;
  const ladder = settings.doubling ?? {
    enabled: false,
    initial_stake: "1",
    multiplier: "2",
    max_doubles: 6,
  };
  const [enabled, setEnabled] = useState(ladder.enabled);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const markets = (["BTCUSDT", "ETHUSDT"] as const).filter((market) =>
      data.has(market),
    );
    if (!markets.length) return;
    onSave({
      markets,
      stake_mode: data.get("stake_mode") === "fixed" ? "fixed" : "percentage",
      fixed_stake: String(data.get("fixed_stake")),
      stake_percent: String(data.get("stake_percent")),
      max_daily_loss_percent: String(data.get("max_daily_loss_percent")),
      doubling: {
        enabled,
        initial_stake: String(data.get("initial_stake")),
        multiplier: String(data.get("multiplier")),
        max_doubles: Number(data.get("max_doubles")),
      },
    });
  }

  return (
    <form className="mt-3 space-y-3 rounded-md border p-3" onSubmit={submit}>
      <h3 className="text-sm font-medium">
        {zh ? "模拟资金设置" : "Paper stake settings"}
      </h3>
      <fieldset className="flex flex-wrap gap-3 text-sm" disabled={disabled}>
        <legend>
          {zh ? "标的（至少选一个）" : "Markets (select at least one)"}
        </legend>
        {(["BTCUSDT", "ETHUSDT"] as const).map((market) => (
          <label key={market} className="flex items-center gap-1">
            <input
              type="checkbox"
              name={market}
              defaultChecked={settings.markets.includes(market)}
            />
            {market.slice(0, 3)}
          </label>
        ))}
      </fieldset>
      <fieldset
        className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4"
        disabled={disabled}
      >
        <label className="text-xs">
          {zh ? "基础下注方式" : "Base stake mode"}
          <select
            className={input}
            name="stake_mode"
            defaultValue={settings.stake_mode}
          >
            <option value="percentage">
              {zh ? "按余额比例" : "Balance percentage"}
            </option>
            <option value="fixed">{zh ? "固定金额" : "Fixed amount"}</option>
          </select>
        </label>
        {(
          [
            ["fixed_stake", zh ? "固定下注金额" : "Fixed stake", 200000],
            [
              "stake_percent",
              zh ? "余额下注比例（%）" : "Stake percentage (%)",
              2,
            ],
            [
              "max_daily_loss_percent",
              zh ? "当日亏损预算（%）" : "Daily loss budget (%)",
              100,
            ],
          ] as const
        ).map(([name, label, max]) => (
          <label key={name} className="text-xs">
            {label}
            <input
              className={input}
              type="number"
              name={name}
              min=".01"
              max={max}
              step=".01"
              defaultValue={settings[name]}
              required
            />
          </label>
        ))}
      </fieldset>
      <label className="flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={enabled}
          disabled={disabled}
          onChange={(event) => setEnabled(event.target.checked)}
        />
        {zh ? "开启正式模拟倍投" : "Enable loss-based stake progression"}
      </label>
      <fieldset className="grid gap-3 sm:grid-cols-3" disabled={disabled}>
        {(
          [
            [
              "initial_stake",
              zh ? "初始金额" : "Starting stake",
              ".01",
              "200000",
              ".01",
            ],
            [
              "multiplier",
              zh ? "每次加倍倍数" : "Stake multiplier",
              "1.01",
              "10",
              ".01",
            ],
            [
              "max_doubles",
              zh ? "初始单后最多加倍次数" : "Max increases after first bet",
              "1",
              "6",
              "1",
            ],
          ] as const
        ).map(([name, label, min, max, step]) => (
          <label key={name} className="text-xs">
            {label}
            <input
              className={input}
              type="number"
              name={name}
              min={min}
              max={max}
              step={step}
              defaultValue={ladder[name]}
              required
            />
          </label>
        ))}
      </fieldset>
      <p className="text-xs text-[var(--muted)]">
        {zh
          ? "正式单命中或最高档未命中后回到初始金额。修改倍投参数会从初始金额重新开始。所有标的和期限共用一个仓位。"
          : "A paper win, loss at the final step, or change to progression settings restarts at the starting stake. All markets and horizons share one slot."}
      </p>
      {ladder.enabled && session.next_stake != null && (
        <p className="text-sm" role="status">
          {zh
            ? `当前档位 ${(session.doubling_step ?? 0) + 1}，正式单金额 ${session.next_stake}`
            : `Step ${(session.doubling_step ?? 0) + 1}, paper stake ${session.next_stake}`}
          {session.next_stake_block === "daily_loss_limit"
            ? zh
              ? "（超过当日亏损预算）"
              : " (over daily loss budget)"
            : session.next_stake_block === "insufficient_bankroll"
              ? zh
                ? "（模拟余额不足）"
                : " (insufficient paper balance)"
              : null}
        </p>
      )}
      <button
        className="rounded border px-3 py-1.5 text-sm disabled:opacity-50"
        type="submit"
        disabled={disabled}
      >
        {zh ? "保存资金设置" : "Save stake settings"}
      </button>
    </form>
  );
}

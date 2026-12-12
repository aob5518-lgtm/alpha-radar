"use client";

import type { ProfitProtectionSettings } from "@alpha-radar/types/event-simulator";

const input =
  "w-full rounded border bg-[var(--background)] px-2 py-1.5 text-sm";

export function ProfitProtectionStatus({
  settings,
  mode,
  wins,
  zh,
}: {
  settings: ProfitProtectionSettings;
  mode: "normal" | "protected_paper" | "recovery_shadow";
  wins: number;
  zh: boolean;
}) {
  if (!settings.enabled)
    return <span>{zh ? "盈利保护已关闭" : "Profit protection disabled"}</span>;
  if (mode === "recovery_shadow")
    return (
      <span>
        {zh ? "盈利保护影子 · 连续命中" : "Profit shadow · Consecutive wins"}{" "}
        {wins}/{settings.win_target}
      </span>
    );
  if (mode === "protected_paper")
    return <span>{zh ? "盈利保护中" : "Profit protected"}</span>;
  return (
    <span>
      {zh ? "盈利保护待触发" : "Profit trigger pending"}（
      {Number(settings.profit_percent)}%）
    </span>
  );
}

export function ProfitProtectionForm({
  settings,
  zh,
  busy,
  saveBlockedReason,
  onSave,
}: {
  settings: ProfitProtectionSettings;
  zh: boolean;
  busy: boolean;
  saveBlockedReason: string | null;
  onSave: (settings: ProfitProtectionSettings) => void;
}) {
  return (
    <form
      data-profit-protection-settings
      className="mt-4 space-y-3 border-t pt-4"
      onSubmit={(event) => {
        event.preventDefault();
        if (busy || saveBlockedReason) return;
        const data = new FormData(event.currentTarget);
        onSave({
          enabled: data.has("enabled"),
          profit_percent: String(data.get("profit_percent")),
          win_target: Number(data.get("win_target")),
        });
      }}
    >
      <h3 className="font-semibold">{zh ? "盈利保护" : "Profit protection"}</h3>
      <fieldset disabled={busy} className="space-y-3">
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            name="enabled"
            defaultChecked={settings.enabled}
          />
          {zh ? "启用盈利保护" : "Enable profit protection"}
        </label>
        <div className="grid max-w-lg gap-3 sm:grid-cols-2">
          <label className="text-xs">
            {zh ? "日盈利触发比例（%）" : "Daily profit trigger (%)"}
            <input
              className={input}
              type="number"
              name="profit_percent"
              min="0.01"
              max="100"
              step="0.01"
              defaultValue={settings.profit_percent}
              required
            />
          </label>
          <label className="text-xs">
            {zh
              ? "影子单连续命中恢复单数"
              : "Consecutive shadow wins to resume"}
            <input
              className={input}
              type="number"
              name="win_target"
              min={1}
              max={100}
              step={1}
              defaultValue={settings.win_target}
              required
            />
          </label>
        </div>
        <p className="max-w-3xl text-xs text-[var(--muted)]">
          {zh
            ? "沿用 UTC+8 当日已结算盈利口径。达到目标后继续正常模拟，未命中转盈利保护影子，连续命中设定单数后恢复，循环至次日。修改参数不主动解除现有影子；关闭会退出盈利保护，但不会解除手动暂停、手动影子或连亏保护。已有订单正常结算，余额和历史不重置。"
            : "Uses settled daily profit in UTC+8. After the target is reached, paper entries continue until a loss; consecutive shadow wins then resume paper entries. The cycle resets next day. Editing parameters never forces a shadow exit. Disabling only ends profit protection, not manual or loss-streak protection. Existing orders and balances remain unchanged."}
        </p>
      </fieldset>
      {saveBlockedReason && (
        <p
          id="profit-protection-save-status"
          role="status"
          className="text-sm text-amber-200"
        >
          {saveBlockedReason}
        </p>
      )}
      <button
        type="submit"
        className="rounded border px-3 py-1.5 text-sm hover:bg-white/5 disabled:opacity-50"
        disabled={busy || Boolean(saveBlockedReason)}
        aria-describedby={
          saveBlockedReason ? "profit-protection-save-status" : undefined
        }
      >
        {zh ? "保存盈利保护设置" : "Save profit protection settings"}
      </button>
    </form>
  );
}

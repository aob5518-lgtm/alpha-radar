"use client";

import {
  paperHorizons,
  type HorizonSettings,
} from "@alpha-radar/types/event-simulator";
import type { FormEvent } from "react";

export function PaperHorizonSettings({
  settings,
  shock,
  disabled,
  zh,
  onSave,
}: {
  settings: HorizonSettings;
  shock?: boolean;
  disabled: boolean;
  zh: boolean;
  onSave: (settings: HorizonSettings) => void;
}) {
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const payout = (horizon: number) =>
      String(fields.get(`payout_${horizon}m`) ?? "");
    onSave({
      horizons: paperHorizons.filter((horizon) =>
        fields.has(`enabled_${horizon}`),
      ),
      payout_10m: payout(10),
      payout_30m: payout(30),
      payout_60m: payout(60),
      payout_1440m: payout(1440),
    });
  }
  return (
    <form className="mt-4 space-y-2 text-sm" onSubmit={save}>
      <fieldset className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
        <legend className="mb-2 font-semibold">
          {zh ? "预测期限与模拟赔付" : "Horizons and paper payouts"}
        </legend>
        <p className="col-span-full text-xs text-slate-400">
          {shock
            ? zh
              ? "10分钟及30分钟可参与资金模拟。1小时和1天只做观察。"
              : "10m and 30m can use paper funds. 1h and 1d are observation only."
            : zh
              ? "30分钟、1小时、1天：勾选并保存后参与正式模拟，取消后只记期限影子单。手动暂停优先。"
              : "For 30m, 1h and 1d, check for paper orders or uncheck for horizon shadow orders, then save. Manual pause takes priority."}
        </p>
        {paperHorizons.map((horizon) => (
          <div className="space-y-1 rounded border p-2" key={horizon}>
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                name={`enabled_${horizon}`}
                defaultChecked={
                  settings.horizons.includes(horizon) &&
                  !(shock && horizon > 30)
                }
                disabled={shock && horizon > 30}
              />
              {horizon === 1440
                ? zh
                  ? "1天"
                  : "1d"
                : horizon === 60
                  ? zh
                    ? "1小时"
                    : "1h"
                  : `${horizon}m`}
              {horizon > 30 && (
                <small>
                  {shock
                    ? zh
                      ? "仅观察"
                      : "Observe only"
                    : zh
                      ? "模拟测试"
                      : "Paper test"}
                </small>
              )}
            </label>
            <label className="block">
              {zh ? "总赔付倍率" : "Total payout multiplier"}
              <input
                className="mt-1 block w-full rounded border bg-transparent p-1"
                type="number"
                name={`payout_${horizon}m`}
                min="1.01"
                max="10"
                step="0.01"
                required
                defaultValue={settings[`payout_${horizon}m`] ?? "1.80"}
              />
            </label>
          </div>
        ))}
      </fieldset>
      <button
        type="submit"
        className="rounded border px-3 py-1.5 disabled:opacity-40"
        disabled={disabled}
      >
        {zh ? "保存期限设置" : "Save horizons"}
      </button>
    </form>
  );
}

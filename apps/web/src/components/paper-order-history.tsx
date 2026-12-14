"use client";

import type {
  HistoryFilter,
  HistoryPage,
} from "@alpha-radar/types/event-simulator";
import { useEffect, useState } from "react";
import type { Locale } from "@/lib/i18n/config";

export function PaperOrderHistory({
  sessionId,
  version,
  locale,
}: {
  sessionId: string;
  version: number;
  locale: Locale;
}) {
  const zh = locale === "zh-CN";
  const t = (chinese: string, english: string) => (zh ? chinese : english);
  const filters: Record<HistoryFilter, string> = {
    all: t("全部", "All"),
    paper: t("正式模拟", "Paper"),
    shadow: t("影子单", "Shadow"),
    ordinary: t("普通信号", "Ordinary"),
    strong: t("强信号", "Strong"),
  };
  const [selection, setSelection] = useState<{
    category: HistoryFilter;
    page: number;
  }>({ category: "all", page: 1 });
  const [jump, setJump] = useState("");
  const [result, setResult] = useState<{
    key: string;
    value: HistoryPage | null;
  } | null>(null);
  const key = new URLSearchParams({
    session_id: sessionId,
    category: selection.category,
    page: String(selection.page),
  }).toString();
  const data = result?.key === key ? result.value : undefined;
  useEffect(() => {
    const controller = new AbortController();
    fetch("/api/v1/event-simulator/history?" + key, {
      signal: controller.signal,
      cache: "no-store",
    })
      .then(async (response) => {
        if (!response.ok) throw new Error("history unavailable");
        const value = (await response.json()) as HistoryPage;
        if (!controller.signal.aborted) setResult({ key, value });
      })
      .catch(() => {
        if (!controller.signal.aborted) setResult({ key, value: null });
      });
    return () => controller.abort();
  }, [key, version]);

  const time = new Intl.DateTimeFormat(locale, {
    timeZone: "Asia/Kuala_Lumpur",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
  const amount = new Intl.NumberFormat(locale, {
    maximumFractionDigits: 2,
    minimumFractionDigits: 2,
  });
  const price = (number: string | null) =>
    number === null
      ? "—"
      : number.replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "");
  const value = (number: string | null) =>
    number === null ? "—" : amount.format(Number(number));
  const move = (page: number) => {
    setSelection({ category: selection.category, page });
    setJump("");
  };
  const control = "rounded border px-2 py-1 disabled:opacity-40";
  const status = {
    win: t("命中", "Hit"),
    loss: t("未命中", "Miss"),
    void: t("作废", "Void"),
    active: t("待结算", "Pending"),
  };
  return (
    <div data-paper-order-history className="space-y-3 text-sm">
      <label className="flex items-center gap-2">
        {t("分类", "Category")}
        <select
          className="rounded border bg-[var(--background)] p-1"
          value={selection.category}
          onChange={(event) => {
            setSelection({
              page: 1,
              category: event.target.value as HistoryFilter,
            });
            setJump("");
          }}
        >
          {Object.entries(filters).map(([code, label]) => (
            <option value={code} key={code}>
              {label}
            </option>
          ))}
        </select>
      </label>
      {data === undefined && (
        <p role="status">{t("正在加载记录…", "Loading history…")}</p>
      )}
      {data === null && (
        <p role="alert">
          {t("暂时无法读取下注历史。", "Unable to load history.")}
        </p>
      )}
      {data && (
        <>
          {!data.total ? (
            <p>
              {t("此分类暂无结算记录。", "No settled orders in this category.")}
            </p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left whitespace-nowrap">
                <thead>
                  <tr>
                    {[
                      t("开单时间", "Opened"),
                      t("类型", "Type"),
                      t("信号", "Signal"),
                      t("参考价 → 结算价", "Reference → Settlement"),
                      t("下注额", "Stake"),
                      t("结果", "Result"),
                      t("盈亏", "P&L"),
                      t("余额", "Balance"),
                    ].map((label) => (
                      <th key={label} scope="col" className="border-b p-2">
                        {label}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {data.items.map((item) => (
                    <tr
                      className="border-b"
                      data-history-order={item.id}
                      key={item.kind + item.id}
                    >
                      <td className="p-2">
                        {time.format(new Date(item.created_at))}
                      </td>
                      <td className="p-2">
                        {item.kind === "paper"
                          ? filters.paper
                          : item.horizon_shadow
                            ? t("期限影子", "Horizon shadow")
                            : item.manual
                              ? t("手动影子", "Manual shadow")
                              : t("自动影子", "Automatic shadow")}
                      </td>
                      <td className="p-2">
                        {item.symbol} · {item.horizon_minutes}m ·{" "}
                        {item.direction === "higher"
                          ? t("涨", "Higher")
                          : t("跌", "Lower")}{" "}
                        · {item.score || t("规则信号", "Rule-based signal")}
                      </td>
                      <td className="p-2">
                        {price(item.reference_price)} →{" "}
                        {price(item.settlement_price)}
                      </td>
                      <td className="p-2">
                        {value(item.stake)} · {Number(item.payout)}×
                      </td>
                      <td className="p-2">
                        {item.settlement_source ===
                        "binance_public_index_minute_bound_v1"
                          ? `${status[item.status]} · ${t("指数区间补核", "Index range verified")}`
                          : item.status === "void" &&
                              item.settlement_price === null
                            ? t("缺价退款", "Refund · price unavailable")
                            : status[item.status]}
                      </td>
                      <td className="p-2">{value(item.pnl)}</td>
                      <td className="p-2">{value(item.bankroll_after)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <form
            className="flex flex-wrap items-center gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              if (jump && Number(jump) >= 1 && Number(jump) <= data.pages)
                move(Number(jump));
            }}
          >
            <button
              type="button"
              className={control}
              disabled={data.page <= 1}
              onClick={() => move(data.page - 1)}
            >
              {t("上一页", "Previous")}
            </button>
            <span aria-live="polite">
              {data.page} / {data.pages} · {data.total} {t("条", "orders")}
            </span>
            <button
              type="button"
              className={control}
              disabled={data.page >= data.pages}
              onClick={() => move(data.page + 1)}
            >
              {t("下一页", "Next")}
            </button>
            <input
              type="number"
              min={1}
              max={data.pages}
              step={1}
              value={jump}
              onChange={(event) => setJump(event.target.value)}
              className="w-16 rounded border bg-[var(--background)] p-1"
              aria-label={t("页码", "Page number")}
            />
            <button type="submit" className={control}>
              {t("跳转", "Go")}
            </button>
          </form>
        </>
      )}
    </div>
  );
}

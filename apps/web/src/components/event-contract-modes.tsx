"use client";

import type {
  SignalAlert,
  SignalDetail,
  SignalFeed,
} from "@alpha-radar/types/event-alerts";
import type { SimulatorState } from "@alpha-radar/types/event-simulator";
import { useEffect, useState, type ReactNode } from "react";
import { EventAlertSettings } from "@/components/event-alert-settings";
import { useEventAlerts } from "@/components/event-alert-provider";
import { EventSignalCard } from "@/components/event-signal-card";
import {
  activeAlerts,
  alertRequest,
  publicAlertApi,
  serverTime,
  type SignalClock,
} from "@/lib/event-alerts";
import type { Locale } from "@/lib/i18n/config";
import type { Messages } from "@/lib/i18n/messages";

type ShadowCopy = Messages["chart"]["eventContracts"]["shadow"];

function LiveSignals({
  locale,
  copy,
  requestedSignal,
  legacy,
}: {
  locale: Locale;
  copy: ShadowCopy;
  requestedSignal: string | null;
  legacy: boolean;
}) {
  const [signals, setSignals] = useState<SimulatorState["signals"]>([]);
  const [monitoring, setMonitoring] = useState(false);
  const [error, setError] = useState(false);
  const [feed, setFeed] = useState<SignalAlert[]>([]);
  const [archived, setArchived] = useState<SignalAlert | null | undefined>(
    undefined,
  );
  const [detailFailed, setDetailFailed] = useState(false);
  const [clock, setClock] = useState<SignalClock | null>(null);
  const [tick, setTick] = useState(0);
  const alerts = useEventAlerts();
  const zh = locale === "zh-CN";
  const t = (cn: string, en: string) => (zh ? cn : en);

  useEffect(() => {
    const abort = new AbortController();
    let pending = false;
    async function poll() {
      if (pending || document.visibilityState !== "visible") return;
      pending = true;
      try {
        const response = await fetch(publicAlertApi + "/monitor", {
          cache: "no-store",
          signal: abort.signal,
        });
        if (!response.ok) throw new Error("Signals unavailable");
        const state = (await response.json()) as Pick<
          SimulatorState,
          "signals"
        >;
        if (!abort.signal.aborted) {
          setSignals(state.signals);
          setMonitoring(
            state.signals.some(({ assessment }) => assessment.as_of !== null),
          );
          setError(false);
        }
      } catch {
        if (!abort.signal.aborted) {
          setMonitoring(false);
          setError(true);
        }
      } finally {
        pending = false;
      }
    }
    void poll();
    document.addEventListener("visibilitychange", poll);
    const timer = setInterval(() => void poll(), 5000);
    return () => {
      abort.abort();
      clearInterval(timer);
      document.removeEventListener("visibilitychange", poll);
    };
  }, []);

  useEffect(() => {
    if (!alerts.enabled) return;
    const abort = new AbortController();
    let pending = false;
    async function poll() {
      if (pending || document.visibilityState !== "visible") return;
      pending = true;
      const requestedAt = performance.now();
      try {
        const incoming = await alertRequest<SignalFeed>(
          "/live",
          { signal: abort.signal },
          publicAlertApi,
        );
        if (!abort.signal.aborted) {
          setClock({ serverAt: Date.parse(incoming.server_now), requestedAt });
          setFeed(incoming.signals);
          setTick(performance.now());
        }
      } catch {
        // Existing cards expire according to the last verified server clock.
      } finally {
        pending = false;
      }
    }
    void poll();
    const timer = setInterval(() => void poll(), 2000);
    const countdown = setInterval(() => setTick(performance.now()), 250);
    document.addEventListener("visibilitychange", poll);
    if (requestedSignal) {
      const detailAt = performance.now();
      void alertRequest<SignalDetail>(
        "/signals/" + requestedSignal,
        { signal: abort.signal },
        publicAlertApi,
      )
        .then((result) => {
          if (abort.signal.aborted) return;
          setArchived(result.signal);
          setClock(
            (current) =>
              current ?? {
                serverAt: Date.parse(result.server_now),
                requestedAt: detailAt,
              },
          );
          setTick(performance.now());
        })
        .catch(() => {
          if (!abort.signal.aborted) setDetailFailed(true);
        });
    }
    return () => {
      abort.abort();
      clearInterval(timer);
      clearInterval(countdown);
      document.removeEventListener("visibilitychange", poll);
    };
  }, [alerts.enabled, requestedSignal]);

  const now = clock ? serverTime(clock, tick) : 0;
  const active = clock
    ? activeAlerts(archived ? [...feed, archived] : feed, now)
    : [];
  const ordered = [...active].sort(
    (first, second) =>
      Number(second.signal_id === requestedSignal) -
      Number(first.signal_id === requestedSignal),
  );
  const selected = ordered.some((item) => item.signal_id === requestedSignal);
  useEffect(() => {
    if (selected && requestedSignal) {
      document
        .getElementById("signal-" + requestedSignal)
        ?.focus({ preventScroll: true });
    }
  }, [requestedSignal, selected]);

  return (
    <section className="space-y-3" data-event-mode="live">
      <h1 className="text-lg font-semibold">
        {t("事件合约 · 实时信号", "Event Contracts · Live signals")}
      </h1>
      <EventAlertSettings locale={locale} monitoring={monitoring} />
      {((legacy && !requestedSignal) || archived === null || detailFailed) && (
        <p role="status" className="rounded-md border p-3 text-sm">
          {legacy
            ? t(
                "旧半自动通知已归档。",
                "This legacy notification has been archived.",
              )
            : t("该信号记录暂不可用。", "This signal record is unavailable.")}
        </p>
      )}
      {ordered.length > 0 ? (
        <div className="grid gap-2 sm:grid-cols-2">
          {ordered.map((signal) => (
            <EventSignalCard
              key={signal.signal_id}
              signal={signal}
              now={now}
              locale={locale}
            >
              <button
                type="button"
                className="min-h-11 rounded border px-4 text-sm disabled:opacity-60"
                disabled={alerts.acknowledged.has(signal.signal_id)}
                onClick={() => alerts.acknowledge(signal.signal_id)}
              >
                {alerts.acknowledged.has(signal.signal_id)
                  ? t("已知晓", "Acknowledged")
                  : t("我已知晓", "Acknowledge")}
              </button>
            </EventSignalCard>
          ))}
        </div>
      ) : (
        <div className="rounded-lg border bg-[var(--panel)] px-4 py-7">
          <p role="status" className="text-sm text-[var(--muted)]">
            {error
              ? t("策略监控暂不可用", "Monitoring unavailable")
              : monitoring
                ? t("策略监控中", "Monitoring strategy")
                : t("正在连接策略监控", "Connecting to monitoring")}
          </p>
          <p className="mt-1 text-2xl font-bold">
            {t("等待信号", "Waiting for a signal")}
          </p>
        </div>
      )}
      {archived && !selected && clock && (
        <EventSignalCard signal={archived} now={now} locale={locale} />
      )}
      <div className="grid grid-cols-2 gap-2 lg:grid-cols-4">
        {signals.map(({ symbol, horizon_minutes: horizon, assessment }) => (
          <article className="rounded-md border p-3" key={symbol + horizon}>
            <h2 className="text-sm font-semibold">
              {symbol} · {horizon}m
            </h2>
            <div className="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1">
              <p className="text-sm">
                {assessment.state === "WAIT"
                  ? t("等待信号", "Waiting for a signal")
                  : assessment.state.replaceAll("_", " ")}
              </p>
              <p className="text-xs whitespace-nowrap text-[var(--muted)]">
                {copy.evidenceScore}{" "}
                <span className="font-semibold text-[var(--foreground)] tabular-nums">
                  {error || assessment.score === null
                    ? "—"
                    : `${assessment.score}/100`}
                </span>
              </p>
            </div>
            <details className="mt-1 text-xs text-[var(--muted)]">
              <summary className="cursor-pointer">
                {t("策略证据", "Strategy evidence")}
              </summary>
              <p>
                {Object.entries(copy.reasons).find(
                  ([key]) => key === assessment.reason,
                )?.[1] ?? copy.reasons.warming_up}
              </p>
              {Object.keys(assessment.evidence).length > 0 && (
                <ul className="mt-1 space-y-0.5">
                  {Object.entries(assessment.evidence).map(([key, value]) => (
                    <li key={key}>
                      {Object.entries(copy.evidence).find(
                        ([name]) => name === key,
                      )?.[1] ?? key}{" "}
                      {value ? "✓" : "—"}
                    </li>
                  ))}
                </ul>
              )}
            </details>
          </article>
        ))}
      </div>
      <p className="text-xs text-[var(--muted)]">
        {t(
          "Event Signal V1 · 研究提醒。请自行在交易平台核对条件并操作。",
          "Event Signal V1 · Research alerts. Verify terms and place any order yourself.",
        )}
      </p>
    </section>
  );
}

export function EventContractModes({
  locale,
  copy,
  children,
  requestedSignal,
  legacy,
  openPaper,
}: {
  locale: Locale;
  copy: ShadowCopy;
  children: ReactNode;
  requestedSignal: string | null;
  legacy: boolean;
  openPaper: boolean;
}) {
  const [mode, setMode] = useState<"live" | "paper">(
    openPaper ? "paper" : "live",
  );
  const zh = locale === "zh-CN";
  const tabs = [
    ["live", zh ? "实时信号" : "Live signals"],
    ["paper", zh ? "模拟下注" : "Paper"],
  ] as const;
  return (
    <>
      <nav
        aria-label={zh ? "事件合约模式" : "Event Contract modes"}
        className="mb-3 flex gap-2"
      >
        {tabs.map(([key, label]) => (
          <button
            key={key}
            type="button"
            aria-pressed={mode === key}
            onClick={() => setMode(key)}
            className="min-h-11 rounded-md border px-4 text-sm aria-pressed:border-emerald-400 aria-pressed:text-emerald-300"
          >
            {label}
          </button>
        ))}
      </nav>
      {mode === "paper" ? (
        children
      ) : (
        <LiveSignals
          locale={locale}
          copy={copy}
          requestedSignal={requestedSignal}
          legacy={legacy}
        />
      )}
    </>
  );
}

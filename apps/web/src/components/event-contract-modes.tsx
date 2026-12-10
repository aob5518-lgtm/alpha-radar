"use client";

import type {
  SignalAlert,
  SignalDetail,
  SignalFeed,
  SignalMonitor,
} from "@alpha-radar/types/event-alerts";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { EventAlertSettings } from "@/components/event-alert-settings";
import { useEventAlerts } from "@/components/event-alert-provider";
import { EventSignalCard } from "@/components/event-signal-card";
import { ShockActivity } from "@/components/shock-board";
import {
  availableWarnings,
  SignalMonitorCards,
  WarningBanner,
} from "@/components/event-warning-cards";
import {
  activeAlerts,
  alertRequest,
  publicAlertApi,
  serverTime,
  type SignalClock,
} from "@/lib/event-alerts";
import type { Locale } from "@/lib/i18n/config";
import { getMessages, type Messages } from "@/lib/i18n/messages";

type ShadowCopy = Messages["eventContracts"]["shadow"];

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
  const [monitor, setMonitor] = useState<{
    signals: SignalMonitor["signals"];
    shock: SignalMonitor["shock"];
    clock: SignalClock;
  } | null>(null);
  const [monitoring, setMonitoring] = useState(false);
  const [error, setError] = useState(false);
  const [feed, setFeed] = useState<SignalFeed | null>(null);
  const [archived, setArchived] = useState<SignalAlert | null | undefined>(
    undefined,
  );
  const [detailFailed, setDetailFailed] = useState(false);
  const [clock, setClock] = useState<SignalClock | null>(null);
  const [tick, setTick] = useState(0);
  const alerts = useEventAlerts();
  const { prepare, stopPreparation, audioReady } = alerts;
  const zh = locale === "zh-CN";
  const t = (cn: string, en: string) => (zh ? cn : en);

  useEffect(() => {
    const abort = new AbortController();
    let pending = false;
    async function poll() {
      if (pending || document.visibilityState !== "visible") return;
      pending = true;
      try {
        const requestedAt = performance.now();
        const state = await alertRequest<SignalMonitor>(
          "/monitor",
          { signal: abort.signal },
          publicAlertApi,
        );
        const serverAt = Date.parse(state.server_now);
        if (!Number.isFinite(serverAt))
          throw new Error("Monitoring time unavailable");
        if (!abort.signal.aborted) {
          setMonitor({
            signals: state.signals,
            shock: state.shock,
            clock: { serverAt, requestedAt },
          });
          setTick(performance.now());
          setMonitoring(
            state.shock
              ? Boolean(state.shock.scan_at)
              : state.signals.some(
                  ({ assessment }) => assessment.as_of !== null,
                ),
          );
          setError(false);
        }
      } catch {
        if (!abort.signal.aborted) {
          setMonitoring(false);
          setMonitor(null);
          setError(true);
        }
      } finally {
        pending = false;
      }
    }
    void poll();
    document.addEventListener("visibilitychange", poll);
    const timer = setInterval(() => void poll(), 5000);
    const countdown = setInterval(() => setTick(performance.now()), 250);
    return () => {
      abort.abort();
      clearInterval(timer);
      clearInterval(countdown);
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
          setFeed(incoming);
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
      document.removeEventListener("visibilitychange", poll);
    };
  }, [alerts.enabled, requestedSignal]);

  const now = clock ? serverTime(clock, tick) : 0;
  const monitorNow = monitor ? serverTime(monitor.clock, tick) : 0;
  const latestSignals = feed?.signals ?? [];
  const active = clock
    ? activeAlerts(archived ? [...latestSignals, archived] : latestSignals, now)
    : [];
  const riskLabels = {
    normal: t("正常模拟", "Normal paper mode"),
    draining: t("等待已有正常单结算", "Waiting for existing paper orders"),
    shadow: t("影子验证", "Shadow verification"),
    paused: t("手动暂停", "Manually paused"),
    unavailable: t("暂不可用", "Unavailable"),
  };
  const ordered = [...active].sort(
    (first, second) =>
      Number(second.signal_id === requestedSignal) -
      Number(first.signal_id === requestedSignal),
  );
  const selected = ordered.some((item) => item.signal_id === requestedSignal);
  const currentWarnings = availableWarnings(
    monitor?.signals ?? [],
    monitorNow,
  ).filter(
    (warning) =>
      !ordered.some(
        (signal) =>
          signal.symbol === warning.symbol &&
          signal.horizon_minutes === warning.horizon_minutes,
      ),
  );
  const preparing = useMemo(
    () =>
      monitor?.shock?.warnings ??
      (monitor
        ? availableWarnings(monitor.signals, monitor.clock.serverAt)
        : []),
    [monitor],
  );
  const hasConfirmed = ordered.length > 0;
  const hasWarning =
    currentWarnings.length > 0 ||
    Boolean(
      monitor?.shock?.warnings.some(
        (w) => Date.parse(w.expires_at) > monitorNow,
      ),
    );
  useEffect(() => {
    if (!monitor || hasConfirmed || !hasWarning) stopPreparation();
    else if (audioReady) prepare(preparing, monitor.clock);
    return stopPreparation;
  }, [
    monitor,
    hasConfirmed,
    hasWarning,
    preparing,
    audioReady,
    prepare,
    stopPreparation,
  ]);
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
          {ordered.map((signal) => {
            const decision = feed?.simulator_decisions?.[signal.signal_id];
            return (
              <EventSignalCard
                key={signal.signal_id}
                signal={signal}
                now={now}
                locale={locale}
              >
                {feed?.simulator_recovery && (
                  <p className="text-xs text-[var(--muted)]">
                    {t("模拟风控", "Paper risk")} ·{" "}
                    {riskLabels[feed.simulator_recovery]}
                    {feed.simulator_recovery !== "unavailable" &&
                      ` · ${
                        decision
                          ? getMessages(locale).eventSimulator.decisions[
                              decision
                            ]
                          : t("尚无参与记录", "No participation decision yet")
                      }`}
                  </p>
                )}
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
            );
          })}
        </div>
      ) : currentWarnings.length === 0 && !monitor?.shock ? (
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
      ) : null}
      {currentWarnings.length > 0 && (
        <div className="grid gap-2 sm:grid-cols-2">
          {currentWarnings.map((warning) => (
            <WarningBanner
              key={warning.id}
              warning={warning}
              locale={locale}
              copy={copy}
            />
          ))}
        </div>
      )}
      {monitor?.shock ? (
        <ShockActivity board={monitor.shock} locale={locale} />
      ) : (
        <SignalMonitorCards
          signals={monitor?.signals ?? []}
          now={monitorNow}
          locale={locale}
          copy={copy}
        />
      )}
      {archived && !selected && clock && (
        <EventSignalCard signal={archived} now={now} locale={locale} />
      )}
      {!monitor?.shock && (
        <p className="text-xs text-[var(--muted)]">
          {t(
            "Event Signal V1 · 证据评分不代表胜率。请自行核对合约条件。",
            "Event Signal V1 · Evidence scores do not represent win probability. Verify contract terms independently.",
          )}
        </p>
      )}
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

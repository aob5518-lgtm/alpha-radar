"use client";

import type {
  EarlyWarning,
  SignalAlert,
  SignalFeed,
} from "@alpha-radar/types/event-alerts";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { claimAlert } from "../../public/event-alert-dedup.js";
import { EventSignalCard } from "@/components/event-signal-card";
import { playAlertAudio, vibrationPattern } from "@/lib/event-alert-attention";
import {
  activeAlerts,
  alertRequest,
  defaultPreferences,
  readPreferences,
  serverTime,
  signalHref,
  validAlertId,
  type Preferences,
  type SignalClock,
} from "@/lib/event-alerts";
import { operatorSession } from "@/lib/event-operator-session";
import type { Locale } from "@/lib/i18n/config";

const preferenceKey = "alpha-radar-alert-preferences";
const testId = "test";

type AlertContextValue = {
  enabled: boolean;
  authenticated: boolean;
  checkingSession: boolean;
  sessionError: boolean;
  logout: () => Promise<boolean>;
  preferences: Preferences;
  update: (value: Preferences) => void;
  audioReady: boolean;
  unlockAudio: () => Promise<boolean>;
  prepare: (
    warnings: Pick<EarlyWarning, "id" | "expires_at" | "dedup_until">[],
    clock: SignalClock,
  ) => void;
  stopPreparation: () => void;
  test: () => Promise<void>;
  stop: () => void;
  acknowledge: (id: string) => void;
  acknowledged: ReadonlySet<string>;
};

const AlertContext = createContext<AlertContextValue | null>(null);
export function useEventAlerts() {
  const context = useContext(AlertContext);
  if (!context) throw new Error("Missing alert provider");
  return context;
}

export function vibrate() {
  return (
    typeof navigator.vibrate === "function" &&
    navigator.vibrate(vibrationPattern)
  );
}

type Attention = {
  ids: Set<string>;
  stopAudio: (() => void) | null;
  timer: ReturnType<typeof setTimeout>;
  stopAt: number;
};

export function EventAlertProvider({
  enabled,
  locale,
  children,
}: {
  enabled: boolean;
  locale: Locale;
  children: ReactNode;
}) {
  const [session, setSession] = useState<
    "checking" | "locked" | "authenticated" | "unavailable"
  >(enabled ? "checking" : "locked");
  const pendingPairing = useRef<Promise<boolean> | null>(null);
  const authenticated = session === "authenticated";
  const [preferences, setPreferences] = useState(defaultPreferences);
  const [notices, setNotices] = useState<SignalAlert[]>([]);
  const [acknowledged, setAcknowledged] = useState<ReadonlySet<string>>(
    () => new Set(),
  );
  const [testEndsAt, setTestEndsAt] = useState(0);
  const [tick, setTick] = useState(0);
  const [audioReady, setAudioReady] = useState(false);
  const audio = useRef<AudioContext | null>(null);
  const attention = useRef<Attention | null>(null);
  const preparation = useRef<(() => void) | null>(null);
  const preparationVersion = useRef(0);
  const clock = useRef<SignalClock>({ serverAt: 0, requestedAt: 0 });
  const seenInMemory = useRef(new Map<string, number>());
  const router = useRouter();
  const t = (zh: string, en: string) => (locale === "zh-CN" ? zh : en);

  const stopPreparation = useCallback(() => {
    preparationVersion.current++;
    preparation.current?.();
    preparation.current = null;
  }, []);

  const stop = useCallback(() => {
    stopPreparation();
    const current = attention.current;
    if (!current) return;
    attention.current = null;
    clearTimeout(current.timer);
    current.stopAudio?.();
    navigator.vibrate?.(0);
  }, [stopPreparation]);

  const lock = useCallback(() => {
    stop();
    setSession("locked");
    setNotices([]);
  }, [stop]);

  useEffect(() => {
    if (!enabled) return;
    const abort = new AbortController();
    let revision = 0;
    async function checkSession() {
      const current = ++revision;
      const url = new URL(window.location.href);
      const code = new URLSearchParams(url.hash.slice(1)).get("pair");
      if (url.pathname === "/event-contracts" && code !== null) {
        url.hash = "";
        window.history.replaceState(window.history.state, "", url);
        setSession("checking");
        pendingPairing.current = /^[A-Za-z0-9_-]{43}$/.test(code)
          ? operatorSession("POST", code)
          : Promise.resolve(false);
      }
      const pairing = pendingPairing.current;
      try {
        const paired = pairing ? await pairing : false;
        const valid = await operatorSession("GET", undefined, abort.signal);
        if (!abort.signal.aborted && current === revision) {
          setSession(
            valid
              ? "authenticated"
              : pairing || paired
                ? "unavailable"
                : "locked",
          );
        }
      } catch {
        if (!abort.signal.aborted && current === revision)
          setSession("unavailable");
      } finally {
        if (!abort.signal.aborted && current === revision)
          pendingPairing.current = null;
      }
    }
    void checkSession();
    window.addEventListener("hashchange", checkSession);
    window.addEventListener("focus", checkSession);
    return () => {
      window.removeEventListener("hashchange", checkSession);
      window.removeEventListener("focus", checkSession);
      abort.abort();
    };
  }, [enabled]);

  async function logout() {
    const revoked = await operatorSession("DELETE");
    if (revoked) lock();
    return revoked;
  }

  function update(value: Preferences) {
    if (!value.earlySound) stopPreparation();
    if (
      (preferences.sound && !value.sound) ||
      (preferences.vibration && !value.vibration) ||
      (preferences.popup && !value.popup) ||
      value.volume === 0
    )
      stop();
    if (!value.popup) setNotices([]);
    setPreferences(value);
    try {
      localStorage.setItem(preferenceKey, JSON.stringify(value));
    } catch {
      // Browser storage is optional.
    }
  }

  async function unlockAudio() {
    try {
      audio.current ??= new AudioContext();
      const context = audio.current;
      context.onstatechange = () => setAudioReady(context.state === "running");
      await Promise.race([
        context.resume(),
        new Promise((resolve) => setTimeout(resolve, 600)),
      ]);
      setAudioReady(context.state === "running");
      return context.state === "running";
    } catch {
      setAudioReady(false);
      return false;
    }
  }

  const startAttention = useCallback(
    (ids: string[], availableMs: number) => {
      if (availableMs <= 0 || !ids.length) return;
      stopPreparation();
      if (attention.current) {
        for (const id of ids) attention.current.ids.add(id);
        const deadline = performance.now() + availableMs;
        if (deadline < attention.current.stopAt) {
          clearTimeout(attention.current.timer);
          attention.current.timer = setTimeout(stop, availableMs);
          attention.current.stopAt = deadline;
        }
        return;
      }
      const duration = Math.min(availableMs, preferences.duration * 1000);
      const stopAudio =
        preferences.sound && audio.current
          ? playAlertAudio(audio.current, preferences.volume, duration / 1000)
          : null;
      const vibrating = preferences.vibration && vibrate();
      if (!stopAudio && !vibrating) return;
      const stopAfter = vibrating
        ? Math.max(duration, Math.min(availableMs, 3550))
        : duration;
      const timer = setTimeout(stop, stopAfter);
      attention.current = {
        ids: new Set(ids),
        stopAudio,
        timer,
        stopAt: performance.now() + stopAfter,
      };
    },
    [preferences, stop, stopPreparation],
  );

  const prepare = useCallback(
    (
      warnings: Pick<EarlyWarning, "id" | "expires_at" | "dedup_until">[],
      monitorClock: SignalClock,
    ) => {
      const context = audio.current;
      if (
        !authenticated ||
        !preferences.earlySound ||
        !preferences.volume ||
        attention.current ||
        context?.state !== "running" ||
        document.visibilityState !== "visible"
      )
        return;
      const version = preparationVersion.current;
      const remaining = (until: string) =>
        Date.parse(until) - serverTime(monitorClock, performance.now());
      void Promise.all(
        warnings.map(async (item) => {
          if (remaining(item.expires_at) <= 0) return null;
          const claimed = await claimAlert(
            "early:" + item.id,
            Date.now() + remaining(item.dedup_until),
          ).catch(() => false);
          return claimed ? item : null;
        }),
      ).then((fresh) => {
        if (
          version !== preparationVersion.current ||
          attention.current ||
          document.visibilityState !== "visible"
        )
          return;
        const duration = Math.max(
          0,
          ...fresh.map((item) =>
            item ? remaining(item.expires_at) / 1000 : 0,
          ),
        );
        if (duration <= 0) return;
        preparation.current?.();
        preparation.current = playAlertAudio(
          context,
          preferences.volume * 0.35,
          Math.min(1, duration),
        );
      });
    },
    [authenticated, preferences.earlySound, preferences.volume],
  );

  async function test() {
    const end = performance.now() + 10_000;
    setTick(performance.now());
    setTestEndsAt(end);
    if (preferences.sound) await unlockAudio();
    stop();
    startAttention([testId], end - performance.now());
  }

  function acknowledge(id: string) {
    if (attention.current?.ids.has(id)) stop();
    if (id === testId) {
      setTestEndsAt(0);
      return;
    }
    setNotices((items) => items.filter((item) => item.signal_id !== id));
    setAcknowledged((ids) => new Set([...ids, id]));
  }

  useEffect(() => {
    if (!enabled) return;
    function load() {
      try {
        setPreferences(
          readPreferences(
            JSON.parse(localStorage.getItem(preferenceKey) ?? "{}") ?? {},
          ),
        );
      } catch {
        setPreferences(defaultPreferences);
      }
    }
    function sync(event: StorageEvent) {
      if (event.key === preferenceKey) {
        stop();
        load();
      }
    }
    function navigate(event: MessageEvent) {
      if (event.data?.type !== "event-alert-open") return;
      const { signal, intent } = event.data;
      router.push(
        validAlertId(signal)
          ? signalHref(signal)
          : validAlertId(intent)
            ? "/event-contracts?intent=" + intent
            : "/event-contracts",
      );
      event.ports[0]?.postMessage(true);
    }
    load();
    window.addEventListener("storage", sync);
    navigator.serviceWorker?.addEventListener("message", navigate);
    void navigator.serviceWorker
      ?.getRegistration()
      .then((registration) => registration?.update())
      .catch(() => undefined);
    return () => {
      stop();
      window.removeEventListener("storage", sync);
      navigator.serviceWorker?.removeEventListener("message", navigate);
    };
  }, [enabled, router, stop]);

  const timing = notices.length > 0 || testEndsAt > 0;
  useEffect(() => {
    if (!timing) return;
    const timer = setInterval(() => setTick(performance.now()), 200);
    return () => clearInterval(timer);
  }, [timing]);

  useEffect(() => {
    if (
      !enabled ||
      !authenticated ||
      (!preferences.popup && !preferences.sound && !preferences.vibration)
    )
      return;
    const controller = new AbortController();
    let polling = false;
    async function poll() {
      if (polling || document.visibilityState !== "visible") return;
      polling = true;
      try {
        const requestedAt = performance.now();
        const response = await alertRequest<SignalFeed>("", {
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        const serverAt = Date.parse(response.server_now);
        if (!Number.isFinite(serverAt)) return;
        clock.current = { serverAt, requestedAt };
        const current = serverTime(clock.current, performance.now());
        const candidates = activeAlerts(response.signals, current);
        const live = new Set(candidates.map((item) => item.signal_id));
        setNotices((items) => items.filter((item) => live.has(item.signal_id)));
        if (
          attention.current &&
          !attention.current.ids.has(testId) &&
          [...attention.current.ids].some((id) => !live.has(id))
        )
          stop();
        const dismissed = acknowledged;
        const queue: SignalAlert[] = [];
        const audible: SignalAlert[] = [];
        for (const item of candidates) {
          if (dismissed.has(item.signal_id)) continue;
          const until = Date.parse(item.expires_at);
          const claim = async (id: string) => {
            const localExpiry =
              Date.now() +
              Math.max(0, until - serverTime(clock.current, performance.now()));
            return claimAlert(id, localExpiry).catch(() => {
              const key = "alpha-radar-alert-seen:" + id;
              try {
                const saved = JSON.parse(
                  sessionStorage.getItem("alpha-radar-alert-seen") ?? "{}",
                ) as Record<string, number>;
                for (const [entry, expiry] of Object.entries(saved))
                  if (expiry <= Date.now()) delete saved[entry];
                if (saved[key]) return false;
                saved[key] = localExpiry;
                sessionStorage.setItem(
                  "alpha-radar-alert-seen",
                  JSON.stringify(saved),
                );
                return true;
              } catch {
                const seen = seenInMemory.current;
                for (const [entry, expiry] of seen)
                  if (expiry <= Date.now()) seen.delete(entry);
                if (seen.has(key)) return false;
                seen.set(key, localExpiry);
                return true;
              }
            });
          };
          const wantsAttention =
            (preferences.sound && audio.current?.state === "running") ||
            (preferences.vibration && typeof navigator.vibrate === "function");
          if (preferences.popup && (await claim(item.signal_id + ":popup")))
            queue.push(item);
          if (wantsAttention && (await claim(item.signal_id)))
            audible.push(item);
        }
        if (controller.signal.aborted || document.visibilityState !== "visible")
          return;
        const now = serverTime(clock.current, performance.now());
        const show = activeAlerts(queue, now);
        if (show.length) {
          setTick(performance.now());
          setNotices((items) => activeAlerts([...items, ...show], now));
        }
        const stillAudible = activeAlerts(audible, now);
        if (stillAudible.length) {
          const remaining = Math.min(
            ...stillAudible.map((item) => Date.parse(item.expires_at) - now),
          );
          startAttention(
            stillAudible.map((item) => item.signal_id),
            remaining,
          );
        }
      } catch (error) {
        if (
          !controller.signal.aborted &&
          error instanceof Error &&
          error.message === "401"
        )
          lock();
      } finally {
        polling = false;
      }
    }
    const refresh = setInterval(() => void poll(), 2000);
    document.addEventListener("visibilitychange", poll);
    void poll();
    return () => {
      controller.abort();
      clearInterval(refresh);
      document.removeEventListener("visibilitychange", poll);
    };
  }, [
    enabled,
    authenticated,
    preferences,
    acknowledged,
    lock,
    startAttention,
    stop,
  ]);

  const now = serverTime(clock.current, tick);
  const available = activeAlerts(notices, now);
  const isTest = testEndsAt > tick;
  useEffect(() => {
    if (testEndsAt && !isTest) {
      if (attention.current?.ids.has(testId)) stop();
      setTestEndsAt(0);
    }
    const activeIds = new Set(
      activeAlerts(notices, now).map((item) => item.signal_id),
    );
    const expired = notices.filter((item) => !activeIds.has(item.signal_id));
    if (expired.some((item) => attention.current?.ids.has(item.signal_id)))
      stop();
    if (expired.length) setNotices((items) => activeAlerts(items, now));
  }, [isTest, testEndsAt, now, notices, stop]);

  const button = "min-h-11 rounded border px-3 py-2 text-sm";
  return (
    <AlertContext.Provider
      value={{
        enabled,
        authenticated,
        checkingSession: session === "checking",
        sessionError: session === "unavailable",
        logout,
        preferences,
        update,
        audioReady,
        unlockAudio,
        prepare,
        stopPreparation,
        test,
        stop,
        acknowledge,
        acknowledged,
      }}
    >
      {children}
      {enabled && (isTest || (preferences.popup && available.length > 0)) && (
        <aside
          aria-label={t("信号提醒", "Signal alerts")}
          className="fixed top-1/2 left-1/2 z-50 max-h-[85dvh] w-[min(30rem,calc(100%-1.5rem))] -translate-x-1/2 -translate-y-1/2 space-y-2 overflow-auto rounded-xl border bg-[var(--panel)] p-2 shadow-2xl"
        >
          {isTest && (
            <div className="rounded border p-3">
              <p role="status" className="font-semibold">
                {t(
                  "测试提醒 · 非真实策略信号",
                  "Test alert · No strategy signal",
                )}
              </p>
              <button
                type="button"
                className={button}
                onClick={() => acknowledge(testId)}
              >
                {t("我已知晓", "Acknowledge")}
              </button>
            </div>
          )}
          {preferences.popup &&
            available.map((signal) => (
              <EventSignalCard
                key={signal.signal_id}
                signal={signal}
                now={now}
                locale={locale}
                popup
              >
                <button
                  type="button"
                  className={button}
                  onClick={() => acknowledge(signal.signal_id)}
                >
                  {t("我已知晓", "Acknowledge")}
                </button>
                <Link
                  prefetch={false}
                  href={signalHref(signal.signal_id)}
                  onClick={() => acknowledge(signal.signal_id)}
                  className={button}
                >
                  {t("查看实时信号", "View live signal")}
                </Link>
              </EventSignalCard>
            ))}
        </aside>
      )}
    </AlertContext.Provider>
  );
}

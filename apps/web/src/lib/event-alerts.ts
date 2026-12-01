import type { SignalAlert } from "@alpha-radar/types/event-alerts";
import { alertWebApi } from "./event-operator-session.ts";

export const alertApi = alertWebApi + "/alerts";
export const publicAlertApi = "/api/v1/event-alerts";

export function validAlertId(value: unknown): value is string {
  return (
    typeof value === "string" &&
    /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(value)
  );
}

export function signalHref(id: string) {
  return validAlertId(id)
    ? "/event-contracts?signal=" + id
    : "/event-contracts";
}

export function activeAlerts(items: SignalAlert[], now: number) {
  const seen = new Set<string>();
  return items.filter((item) => {
    if (seen.has(item.signal_id) || Date.parse(item.expires_at) <= now)
      return false;
    seen.add(item.signal_id);
    return true;
  });
}

// Keep the clock monotonic after synchronization. Charging the full round
// trip against the window is conservative and cannot extend a signal.
export type SignalClock = { serverAt: number; requestedAt: number };
export const serverTime = (clock: SignalClock, tick: number) =>
  clock.serverAt + Math.max(0, tick - clock.requestedAt);

export function remaining(item: SignalAlert, now: number) {
  const seconds = Math.max(
    0,
    Math.ceil((Date.parse(item.expires_at) - now) / 1000),
  );
  return [Math.floor(seconds / 60), seconds % 60]
    .map((part) => String(part).padStart(2, "0"))
    .join(":");
}

export const soundDurations = [3, 6, 10] as const;
export type Preferences = {
  popup: boolean;
  sound: boolean;
  earlySound: boolean;
  vibration: boolean;
  volume: number;
  duration: (typeof soundDurations)[number];
};
export const defaultPreferences: Preferences = {
  popup: true,
  sound: false,
  earlySound: true,
  vibration: false,
  volume: 85,
  duration: 6,
};

export function readPreferences(saved: Partial<Preferences>): Preferences {
  return {
    popup: saved.popup !== false,
    sound: saved.sound === true,
    earlySound: saved.earlySound !== false,
    vibration: saved.vibration === true,
    volume:
      typeof saved.volume === "number" && Number.isFinite(saved.volume)
        ? Math.max(0, Math.min(100, Math.round(saved.volume)))
        : defaultPreferences.volume,
    duration:
      saved.duration === 3 || saved.duration === 10 ? saved.duration : 6,
  };
}

export async function alertRequest<T>(
  path: string,
  init: RequestInit = {},
  base = alertApi,
): Promise<T> {
  const response = await fetch(base + path, {
    ...init,
    cache: "no-store",
    headers: {
      "content-type": "application/json",
    },
  });
  if (!response.ok) throw new Error(String(response.status));
  return (response.status === 204 ? undefined : await response.json()) as T;
}

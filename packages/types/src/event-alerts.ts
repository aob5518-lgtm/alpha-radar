import type { EventContractHorizon, EventSignalShadow } from "./event-contracts";
import type { PaperHorizon, SimulatorDecision } from "./event-simulator";

export type SignalAlert = {
  version?: string;
  entry_rule?: string | null;
  route?: "paper" | "shadow" | null;
  signal_id: string;
  symbol: string;
  horizon_minutes: number;
  direction: string;
  score: number;
  generated_at: string;
  expires_at: string;
};

export type SignalFeed = {
  server_now: string;
  signals: SignalAlert[];
  simulator_recovery?: "normal" | "draining" | "shadow" | "paused" | "unavailable" | null;
  simulator_decisions?: Record<string, SimulatorDecision>;
};
export type SignalDetail = { server_now: string; signal: SignalAlert | null };

export type AlertHistory = SignalAlert & {
  expired: boolean;
  push_status: "none" | "queued" | "accepted" | "failed" | "expired" | "cancelled";
};

export type PushDevice = {
  id: string;
  label: string;
  detailed: boolean;
  early_warning: boolean;
  enabled: boolean;
  last_success_at: string | null;
};

export type AlertConfiguration = { vapid_public_key: string | null };


export type EarlyWarning = {
  id: string;
  market_instrument_id: string;
  symbol: string;
  horizon_minutes: EventContractHorizon;
  direction: "higher" | "lower";
  score: number;
  reason: string;
  as_of: string;
  episode_at: string;
  expires_at: string;
  dedup_until: string;
};

export type ConfirmedMonitorSignal = Pick<SignalAlert, "signal_id" | "symbol" | "score" | "expires_at"> & {
  horizon_minutes: PaperHorizon;
  direction: EarlyWarning["direction"];
  confirmed_at: string;
};

export type MonitorSignal = {
  symbol: string;
  horizon_minutes: PaperHorizon;
  assessment: EventSignalShadow["assessment"];
  state: "WAITING" | "DEVELOPING" | "WATCH" | "BLOCKED";
  reason: string;
  potential_direction: "higher" | "lower" | null;
  score_expires_at: string | null;
  state_expires_at: string | null;
  ordinary: boolean;
  warning: EarlyWarning | null;
  confirmed: ConfirmedMonitorSignal | null;
};

export type VolumeNotice = Pick<EarlyWarning, "id" | "expires_at" | "dedup_until"> & {symbol: string; period: number; horizon: number};
export type ShockBoard = {
  version: string;
  scan_at: string | null;
  slots: {symbol: string; period: number; horizon: number; bucket: number; multiple: number; rsi: number; reason: string; strategy?: string; environment?: string | null}[];
  recent: {id: string; symbol: string; horizon: number; at: string; bucket: number; direction: string; status: string; route: string; multiple: number; rsi: number; strategy?: string}[];
  warnings: VolumeNotice[];
  strategies?: {strategy: string; horizon: number; total: number; win: number; loss: number; pending: number; void: number; net_pnl: string; win_rate: string | null}[];
};
export type SignalMonitor = { server_now: string; signals: MonitorSignal[]; shock?: ShockBoard | null };

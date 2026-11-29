export type SignalAlert = {
  signal_id: string;
  symbol: string;
  horizon_minutes: number;
  direction: string;
  score: number;
  generated_at: string;
  expires_at: string;
};

export type SignalFeed = { server_now: string; signals: SignalAlert[] };
export type SignalDetail = { server_now: string; signal: SignalAlert | null };

export type AlertHistory = SignalAlert & {
  expired: boolean;
  push_status: "none" | "queued" | "accepted" | "failed" | "expired" | "cancelled";
};

export type PushDevice = {
  id: string;
  label: string;
  detailed: boolean;
  enabled: boolean;
  last_success_at: string | null;
};

export type AlertConfiguration = { vapid_public_key: string | null };

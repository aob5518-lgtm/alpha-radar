import type { ShadowTotals, SimulationSettings } from "./event-simulator";

type PostRecovery = {
  samples: number;
  wins: number;
  losses: number;
  voids: number;
  pending: number;
  net_pnl: string | null;
};

export type ReviewPeriod = "daily" | "weekly" | "monthly";

export interface PaperReview {
  period: ReviewPeriod;
  date: string;
  previous_date: string;
  next_date: string;
  end: string;
  closed: boolean;
  configured: boolean;
  attempt: number;
  state: "absent" | "running" | "ready" | "failed";
  stats: {
    performance: ReviewPerformance;
    groups: ReviewGroup[];
    manual_shadow: ShadowTotals;
    automatic_shadow: ShadowTotals;
    horizon_shadow?: ShadowTotals;
  };
  report: {
    sections: Record<
      | "overall"
      | "comparisons"
      | "losses"
      | "risk_and_recovery"
      | "suggestions",
      string
    >;
    generated_at: string;
    statistics_cutoff: string;
    model: string;
    usage: { input_tokens: number; output_tokens: number } | null;
  } | null;
}
type Value = string | null;

export type ReviewGroup = {
  key: string;
  samples: number;
  wins: number;
  losses: number;
  win_rate: Value;
  net_pnl: Value;
  stake: Value;
  stake_return: Value;
  mean_pnl: Value;
  longest_loss: number | null;
  wilson_95: [string, string] | null;
};

export type ReviewPerformance = {
  opening: Value;
  closing: Value;
  net_pnl: Value;
  period_return: Value;
  opened: number;
  settled: number;
  voids: number;
  pending: number;
  valid: ReviewGroup;
  mean_win: Value;
  mean_loss: Value;
  profit_factor: Value;
  profit_factor_reason: "no_losses" | "no_samples" | null;
  max_drawdown: Value;
  drawdown_at: Value;
  carried_loss: number | null;
  cross_period_loss: number | null;
  loss_streak_at_end: number | null;
  fixed_payout: Value;
  breakeven: Value;
  observed_ev: Value;
};

type Latency = {
  samples: number;
  median_seconds: Value;
  p90_seconds: Value;
  max_seconds: Value;
};

export type CalendarRow = {
  start: string;
  end: string;
  settled: number;
  net_pnl: string;
  period_return: Value;
};

export type StrategyReview = {
  session: {
    id: string;
    started_at: string;
    stopped_at: Value;
    strategy_version: string;
    signal_version: string;
    settlement_version: string;
    settings: SimulationSettings;
    sources: string[];
  };
  period: ReviewPeriod;
  timezone: "Asia/Kuala_Lumpur";
  start: string;
  end: string;
  cutoff: string;
  signal_scope_until: string;
  observed_through: string;
  in_progress: boolean;
  date: string;
  previous_date: string;
  current_date: string;
  next_date: Value;
  performance: ReviewPerformance;
  equity: { at: string; bankroll: string }[];
  calendar: {
    daily: CalendarRow[];
    weekly: CalendarRow[];
    winning_days: number;
    losing_days: number;
    flat_days: number;
    no_settlement_days: number;
    active_win_share: Value;
  };
  groups: Record<string, ReviewGroup[]>;
  signal_quality: {
    total: number;
    resolved: number;
    wins: number;
    losses: number;
    pending: number;
    missing: number;
    win_rate: Value;
    accepted: number;
    skipped: number;
    unknown: number;
    acceptance: Value;
    paper_wins: number;
    paper_losses: number;
    paper_win_rate: Value;
    skip_reasons: Record<string, number>;
  };
  warnings: {
    first_recorded_at: Value;
    observed_through: string;
    count: number | null;
    converted: number | null;
    unconverted: number | null;
    observing: number | null;
    truncated: number | null;
    strong_without_recorded_warning: number | null;
    conversion_rate: Value;
    recorded_strong_coverage: Value;
    mean_lead_seconds: Value;
    lead: Latency;
    lead_buckets: Record<string, number> | null;
  };
  alerts: {
    queued: number;
    attempts: number | null;
    accepted: number;
    failed: number;
    expired: number;
    without_delivery_rows: number;
    to_queue: Latency;
    to_provider: Latency;
  };
  recovery?: {
    version: string;
    previous_version: string;
    activated_at: string;
    entered: number;
    recovered: number;
    ongoing: number;
    blocked_seconds: number;
    shadow: ShadowTotals;
    shadow_candidates_skipped: number;
    normal_orders_by_version: Record<string, number>;
    follow_up_observed_through: string;
    recoveries_without_orders: number;
    recoveries_with_fewer_than_three: number;
    first: PostRecovery;
    first_three: PostRecovery;
  } | null;
  comparison: {
    start: string;
    cutoff: string;
    same_elapsed: boolean;
    performance: ReviewPerformance;
  } | null;
  sample_level: "insufficient" | "initial" | "research" | "extended";
  fingerprint: string;
};

export type ReviewSummarySections = {
  overall: string;
  strengths: string;
  concerns: string;
  limitations: string;
  research: string;
};

export type ReviewSummary = {
  sections: ReviewSummarySections;
  generated_at: string;
  statistics_cutoff: string;
  observed_through: string;
  fingerprint: string;
  model: string;
};

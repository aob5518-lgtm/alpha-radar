import type { EventSignalShadow, EventSignalState } from "./event-contracts";

export type SimulatorMarket = "BTCUSDT" | "ETHUSDT";
export const paperHorizons = [10, 30, 60, 1440] as const;
export type PaperHorizon = (typeof paperHorizons)[number];
export type HorizonSettings = {
  horizons: PaperHorizon[];
  payout_10m: string;
  payout_30m: string;
  payout_60m: string;
  payout_1440m: string;
};
export type SimulatorDecision =
  | "opened"
  | "eligible"
  | "no_session"
  | "signal_unavailable"
  | "invalid_signal"
  | "signal_expired"
  | "signal_not_strong"
  | "score_below_threshold"
  | "existing_active_bet"
  | "daily_loss_limit"
  | "cooldown"
  | "market_disabled"
  | "horizon_disabled"
  | "simulation_paused"
  | "duplicate_signal"
  | "max_active_bets"
  | "insufficient_bankroll"
  | "recovery_draining"
  | "recovery_pending"
  | "shadow_opened"
  | "before_recovery"
  | "before_shadow"
  | "position_busy"
  | "before_position_closed";

export interface DoublingSettings {
  enabled: boolean;
  initial_stake: string;
  multiplier: string;
  max_doubles: number;
}

export interface MoneyManagementSettings {
  markets: SimulatorMarket[];
  stake_mode: "fixed" | "percentage";
  fixed_stake: string;
  stake_percent: string;
  max_daily_loss_percent: string;
  doubling: DoublingSettings;
}

export interface SimulationSettings {
  starting_bankroll: string;
  markets: SimulatorMarket[];
  horizons: PaperHorizon[];
  allow_regular_signals: boolean;
  minimum_score: number;
  stake_mode: "fixed" | "percentage";
  fixed_stake: string;
  stake_percent: string;
  payout_10m: string;
  payout_30m: string;
  payout_60m: string;
  payout_1440m: string;
  max_daily_loss_percent: string;
  max_consecutive_losses: number;
  cooldown_minutes: number;
  max_active_bets: number;
  doubling?: DoublingSettings;
}

export interface SimulatorSessionSummary {
  id: string;
  created_at: string;
  started_at: string;
  stopped_at: string | null;
  status: "running" | "paused" | "archived";
  cohort?: "strong" | "ordinary";
  manual_shadow_at?: string | null;
}

export type SimulatorAction = "pause" | "shadow" | "start";

export interface RecoverySettings {
  enabled: boolean;
  loss_limit: number;
  win_target: number;
}

export interface ProfitProtectionSettings {
  enabled: boolean;
  profit_percent: string;
  win_target: number;
}

export interface SimulatorSession extends SimulatorSessionSummary {
  strategy_version: string;
  signal_version: string;
  settlement_version: string;
  settings_snapshot: SimulationSettings;
  current_bankroll: string;
  doubling_step?: number;
  next_stake?: string | null;
  next_stake_block?: "insufficient_bankroll" | "daily_loss_limit" | null;
  available_bankroll: string;
  max_bankroll: string;
  max_drawdown: string;
  cooldown_until: string | null;
  daily_limit_reached: boolean;
  total_bets: number;
  settled_bets: number;
  active_bets: number;
  net_pnl: string;
}

export type SimulatorAssessment = EventSignalShadow["assessment"] & {
  regime: "ranging" | "weak_trend" | "strong_trend" | "reversal" | null;
};

export interface PaperBet {
  id: string;
  simulation_session_id: string;
  event_signal_id: string;
  market_instrument_id: string;
  symbol: SimulatorMarket;
  horizon_minutes: PaperHorizon;
  direction: "higher" | "lower";
  signal_state: EventSignalState;
  signal_score: number;
  signal_version: string;
  risk_version?: string;
  signal_generated_at: string;
  bet_created_at: string;
  reference_price: string;
  reference_source: string;
  expiry_at: string;
  virtual_stake: string;
  payout_multiplier: string;
  payout_source: "simulation_assumption";
  breakeven_probability: string;
  assessment: SimulatorAssessment;
  settings_snapshot: SimulationSettings;
  status: "active" | "win" | "loss" | "void";
  settled_at: string | null;
  settlement_price: string | null;
  settlement_source: string;
  gross_return: string | null;
  net_pnl: string | null;
  bankroll_before: string | null;
  bankroll_after: string | null;
}

export type ShadowOrder = {
  id: string;
  event_signal_id: string;
  market_instrument_id: string;
  symbol: string;
  horizon_minutes: number;
  direction: "higher" | "lower";
  score: number;
  reference_price: string;
  created_at: string;
  expiry_at: string;
  status: PaperBet["status"];
  hypothetical_stake: string;
  hypothetical_pnl: string | null;
  manual?: boolean;
};

export type ShadowTotals = {
  wins: number;
  losses: number;
  voids: number;
  pending: number;
  hypothetical_pnl: string;
};

export type Recovery = {
  version: string;
  state: "normal" | "draining" | "shadow" | "archived";
  loss_count: number;
  loss_limit: number;
  win_target: number;
  shadow_win_streak: number;
  triggered_at: string | null;
  trigger_reason: "loss_streak" | "legacy_cooldown" | null;
  recovered_at: string | null;
  recovery_count: number;
  totals: ShadowTotals;
  active_bet: ShadowOrder | null;
  history: ShadowOrder[];
};

export interface SimulatorPerformance {
  bets: number;
  wins: number;
  losses: number;
  voids: number;
  win_rate: string | null;
  net_pnl: string;
  return_percent: string;
  profit_factor: string | null;
  average_win: string | null;
  average_loss: string | null;
  current_losing_streak: number;
  max_losing_streak: number;
}

export interface SimulatorState {
  profit_protection_settings?: ProfitProtectionSettings | null;
  shock_board?: import("./event-alerts").ShockBoard | null;
  shock_enabled?: boolean;
  shock_mode?: "normal" | "protected_paper" | "recovery_shadow";
  shock_streak?: number;
  shock_day_pnl?: string | null;
  shock_scan_at?: string | null;
  unified_admission?: boolean;
  signal_classes?: Partial<
    Record<
      "ordinary" | "strong",
      Pick<
        SimulatorPerformance,
        "bets" | "wins" | "losses" | "win_rate" | "net_pnl"
      >
    >
  >;
  recovery?: Recovery | null;
  recovery_settings: RecoverySettings | null;
  last_tick_at: string | null;
  current_session_id: string | null;
  session: SimulatorSession | null;
  defaults: SimulationSettings;
  sessions: SimulatorSessionSummary[];
  next_session_cursor: string | null;
  signals: {
    symbol: SimulatorMarket;
    horizon_minutes: PaperHorizon;
    assessment: SimulatorAssessment;
    reference_price: string | null;
    eligibility: SimulatorDecision;
  }[];
  active_bets: PaperBet[];
  history: PaperBet[];
  next_cursor: string | null;
  performance: SimulatorPerformance;
  markets: Record<string, SimulatorPerformance>;
  score_buckets: Record<string, SimulatorPerformance>;
  directions: Record<string, SimulatorPerformance>;
  equity: { at: string; bankroll: string }[];
  decisions: {
    event_signal_id: string;
    reason: SimulatorDecision;
    decided_at: string;
    symbol: SimulatorMarket;
    horizon_minutes: PaperHorizon;
  }[];
}

export type HistoryFilter = "all" | "paper" | "shadow" | "ordinary" | "strong";

export interface HistoryOrder {
  id: string;
  kind: "paper" | "shadow";
  manual: boolean;
  horizon_shadow?: boolean;
  symbol: SimulatorMarket;
  horizon_minutes: PaperHorizon;
  direction: "higher" | "lower";
  score: number;
  created_at: string;
  settled_at: string | null;
  reference_price: string;
  settlement_price: string | null;
  settlement_source?: string;
  status: PaperBet["status"];
  stake: string;
  payout: string;
  pnl: string | null;
  bankroll_after: string | null;
}

export interface HistoryPage {
  page: number;
  page_size: number;
  pages: number;
  total: number;
  items: HistoryOrder[];
}

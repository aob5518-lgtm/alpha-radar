from datetime import UTC, datetime

VERSION = "event-signal-calibration-v1.predeclared.1"
RULES_COMMIT = "edf772a"
MINUTE = 60_000
DAY = 1_440 * MINUTE
PURGE = 31 * MINUTE
MODELS = ("B0", "B1", "C0", "C1a", "C1b", "C2", "C3")
TARGETS = (2, 4, 6, 8)
COHORTS = ("strong", "ordinary", "combined", "combined_core")
EVIDENCE = (
    "rsi_extreme",
    "bollinger_extreme",
    "vwap_extension",
    "atr_impulse",
    "rsi_divergence",
    "momentum_deceleration",
    "volume_exhaustion",
    "wick_rejection",
    "band_reentry",
    "failed_breakout",
    "reversal_body",
    "near_structure",
    "volume_climax",
    "trend_conflict",
    "acceleration",
)
CONTINUOUS = (
    "extreme_rsi",
    "current_rsi",
    "bollinger_z",
    "vwap_distance_atr",
    "impulse_atr",
    "volume_multiple",
    "context_ema_spread_atr",
    "context_ema_slope_atr",
)
REGIMES = ("reversal", "ranging", "weak_trend", "strong_trend")
FEATURES = (
    *EVIDENCE,
    *CONTINUOUS,
    "BTCUSDT",
    "30m",
    "higher",
    *REGIMES,
    *(f"missing:{key}" for key in (*EVIDENCE, *CONTINUOUS)),
)


def instant(value: str) -> int:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Explicit timezone required")
    return int(parsed.timestamp() * 1000)


def iso(value: int) -> str:
    return datetime.fromtimestamp(value / 1000, UTC).isoformat()


START = instant("2026-08-29T15:55:00+00:00")
END = instant("2026-11-27T15:55:00+00:00")
FOLDS: tuple[tuple[str, int, int, int, int], ...] = tuple(
    (
        name,
        instant(dates[0] + "T00:00:00+00:00"),
        instant(dates[1] + "T00:00:00+00:00"),
        instant(dates[2] + "T00:00:00+00:00"),
        end,
    )
    for name, dates, end in (
        ("W1", ("2026-09-19", "2026-09-26", "2026-10-03"), instant("2026-10-17T00:00:00+00:00")),
        ("W2", ("2026-10-03", "2026-10-10", "2026-10-17"), instant("2026-10-31T00:00:00+00:00")),
        ("W3", ("2026-10-17", "2026-10-24", "2026-10-31"), END),
    )
)
FUTURE_START = instant("2026-12-06T00:00:00+00:00")
FUTURE_END = instant("2027-04-06T00:00:00+00:00")

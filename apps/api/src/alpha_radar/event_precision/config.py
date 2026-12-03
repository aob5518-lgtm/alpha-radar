from __future__ import annotations

from dataclasses import dataclass

from alpha_radar.event_trend.data import MINUTES
from alpha_radar.event_trend.replay import millis

VERSION = "event-precision-v1.predeclared.1"
MINUTE = 60_000
PUBLICATION_LAG = 5_000
DAY = 1440 * MINUTE
SPLITS = {
    "development": (millis("2025-12-01"), millis("2026-07-01")),
    "selection": (millis("2026-07-01"), millis("2026-09-01")),
    "holdout": (millis("2026-09-01"), millis("2026-12-01")),
}
ENTRY_DELAYS_MINUTES = (0, 1, 2)
ENTRY_WAIT_BARS = 3
PERFECTION_WAIT_BARS = 9
SLOPE_ATR = 0.10
MA_BUFFER_ATR = 0.50
DC_DISTANCE_ATR = 0.25
DC_CONTROL_ATR = 0.50
SHOCK_ATR = 3.0
BREAKOUT_ATR = 0.25
BREAKOUT_VOLUME_RATIO = 1.50
VOL_MAX_RATIO = 1.0
BOLL_WIDTH_MAX = 0.10
BLOCK_DAYS = 7
BOOTSTRAP_DRAWS = 500
ABLATORS = (
    "V0",
    "V1",
    "V2",
    "V3",
    "V4",
    "V5",
    "V6",
    "MA_TD9",
    "V3_MACD",
    "V3_DC50",
    "V3_CONTEXT",
    "V3_BOLL",
    "V3_LOCATION",
    "V3_NO_BREAKOUT_SHOCK",
)


@dataclass(frozen=True, slots=True)
class SetupSpec:
    horizon: int
    trigger: str
    structure: str
    context: tuple[str, ...]
    reference_seconds: int

    def __post_init__(self) -> None:
        if self.horizon not in (10, 30, 60, 1440):
            raise ValueError("Unsupported event contract duration")
        if any(
            interval not in MINUTES for interval in (self.trigger, self.structure, *self.context)
        ):
            raise ValueError("Unsupported native candle interval")


SPECS = (
    SetupSpec(10, "1m", "5m", ("15m", "1h"), 45),
    SetupSpec(30, "1m", "5m", ("15m", "30m", "1h"), 120),
    SetupSpec(30, "5m", "15m", ("15m", "30m", "1h"), 120),
    SetupSpec(60, "5m", "15m", ("30m", "1h", "4h"), 240),
    SetupSpec(60, "15m", "30m", ("30m", "1h", "4h"), 240),
    SetupSpec(1440, "1h", "4h", ("4h", "1d"), 600),
)

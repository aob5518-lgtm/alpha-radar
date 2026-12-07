from dataclasses import replace
from datetime import timedelta
from typing import Literal
from uuid import UUID

from alpha_radar.event_contracts.shadow_rules import FRESHNESS, RULES, VERSION, HorizonRules
from alpha_radar.market_data.constants import MarketInterval

PaperHorizon = Literal[10, 30, 60, 1440]
PAPER_HORIZONS: tuple[PaperHorizon, ...] = (10, 30, 60, 1440)
EXTENDED_VERSION = "event-signal-long-paper-v1"
EXTENDED_SETTLEMENT_VERSION = "event-shadow-long-paper-v1"
PAPER_RULES: dict[PaperHorizon, HorizonRules] = {
    **RULES,
    60: replace(RULES[30], context_minutes=30),
    1440: replace(
        RULES[30],
        trigger=MarketInterval.ONE_HOUR,
        context=MarketInterval.FOUR_HOURS,
        trigger_minutes=60,
        context_minutes=240,
    ),
}


def paper_signal_version(horizon: int) -> Literal["event-signal-v1", "event-signal-long-paper-v1"]:
    return VERSION if horizon in (10, 30) else EXTENDED_VERSION


def paper_snapshot_key(instrument_id: UUID, horizon: PaperHorizon) -> str:
    return f"alpha-radar:{paper_signal_version(horizon)}:{instrument_id}:{horizon}"


def freshness(horizon: int) -> timedelta:
    # Native hourly and four-hour Bybit candles are refreshed at minute 2 and 3.
    return timedelta(minutes=5) if horizon == 1440 else FRESHNESS

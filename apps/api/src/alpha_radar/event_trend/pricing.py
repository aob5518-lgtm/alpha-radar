from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from alpha_radar.event_trend.data import SYMBOLS, Candle
from alpha_radar.event_trend.strategy import HORIZONS, Direction

Result = Literal["win", "loss", "tie", "unverified"]
FIDELITY = "binance-usdm-index-minute-open-proxy"


def result(direction: Direction, opening: Decimal, ending: Decimal) -> Result:
    if not (opening.is_finite() and ending.is_finite() and min(opening, ending) > 0):
        raise ValueError("Invalid index price")
    if opening == ending:
        return "tie"
    return "win" if (ending > opening) == (direction == "higher") else "loss"


def targets(requested: int, horizon: int) -> tuple[int, int]:
    if horizon not in HORIZONS:
        raise ValueError("Unsupported duration")
    if requested < 0:
        raise ValueError("Invalid request time")
    opening = (requested // 1000 + 1) * 1000
    return opening, opening + horizon * 60_000


@dataclass(frozen=True, slots=True)
class ExactObservation:
    symbol: str
    index_at: int
    observed_at: int
    price: Decimal
    source: Literal["binance-usdm-index"]


def exact_price(
    quote: ExactObservation | None,
    symbol: str,
    target: int,
    as_of: int,
) -> Decimal | None:
    """Caller supplies independently verified index timing. Stream message E is insufficient."""
    if (
        quote is None
        or symbol not in SYMBOLS
        or quote.symbol != symbol
        or quote.source != "binance-usdm-index"
        or quote.index_at != target
        or not target <= quote.observed_at <= as_of
        or not quote.price.is_finite()
        or quote.price <= 0
    ):
        return None
    return quote.price


@dataclass(frozen=True, slots=True)
class Label:
    opened: int
    expires: int
    known: int
    opening: Decimal | None
    ending: Decimal | None
    result: Result


def proxy_label(
    candles: dict[int, Candle],
    request: int,
    horizon: int,
    direction: Direction,
) -> Label:
    """Grade C only. The exact minute opens become knowable after candle close."""
    opening = (request // 60_000 + 1) * 60_000
    expiry = opening + horizon * 60_000
    entry, end = candles.get(opening), candles.get(expiry)
    return Label(
        opening,
        expiry,
        expiry + 60_000,
        entry.open if entry else None,
        end.open if end else None,
        result(direction, entry.open, end.open) if entry and end else "unverified",
    )

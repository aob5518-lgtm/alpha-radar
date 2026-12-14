from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import ValidationError

from alpha_radar.event_contracts.strategy import Bar, utc

MINUTE_BOUND_SOURCE = "binance_public_index_minute_bound_v1"


def minute_end(expiry: datetime) -> datetime:
    return utc(expiry).replace(second=0, microsecond=0) + timedelta(minutes=1)


def bounded_result(
    evidence: object, direction: str, reference: Decimal, expiry: datetime, observed: datetime
) -> Literal["win", "loss"] | None:
    try:
        bar = Bar.model_validate(evidence)
    except ValidationError:
        return None
    end = minute_end(expiry)
    if (
        not bar.is_closed
        or bar.open_time != end - timedelta(minutes=1)
        or bar.close_time != end
        or utc(observed) < end
        or direction not in ("higher", "lower")
    ):
        return None
    if bar.high < reference:
        return "win" if direction == "lower" else "loss"
    if bar.low > reference:
        return "win" if direction == "higher" else "loss"
    return None

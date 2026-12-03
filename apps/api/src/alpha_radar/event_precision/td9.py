from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Literal

from alpha_radar.event_precision.config import PERFECTION_WAIT_BARS, VERSION
from alpha_radar.event_trend.data import Candle, Series

Algorithm = Literal["simple", "flip_setup"]
Status = Literal[
    "IDLE", "TD6", "TD7", "TD8", "TD9_CONFIRMED", "INVALIDATED", "EXPIRED", "PERFECTED_LATER"
]
ALGORITHMS: tuple[Algorithm, ...] = ("simple", "flip_setup")
OBSERVATION: dict[int, Status] = {6: "TD6", 7: "TD7", 8: "TD8"}


@dataclass(frozen=True, slots=True)
class Event:
    status: Status
    index: int
    at: int
    start_at: int
    side: int
    count: int
    perfected: bool = False
    evidence: tuple[Candle, ...] = ()

    def episode(self, series: Series, algorithm: Algorithm) -> str:
        return (
            f"{VERSION}:{series.symbol}:{series.source}:{series.interval}:"
            f"{algorithm}:{self.side}:{self.start_at}"
        )


def perfect(side: int, reference: tuple[Candle, ...], candidates: tuple[Candle, ...]) -> bool:
    if side == 1:
        return max(row.high for row in candidates) >= max(row.high for row in reference)
    return min(row.low for row in candidates) <= min(row.low for row in reference)


def scan(series: Series, algorithm: Algorithm, as_of: int) -> list[Event]:
    events: list[Event] = []
    trailing: deque[Candle] = deque(maxlen=9)
    pending: list[Event] = []
    prev_end: int | None = None
    previous_relation = 0
    side, count, first = 0, 0, 0
    for index, bar in enumerate(series.candles):
        if bar.end > as_of:
            break
        if bar.start != prev_end:
            if count in OBSERVATION:
                events.append(Event("INVALIDATED", index, bar.end, first, side, count))
            for old in pending:
                events.append(Event("EXPIRED", index, bar.end, old.start_at, old.side, 9))
            pending.clear()
            trailing.clear()
            previous_relation = side = count = 0
        prev_end = bar.end
        remaining: list[Event] = []
        for old in pending:
            if perfect(old.side, old.evidence[:2], (bar,)):
                events.append(Event("PERFECTED_LATER", index, bar.end, old.start_at, old.side, 9))
            elif index - old.index >= PERFECTION_WAIT_BARS:
                events.append(Event("EXPIRED", index, bar.end, old.start_at, old.side, 9))
            else:
                remaining.append(old)
        pending = remaining
        if len(trailing) < 4:
            trailing.append(bar)
            continue
        comparison = trailing[-4].close
        relation = (bar.close > comparison) - (bar.close < comparison)
        if not relation or relation != side:
            if count in OBSERVATION:
                events.append(Event("INVALIDATED", index, bar.end, first, side, count))
            side = count = 0
            if relation and (algorithm == "simple" or previous_relation == -relation):
                side, count, first = relation, 1, bar.start
        elif count < 9:
            count += 1
        previous_relation = relation
        trailing.append(bar)
        if count in OBSERVATION:
            events.append(Event(OBSERVATION[count], index, bar.end, first, side, count))
        elif count == 9 and len(trailing) == 9 and trailing[0].start == first:
            evidence = tuple(trailing)[-4:]
            completed = Event(
                "TD9_CONFIRMED",
                index,
                bar.end,
                first,
                side,
                9,
                perfect(side, evidence[:2], evidence[2:]),
                evidence,
            )
            events.append(completed)
            if not completed.perfected:
                pending.append(completed)
    return events

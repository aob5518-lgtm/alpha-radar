from datetime import UTC, date, datetime
from decimal import Decimal
from typing import cast

import pytest

from alpha_radar.event_reviews.ai_reports import default_day, loss_context, scheduled_day
from alpha_radar.event_reviews.periods import Period, window
from alpha_radar.event_simulator.models import SimulationBet


@pytest.mark.parametrize(
    ("period", "clock", "expected"),
    [
        ("daily", datetime(2026, 12, 6, 16, 5, tzinfo=UTC), date(2026, 12, 6)),
        ("weekly", datetime(2026, 12, 6, 16, 10, tzinfo=UTC), date(2026, 12, 6)),
        ("monthly", datetime(2026, 12, 31, 16, 15, tzinfo=UTC), date(2026, 12, 31)),
    ],
)
def test_schedule_uses_closed_utc_plus_eight_period(
    period: Period, clock: datetime, expected: date
) -> None:
    assert scheduled_day(period, clock) == expected
    bounds = window(period, expected, clock)
    assert bounds.cutoff == bounds.end < clock
    assert default_day(period, clock) == bounds.date


def test_calendar_guard() -> None:
    clock = datetime(2026, 12, 7, 16, 15, tzinfo=UTC)
    assert scheduled_day("monthly", clock) is None
    assert scheduled_day("weekly", clock) is None


def test_loss_context_bounds_examples_and_counts_wins_as_a_control() -> None:
    losses = [
        SimulationBet(status="loss", assessment={"evidence": {"wick_rejection": True}})
        for _ in range(10)
    ]
    win = SimulationBet(
        status="win",
        assessment={"evidence": {"wick_rejection": True}},
        settlement_price=Decimal(101),
    )
    data = loss_context([*losses, win])
    assert data["frozen_evidence_counts"] == {"wick_rejection": {"losses": 10, "wins": 1}}
    examples = data["latest_loss_examples"]
    assert isinstance(examples, list) and len(cast(list[object], examples)) == 6

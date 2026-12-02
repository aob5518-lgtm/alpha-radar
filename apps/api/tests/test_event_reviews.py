from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_rules import VERSION
from alpha_radar.event_reviews.ledger import calendar, equity, group, summarize
from alpha_radar.event_reviews.models import WarningFact
from alpha_radar.event_reviews.periods import Period, comparable, midnight, window
from alpha_radar.event_reviews.studies import latency, warning_stats
from alpha_radar.event_simulator.models import SimulationBet
from alpha_radar.event_simulator.schemas import BetStatus

AT = datetime(2026, 12, 1, 16, tzinfo=UTC)
START = Decimal("1000.00")


def bet(
    status: BetStatus,
    sequence: int,
    balance: str,
    pnl: str,
    *,
    when: datetime = AT,
    stake: str = "100",
    payout: str = "1.8",
) -> SimulationBet:
    after = Decimal(balance)
    change = Decimal(pnl)
    return SimulationBet(
        id=uuid4(),
        status=status,
        settlement_sequence=sequence,
        settled_at=when,
        bankroll_before=after - change,
        bankroll_after=after,
        net_pnl=change,
        virtual_stake=Decimal(stake),
        payout_multiplier=Decimal(payout),
        breakeven_probability=Decimal(1) / Decimal(payout),
    )


@pytest.mark.parametrize(
    ("period", "anchor", "expected"),
    [
        ("daily", date(2026, 12, 2), AT),
        ("weekly", date(2026, 12, 2), datetime(2026, 11, 29, 16, tzinfo=UTC)),
        ("monthly", date(2026, 11, 30), datetime(2026, 10, 31, 16, tzinfo=UTC)),
    ],
)
def test_local_calendar_boundaries(period: Period, anchor: date, expected: datetime) -> None:
    now = AT + timedelta(hours=8)
    report = window(period, anchor, now)
    assert report.start == expected
    assert report.cutoff == min(report.end, now)
    previous = comparable(report, window(period, report.previous_date, now))
    assert previous is not None
    assert previous.cutoff - previous.start == report.cutoff - report.start or (
        report.cutoff == report.end and previous.cutoff == previous.end
    )
    assert midnight(date(2027, 1, 1)) == datetime(2026, 12, 31, 16, tzinfo=UTC)


def test_comparison_skips_shorter_prior_month_for_elapsed_comparison() -> None:
    now = midnight(date(2026, 3, 30))
    march = window("monthly", date(2026, 3, 1), now)
    assert comparable(march, window("monthly", march.previous_date, now)) is None


def test_mixed_ledger_uses_sequence_and_voids_do_not_reset_streak() -> None:
    rows = [
        bet("loss", 11, "900", "-100"),
        bet("void", 12, "900", "0"),
        bet("loss", 13, "800", "-100"),
        bet("win", 14, "920", "120", stake="150"),
    ]
    p = summarize(rows, opening=START, opened=3, pending=1, carried=2, intervals=True)
    assert p.closing == Decimal(920) and p.net_pnl == Decimal(-80)
    assert p.period_return == Decimal("-.08") and p.max_drawdown == Decimal(".2")
    assert p.settled == 4 and p.pending == 1 and p.voids == 1
    assert p.valid.samples == 3 and (p.valid.wins, p.valid.losses) == (1, 2)
    assert p.valid.stake == 350 and p.valid.stake_return == Decimal("-.2285714286")
    assert p.valid.longest_loss == 2 and p.cross_period_loss == 4
    assert p.loss_streak_at_end == 0 and p.drawdown_at == AT
    assert p.profit_factor == Decimal(".6") and p.valid.wilson_95 is not None
    assert p.observed_ev == Decimal("-.4")


def test_empty_only_win_only_loss_and_mixed_frozen_payouts() -> None:
    def stats(rows: list[SimulationBet]):
        return summarize(rows, opening=START, opened=0, pending=0, carried=0, intervals=False)

    empty = stats([])
    assert empty.closing == START and empty.net_pnl == 0
    assert empty.valid.win_rate is None and empty.profit_factor_reason == "no_samples"
    won = bet("win", 1, "1080", "80")
    lost = bet("loss", 2, "1030", "-50", payout="1.7", stake="50")
    assert stats([won]).profit_factor_reason == "no_losses"
    assert stats([lost]).profit_factor == 0
    assert stats([won, lost]).observed_ev is None
    assert stats([won, lost]).valid.stake_return == Decimal(".2")


def test_week_and_month_reconstruct_path_and_count_calendar_days() -> None:
    rows = [
        bet("win", 1, "1120", "120", stake="150", when=AT - timedelta(hours=20)),
        bet("loss", 2, "1070", "-50", stake="50"),
        bet("loss", 3, "1020", "-50", stake="50", when=AT + timedelta(days=1)),
    ]
    for period in ("weekly", "monthly"):
        selected = window(period, date(2026, 12, 2), AT + timedelta(days=2))
        dates = calendar(selected, rows, START, selected.start)
        report = summarize(rows, opening=START, opened=3, pending=0, carried=0, intervals=True)
        assert dates.winning_days == 1 and dates.losing_days == 2
        assert report.max_drawdown == Decimal("0.0892857143")
        assert equity(selected, rows, START, selected.start)[-1].bankroll == 1020
        assert group("combined", rows, True).win_rate == Decimal("0.3333333333")


@pytest.mark.parametrize("period", ["daily", "weekly", "monthly"])
def test_warnings_match_across_boundaries_and_prefix_pending_is_not_failure(period: Period) -> None:
    boundary = midnight(date(2026, 11, 30)) if period == "weekly" else midnight(date(2026, 12, 1))
    prior = boundary - timedelta(minutes=2)
    episode = prior - timedelta(minutes=4)
    instrument = uuid4()
    fact = WarningFact(
        warning_id=uuid4(),
        strategy_version=VERSION,
        market_instrument_id=instrument,
        direction="higher",
        horizon_minutes=10,
        episode_at=episode,
        first_observed_at=prior,
        expires_at=boundary,
    )
    strong = EventShadowSignal(
        id=uuid4(),
        version=VERSION,
        market_instrument_id=instrument,
        direction="higher",
        horizon_minutes=10,
        episode_at=episode,
        generated_at=boundary + timedelta(minutes=1),
    )
    bounds = window(period, (boundary + timedelta(hours=7)).date(), boundary)
    observed = boundary + timedelta(minutes=2)
    first = prior - timedelta(days=2)
    pending = warning_stats(bounds, observed, first, first, [fact], [])
    assert pending.count == 1 and pending.observing == 1 and pending.unconverted == 0
    assert pending.conversion_rate is None
    archived = warning_stats(bounds, observed, first, first, [fact], [], truncated_by_archive=True)
    assert archived.truncated == 1 and archived.observing == archived.unconverted == 0
    assert archived.conversion_rate is None and archived.observed_through == observed
    later = observed + timedelta(hours=4)
    result = warning_stats(bounds, later, first, first, [fact], [strong])
    assert result.converted == 1 and result.mean_lead_seconds == 180
    assert result.conversion_rate == 1 and result.lead_buckets == {
        "<1m": 0,
        "1–<3m": 0,
        "3–<5m": 1,
        ">=5m": 0,
    }
    strong.version = "another-version"
    assert warning_stats(bounds, later, first, first, [fact], [strong]).unconverted == 1
    assert warning_stats(bounds, later, first, None, [], []).count is None


def test_latency_p90_requires_ten_samples() -> None:
    assert latency([Decimal(i) for i in range(9)]).p90_seconds is None
    measured = latency([Decimal(i) for i in range(10)])
    assert measured.median_seconds == Decimal("4.5") and measured.p90_seconds == 8

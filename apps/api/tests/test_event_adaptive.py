from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from alpha_radar.event_adaptive.production import (
    Assessment,
    Bet,
    Session,
    Signal,
    Snapshot,
    audit,
    ms,
    production_opportunities,
)
from alpha_radar.event_adaptive.replay import (
    DAY,
    MINUTE,
    MISSING_AFTER_MS,
    Candidate,
    Opportunity,
    calendar,
    common_label,
    pool,
    replay,
    resolution_counts,
)
from alpha_radar.event_adaptive.signals import signal_shapes
from alpha_radar.event_adaptive.study import (
    ArchiveAssessment,
    FrozenAudit,
    FrozenMarket,
    FrozenObservation,
    old_signals,
)
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.event_trend.data import Candle
from alpha_radar.event_trend.pricing import Label, Result


def opportunity(
    identity: str,
    start: int,
    end: int,
    result: Result,
    strategy: str = "signal",
    symbol: str = "BTCUSDT",
) -> Opportunity:
    candidate = Candidate(
        identity,
        strategy,
        symbol,
        10,
        "higher",
        start,
        start,
        start + 90_000,
        "fixture",
        85,
        "reversal",
        {"strong": True},
    )
    return Opportunity(candidate, Label(start, end, end, Decimal(100), Decimal(101), result))


def test_duplicates_and_conflicts_use_fixed_order_and_never_choose_winner() -> None:
    source = opportunity("v1", 0, MINUTE, "loss")
    continuation = opportunity("B", 0, MINUTE, "win", "pullback")
    rejected_conflict = replace(
        opportunity("C", 0, MINUTE, "win", "range"),
        candidate=replace(continuation.candidate, strategy="range", side="lower", identity="C"),
    )
    next_signal = opportunity("next", 90_000, 2 * MINUTE, "loss", "range")
    selected, reasons = pool([continuation, rejected_conflict, next_signal, source])
    assert selected == [source, next_signal]
    assert reasons == {
        "v1": "eligible",
        "B": "duplicate",
        "C": "direction_conflict",
        "next": "eligible",
    }


def test_shadow_settlement_is_isolated_and_same_timestamp_signal_cannot_resume() -> None:
    a = opportunity("a", MINUTE, 2 * MINUTE, "loss")
    b = opportunity("b", 3 * MINUTE, 4 * MINUTE, "loss")
    c = opportunity("c", 4 * MINUTE, 5 * MINUTE, "win")
    d = opportunity("shadow", 5 * MINUTE, 7 * MINUTE, "win")
    e = opportunity("at_recovery", 7 * MINUTE, 8 * MINUTE, "win")
    f = opportunity("post_recovery", 8 * MINUTE, 9 * MINUTE, "win")
    summary, rows = replay([f, e, d, c, b, a], 0, DAY, SimulationSettings(), recovery="shared")
    decisions = {row["identity"]: row["decision"] for row in rows}
    assert decisions == {
        "a": "opened",
        "b": "opened",
        "c": "predates_shadow",
        "shadow": "shadow",
        "at_recovery": "predates_recovery",
        "post_recovery": "opened",
    }
    assert summary["normal"] == 3 and summary["shadow"] == 1
    assert summary["equity"] == Decimal("9879.41")
    assert "balance" not in rows[3]


def test_same_direction_limit_and_known_time() -> None:
    first = opportunity("first", 0, 3 * MINUTE, "win")
    concurrent = opportunity("concurrent", MINUTE, 2 * MINUTE, "loss", symbol="ETHUSDT")
    later = opportunity("later", 3 * MINUTE, 4 * MINUTE, "win", symbol="ETHUSDT")
    result, rows = replay([later, concurrent, first], 0, DAY, SimulationSettings(), "one_direction")
    assert [row["decision"] for row in rows] == ["opened", "same_direction", "opened"]
    assert result["normal"] == 2 and result["equity"] == Decimal("10160.64")


def test_reference_expiry_and_window_right_end_are_strict() -> None:
    c = opportunity("v1", 0, MINUTE, "win").candidate
    value = Decimal(100)
    price = Candle(MINUTE, 2 * MINUTE, value, value, value, value, None)
    expiry = replace(price, start=11 * MINUTE, end=12 * MINUTE)
    index = {price.start: price, expiry.start: expiry}
    cutoff = 12 * MINUTE
    censored = common_label(c, index, cutoff)
    assert censored.label.result == "unverified"
    assert censored.label.ending is None
    assert censored.resolution(cutoff) == "right_censored"
    equal = common_label(c, index, cutoff + 1)
    assert equal.label.result == "tie"
    assert resolution_counts([equal], cutoff + 1)["observed_equal_prices"] == 1
    funds, _ = replay([equal], 0, cutoff + 1, SimulationSettings())
    assert funds["settled"] == {"tie": 1}
    assert funds["equity"] == Decimal(10_000)
    invalid = common_label(replace(c, valid_until=MINUTE), index, DAY)
    assert invalid.resolution(DAY) == "expired_proxy_entry"
    funds, _ = replay([invalid], 0, DAY, SimulationSettings())
    assert funds["normal"] == 0


def test_common_missing_price_releases_only_at_frozen_deadline() -> None:
    first = common_label(opportunity("missing", 0, MINUTE, "loss").candidate, {}, DAY)
    deadline = 11 * MINUTE + MISSING_AFTER_MS
    assert first.missing_at == deadline
    before = opportunity("before", deadline - 1, deadline + MINUTE, "win")
    after = opportunity("after", deadline, deadline + MINUTE, "win")
    right, rows = replay([first, before, after], 0, deadline, SimulationSettings())
    assert right["settled"] == {} and right["pending"] == 1
    assert rows[0]["resolution"] == "right_censored"
    assert rows[1]["decision"] == "existing_active_bet"
    complete, rows = replay([first, before, after], 0, DAY, SimulationSettings())
    assert rows[0]["released_at"] == deadline
    assert rows[0]["outcome"] == "research_void"
    assert "settled" not in rows[0]
    assert rows[2]["decision"] == "opened"
    assert complete["settled"] == {"research_void": 1, "win": 1}
    assert complete["hit"] == 1 and complete["unit_return"] == Decimal(".8")
    assert complete["equity"] == Decimal(10_080)


def test_unverifiable_shadow_releases_slot_without_recovering() -> None:
    a = opportunity("a", 0, MINUTE, "loss")
    b = opportunity("b", MINUTE, 2 * MINUTE, "loss")
    shadow = common_label(opportunity("shadow", 3 * MINUTE, 4 * MINUTE, "loss").candidate, {}, DAY)
    assert (deadline := shadow.missing_at) is not None
    before = opportunity("before", deadline - 1, deadline + MINUTE, "win")
    after = opportunity("after", deadline, deadline + MINUTE, "loss")
    summary, rows = replay(
        [a, b, shadow, before, after], 0, DAY, SimulationSettings(), recovery="shared"
    )
    assert [row["decision"] for row in rows] == [
        "opened",
        "opened",
        "shadow",
        "shadow_busy",
        "shadow",
    ]
    assert rows[2]["outcome"] == "research_void"
    assert summary["normal"] == 2 and summary["shadow"] == 2
    assert summary["settled"] == {"loss": 2}
    assert summary["longest_loss"] == 2


def test_legacy_history_preserves_equal_price_loss_and_missing_timeout() -> None:
    at = datetime(2026, 8, 29, tzinfo=UTC)
    price = Decimal(100)
    equal = FrozenObservation(
        at=at,
        expiry=at + timedelta(minutes=10),
        reference_price=price,
        settled_price=price,
        result="loss",
        assessment=ArchiveAssessment(
            state="STRONG_HIGHER",
            direction="higher",
            score=85,
            evidence={},
            features={},
            as_of=str(at),
        ),
    )
    missing_at = at + timedelta(minutes=15)
    missing = equal.model_copy(
        update={
            "at": missing_at,
            "expiry": missing_at + timedelta(minutes=10),
            "settled_price": None,
            "result": "missing",
            "assessment": equal.assessment.model_copy(update={"as_of": str(missing_at)}),
        }
    )
    report = FrozenAudit(
        start=at,
        end=at + timedelta(days=1),
        version="event-signal-v1",
        settlement_version="event-shadow-v1",
        reports=[FrozenMarket(symbol="BTCUSDT", horizon=10, observations=[equal, missing])],
    )
    first, second = old_signals(report)
    assert first.label.result == "loss"
    assert second.label.result == "unverified"
    assert second.missing_at == ms(missing.expiry) + MISSING_AFTER_MS
    counts = resolution_counts([first, second], ms(report.end))
    assert (
        counts["loss"],
        counts["observed_equal_prices"],
        counts["tie"],
        counts["research_void"],
    ) == (1, 1, 0, 1)


def test_production_actual_void_uses_ledger_clock_and_pending_is_not_inferred() -> None:
    at = datetime(2026, 12, 3, tzinfo=UTC)
    price = Decimal(100)
    signal = Signal(
        id="missing",
        symbol="BTCUSDT",
        horizon_minutes=10,
        direction="higher",
        score=85,
        confirmed_at=at,
        generated_at=at,
        expires_at=at + timedelta(minutes=10),
        settled_at=at + timedelta(minutes=73),
        settled_price=None,
        reference_price=price,
        result="missing",
        assessment=Assessment(
            state="STRONG_HIGHER", direction="higher", score=85, evidence={}, features={}
        ),
    )
    pending_at = at + timedelta(minutes=5)
    still_pending = signal.model_copy(
        update={
            "id": "pending",
            "symbol": "ETHUSDT",
            "confirmed_at": pending_at,
            "generated_at": pending_at,
            "expires_at": pending_at + timedelta(minutes=10),
            "settled_at": None,
            "result": "pending",
        }
    )
    session = Session(
        id="session",
        status="running",
        started_at=at,
        current_bankroll=Decimal(10_000),
        starting_bankroll=Decimal(10_000),
        max_bankroll=Decimal(10_000),
        max_drawdown=Decimal(0),
        risk_loss_count=0,
        day_start_bankroll=Decimal(10_000),
        total_bets=1,
        settled_bets=1,
        settings_snapshot=SimulationSettings(),
    )
    bet = Bet(
        id="bet",
        simulation_session_id=session.id,
        event_signal_id=signal.id,
        bet_created_at=at,
        settled_at=at + timedelta(minutes=74),
        settlement_sequence=1,
        status="void",
        risk_version="fixed-cooldown-v1",
        virtual_stake=price,
        payout_multiplier=Decimal("1.8"),
        gross_return=price,
        net_pnl=Decimal(0),
        bankroll_before=session.current_bankroll,
        bankroll_after=session.current_bankroll,
    )
    snapshot = Snapshot(
        as_of=at + timedelta(minutes=90),
        sessions=[session],
        signals=[signal, still_pending],
        bets=[bet],
        decisions=[],
        shadows=[],
        episodes=[],
    )
    (report,), (row,) = audit(snapshot)
    assert report["settled"] == {"void": 1} and report["ledger_missing_voids"] == 1
    assert row["outcome"] == "void" and row["signal_result"] == "missing"
    assert bet.settled_at is not None
    observed, pending = production_opportunities(snapshot, session)
    assert observed.label.result == "unverified" and observed.missing_at == ms(bet.settled_at)
    assert pending.missing_at is None and pending.resolution(ms(snapshot.as_of)) == "pending"
    funds, rows = replay([observed, pending], ms(at), ms(snapshot.as_of), session.settings_snapshot)
    assert rows[0]["released_at"] == ms(bet.settled_at)
    assert "released_at" not in rows[1] and funds["pending"] == 1
    assert funds["equity"] == session.current_bankroll
    early_missing = signal.model_copy(update={"settled_at": at + timedelta(minutes=69)})
    with pytest.raises(ValueError, match="missing-price settlement"):
        production_opportunities(snapshot.model_copy(update={"signals": [early_missing]}), session)


def test_unverifiable_without_release_evidence_remains_reserved() -> None:
    base = opportunity("unknown", 0, MINUTE, "unverified")
    unknown = replace(base, label=replace(base.label, ending=None))
    funds, rows = replay([unknown], 0, DAY, SimulationSettings())
    assert (funds["pending"], rows[0]["resolution"]) == (1, "unverifiable")


def test_utc_plus_eight_calendar_counts_zero_dates() -> None:
    start = 15 * 60 * MINUTE
    result = calendar(start, DAY * 2, [start, start + 60 * MINUTE])
    assert result["days"] == 3
    assert result["zero_dates"] == ["1970-01-03"]


def test_range_uses_prior_channel_and_mirrors_rejection() -> None:
    def bar(
        i: int, opening: str = "100", high: str = "101", low: str = "99", close: str = "100"
    ) -> Candle:
        return Candle(
            i * MINUTE,
            (i + 1) * MINUTE,
            Decimal(opening),
            Decimal(high),
            Decimal(low),
            Decimal(close),
            None,
        )

    context = tuple(bar(i) for i in range(55))
    prior = tuple(bar(i, high="103", low="97") if i == 0 else bar(i) for i in range(20))
    bottom = bar(20, "97.5", "100.5", "96.7", "98.5")
    top = bar(20, "102.5", "103.3", "99.5", "101.5")
    assert signal_shapes((*prior, bottom), context) == (None, "higher")
    assert signal_shapes((*prior, top), context) == (None, "lower")
    both = bar(20, "97.5", "103.5", "96.7", "98.5")
    assert signal_shapes((*prior, both), context) == (None, None)

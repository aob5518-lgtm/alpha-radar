from dataclasses import replace
from decimal import Decimal
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.assets.seed import seed_assets
from alpha_radar.config import get_settings
from alpha_radar.event_contracts.service import seed_indices
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_strategy import Candle
from alpha_radar.event_simulator import recovery, service
from alpha_radar.event_simulator.models import SimulationBet
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.event_simulator.service import build_run
from alpha_radar.market_data.seed import seed_market_instruments
from alpha_radar.shock_shadow import account, formal
from alpha_radar.shock_shadow.horizon_entry import Candidate, HorizonEntry, aggregate
from alpha_radar.shock_shadow.horizon_policy import POLICY_HASH, PULLBACK, REVERSAL
from alpha_radar.shock_shadow.models import ShockRequest
from alpha_radar.shock_shadow.monitor import method_totals
from alpha_radar.shock_shadow.protection import LOCAL_ZONE, DailyProtection
from alpha_radar.shock_shadow.public import closed_minute
from alpha_radar.shock_shadow.rules import M, Snapshot, Tick, instant

B = 6000 * M


def test_frozen_policy_has_explicit_identity() -> None:
    assert POLICY_HASH == "3505b1dd2b27db537e2a792d3538082430061f4a0570a3ac6bd8580bc4de2f7d"


@pytest.mark.parametrize("kind", ["automatic", "profit"])
async def test_explicit_resume_preserves_capital_and_future_protection(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    monkeypatch.setattr(get_settings(), "event_shock_paper_enabled", True)
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    run = build_run(SimulationSettings(), instant(B), "strong")
    session.add(run)
    await session.commit()
    switch = await recovery.activate(session, run.id, at=instant(B))
    await account.initialize(session, run, instant(B))
    episode = None
    if kind == "automatic":
        run.risk_loss_count = 2
        episode = recovery.trigger(
            session, run, instant(B + 1000), "loss_streak", None, draining=False
        )
    else:
        run.shock_protection = dict(
            DailyProtection(
                equity=run.current_bankroll,
                day_start=Decimal(9000),
                day=instant(B).astimezone(LOCAL_ZONE).date().isoformat(),
                mode="recovery_shadow",
                cycle=2,
                shadow_wins=2,
            ).report()
        )
    await session.commit()
    capital, ledger, terms = run.current_bankroll, dict(run.stats), dict(run.settings_snapshot)
    await service.control_run(session, run.id, running=True, at=instant(B + 2000))
    assert run.status == "running" and run.risk_loss_count == 0
    assert (
        run.current_bankroll == capital and run.stats == ledger and run.settings_snapshot == terms
    )
    assert switch.enabled and switch.loss_limit == 2 and switch.win_target == 1
    if episode:
        assert episode.end_reason == "manual_resume" and episode.ended_at == instant(B + 2000)
        run.risk_loss_count = 2
        await session.commit()
        await service.process_tick(session, at=instant(B + 3000))
        following = await recovery.active_episode(session, run.id)
        assert following and following.id != episode.id
    else:
        state = account.current(run, instant(B + 2000))
        assert state.mode == "protected_paper" and state.cycle == 3 and state.shadow_wins == 0
        assert state.day_start == 9000 and state.equity == capital
        later = state.settle(state.ticket(10), "loss")
        assert later.mode == "recovery_shadow" and later.cycle == 4


def bar(at: int, opening: float, close: float, volume: float = 10) -> Candle:
    return Candle(
        instant(at),
        instant(at + M),
        opening,
        max(opening, close) + 0.05,
        min(opening, close) - 0.05,
        close,
        volume,
    )


def mirror(c: Candle) -> Candle:
    return replace(
        c, opening=200 - c.opening, high=200 - c.low, low=200 - c.high, close=200 - c.close
    )


def warm(trending: bool = False, lower: bool = False) -> HorizonEntry:
    rows = [
        bar(
            B - (1200 - i) * M,
            100 + (i - 1) * 0.01 if trending else 100,
            100 + i * 0.01 if trending else 100 + (0.05 if i % 2 else -0.05),
        )
        for i in range(1200)
    ]
    if lower:
        rows = [mirror(c) for c in rows]
    engine = HorizonEntry("BTCUSDT")
    engine.seed(rows, B)
    return engine


def shock(lower: bool = False) -> Candle:
    c = bar(B, 100, 97.5, 20)
    c = replace(c, low=96.8)
    return mirror(c) if lower else c


def confirm(lower: bool = False) -> Candle:
    c = bar(B + M, 97.5, 98.9)
    return mirror(c) if lower else c


@pytest.mark.parametrize("lower", [False, True])
def test_closed_shock_arms_then_reclaims_without_future_or_duplicate(lower: bool) -> None:
    engine = warm(lower=lower)
    armed = engine.push(shock(lower), B + M + 100)
    assert [c.phase for c in armed] == ["setup"]
    assert engine.reasons[10] == "waiting_reclaim"
    result = engine.push(confirm(lower), B + 2 * M + 100)
    (entry,) = [c for c in result if c.phase == "entry"]
    assert entry.horizon == 10 and entry.rule == REVERSAL
    assert entry.direction == ("lower" if lower else "higher")
    assert entry.bucket == B and entry.confirm_ms == B + 2 * M
    assert entry.evidence()["parameter_sha256"] == POLICY_HASH
    assert entry.context["first_observed_at"] == instant(B + M + 100).isoformat()
    assert entry.context["confirmation_observed_at"] == instant(B + 2 * M + 100).isoformat()
    frozen = entry.evidence()
    assert engine.push(confirm(lower), B + 2 * M + 200) == []
    engine.push(bar(B + 2 * M, 98.9, 99.1), B + 3 * M + 100)
    assert entry.evidence() == frozen


@pytest.mark.parametrize("kind", ["adverse", "chased", "timeout", "late", "gap"])
def test_invalid_or_late_setups_never_enter(kind: str) -> None:
    engine = warm()
    engine.push(shock(), B + M + 100)
    c = confirm()
    at = B + 2 * M + 100
    if kind == "adverse":
        c = replace(c, low=96)
    elif kind == "chased":
        c = replace(c, close=100, high=100.1)
    elif kind == "late":
        at += 11000
    elif kind == "gap":
        c = replace(c, opened=instant(B + 2 * M), closed=instant(B + 3 * M))
        at = B + 3 * M + 100
    if kind == "timeout":
        result: list[Candidate] = []
        for i in range(1, 5):
            result.extend(engine.push(bar(B + i * M, 97.5, 97.55), B + (i + 1) * M + 100))
    else:
        result = engine.push(c, at)
    assert not any(x.phase == "entry" for x in result)
    expected = {
        "adverse": "structure_invalid",
        "chased": "price_chased",
        "timeout": "setup_timeout",
        "late": "late_signal",
        "gap": "data_gap",
    }
    assert expected[kind] in [x.phase for x in result]


def test_warmup_and_restart_do_not_replay_old_extremes() -> None:
    engine = warm()
    engine.push(shock(), B + M + 100)
    restored = HorizonEntry("BTCUSDT")
    restored.seed(list(engine.history), B + M + 500)
    assert restored.reversal is None and restored.block_long
    assert not any(x.phase == "entry" for x in restored.push(confirm(), B + 2 * M + 100))
    assert restored.push(confirm(), B + 2 * M + 200) == []


def test_aggregation_excludes_partial_and_future_buckets() -> None:
    rows = [bar(B + i * M, 100, 100 + i) for i in range(7)]
    result = aggregate(rows, 3)
    assert len(result) == 2 and result[-1].closed == instant(B + 6 * M)
    assert result[0].volume == 30
    assert aggregate(rows[:3], 3) == result[:1]
    with pytest.raises(ValueError):
        warm().push(replace(rows[0], confirmed=False), B + M)
    with pytest.raises(ValueError):
        warm().push(rows[0], B + M - 1)
    with pytest.raises(ValueError):
        warm().push(replace(rows[0], volume=float("nan")), B + M)


@pytest.mark.parametrize("lower", [False, True])
def test_trend_pullback_and_resumption_do_not_require_volume_or_rsi(lower: bool) -> None:
    engine = warm(trending=True, lower=lower)
    prices = [111.9, 111.8, 111.65, 111.5, 111.6, 111.72]
    opening = 111.99
    all_events: list[Candidate] = []
    for i, close in enumerate(prices):
        c = bar(B + i * M, opening, close, 1)
        all_events.extend(engine.push(mirror(c) if lower else c, B + (i + 1) * M + 100))
        opening = close
    entries = [x for x in all_events if x.rule == PULLBACK and x.phase == "entry"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry.horizon == 30 and entry.multiple < 1.7
    assert entry.direction == ("lower" if lower else "higher")
    assert entry.context["trend_15m"] == entry.context["trend_30m"] == ("down" if lower else "up")
    assert entry.confirm_ms == B + 6 * M


def test_flat_market_does_not_open_trend_pullbacks() -> None:
    engine = warm()
    for i in range(10):
        events = engine.push(bar(B + i * M, 100, 100), B + (i + 1) * M + 100)
        assert not any(x.rule == PULLBACK and x.phase == "entry" for x in events)


def test_native_closed_minute_identity_and_no_in_progress_input() -> None:
    d = {
        "e": "kline",
        "E": B + M,
        "s": "BTCUSDT",
        "k": {
            "s": "BTCUSDT",
            "i": "1m",
            "t": B,
            "T": B + M - 1,
            "x": True,
            "o": "100",
            "h": "101",
            "l": "99",
            "c": "100",
            "v": "20",
        },
    }
    c = closed_minute("BTCUSDT", d, B + M + 1)
    kline = cast(dict[str, object], d["k"])
    assert c and c.confirmed and c.closed == instant(B + M)
    assert closed_minute("BTCUSDT", {**d, "k": {**kline, "x": False}}, B + M + 1) is None
    for k, v in (("x", 1), ("i", "3m"), ("v", "NaN")):
        with pytest.raises(ValueError):
            closed_minute("BTCUSDT", {**d, "k": {**kline, k: v}}, B + M + 1)


@pytest.mark.parametrize("mode", ["running", "paused", "shadow", "quote_gap"])
async def test_new_evidence_preserves_ledger_and_opens_only_after_account_gates(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    monkeypatch.setattr(get_settings(), "event_shock_paper_enabled", True)
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    run = build_run(SimulationSettings(), instant(B), "strong")
    session.add(run)
    await session.commit()
    engine = warm()
    (setup,) = engine.push(shock(), B + M + 100)
    await formal.record_candidate(session, setup, B + M + 100)
    row = await session.scalar(select(ShockRequest))
    assert row and row.status == "setup" and row.evidence["request_basis"] == "not_requested"
    assert await session.scalar(select(SimulationBet)) is None
    (entry,) = [x for x in engine.push(confirm(), B + 2 * M + 100) if x.phase == "entry"]
    at = B + 2 * M + 1500
    if mode in ("paused", "shadow"):
        run.status = "paused"
        run.manual_shadow_at = instant(B) if mode == "shadow" else None
        await session.commit()
    tick = Tick(Decimal("98.9"), at, at)
    quote = Snapshot(tick, tick, B + 2 * M, 98.85, 98.95, 98.85, 98.95, mode != "quote_gap")
    accepted = await formal.reserve(
        session, entry.alert(quote), quote, at, strategy=entry.evidence()
    )
    assert accepted == (mode in ("running", "shadow"))
    assert not await formal.reserve(
        session, entry.alert(quote), quote, at, strategy=entry.evidence()
    )
    await formal.record_candidate(session, setup, at + 1)
    await session.refresh(row)
    assert row.status == (
        {"paused": "manual_pause", "quote_gap": "quote_gap"}.get(mode, "requested")
    )
    assert row.evidence["first_observed_at"] == instant(B + M + 100).isoformat()
    if mode in ("running", "shadow"):
        target = B + 2 * M + 2000
        await formal.touch(session, "BTCUSDT", Tick(Decimal("98.9"), target, target), target)
    totals = await method_totals(session, run.id)
    assert totals[0].strategy == REVERSAL
    assert totals[0].total == (1 if mode == "running" else 0)
    assert run.current_bankroll == Decimal(10000)
    if mode == "running":
        bet = await session.scalar(select(SimulationBet))
        assert bet and bet.assessment["entry_rule"] == REVERSAL
        assert bet.assessment["strategy"] == entry.evidence()
        assert totals[0].pending == 1 and totals[0].win_rate is None


async def test_restart_ends_unrequested_setup_without_releasing_an_order(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    run = build_run(SimulationSettings(), instant(B), "strong")
    session.add(run)
    await session.commit()
    model = warm()
    (setup,) = model.push(shock(), B + M + 100)
    await formal.record_candidate(session, setup, B + M + 100)
    assert await formal.interrupt_setups(session, B + M + 1000) == 1
    assert await formal.interrupt_setups(session, B + M + 2000) == 0
    row = await session.scalar(select(ShockRequest))
    assert row and row.status == "restart_gap"
    assert run.current_bankroll == 10000 and run.total_bets == 0
    assert row.evidence["request_basis"] == "not_requested"


@pytest.mark.parametrize("horizon", [10, 30])
@pytest.mark.parametrize("result", ["win", "loss", "tie", "missing"])
async def test_versioned_settlement_and_postcommit_broadcast(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, horizon: int, result: str
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    monkeypatch.setattr(get_settings(), "event_shock_paper_enabled", True)
    monkeypatch.setattr(get_settings(), "signal_broadcast_enabled", True)
    publish = AsyncMock()
    monkeypatch.setattr(formal, "publish_qualified", publish)
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    run = build_run(SimulationSettings(), instant(B), "strong")
    session.add(run)
    await session.commit()
    model = warm(trending=horizon == 30)
    if horizon == 10:
        model.push(shock(), B + M + 100)
        (entry,) = [x for x in model.push(confirm(), B + 2 * M + 100) if x.phase == "entry"]
    else:
        opening = 111.99
        events: list[Candidate] = []
        for i, close in enumerate((111.9, 111.8, 111.65, 111.5, 111.6, 111.72)):
            events.extend(model.push(bar(B + i * M, opening, close, 1), B + (i + 1) * M + 100))
            opening = close
        (entry,) = [x for x in events if x.phase == "entry" and x.rule == PULLBACK]
    ms = entry.confirm_ms + 1500
    price = Decimal(str(entry.close))
    quote = Snapshot(
        Tick(price, ms, ms),
        Tick(price, ms, ms),
        entry.confirm_ms,
        float(price),
        float(price),
        float(price),
        float(price),
        True,
    )
    assert await formal.reserve(session, entry.alert(quote), quote, ms, strategy=entry.evidence())
    target = entry.confirm_ms + 2000
    await formal.touch(session, "BTCUSDT", Tick(price, target, target), target)
    publish.assert_awaited_once()
    assert not session.in_transaction()
    event = publish.await_args
    assert event is not None
    assert event.args[0][0].message.data.score == "0"
    signal = await session.get(EventShadowSignal, UUID(event.args[0][0].message.data.id))
    assert signal is not None
    # SQLite numeric round trips are floats; compare its persisted reference for the tie fixture.
    price = signal.reference_price
    expires = target + horizon * M
    move = (
        Decimal("0.1") if result == "win" else Decimal("-0.1") if result == "loss" else Decimal(0)
    )
    await formal.touch(
        session,
        "BTCUSDT",
        None if result == "missing" else Tick(price + move, expires, expires),
        expires // M * M + 2 * M if result == "missing" else expires,
        expiry=instant(expires) if result == "missing" else None,
        finalize_expired=result == "missing",
    )
    totals = await method_totals(session, run.id)
    stats = next(x for x in totals if x.horizon == horizon)
    assert (stats.total, stats.pending) == (1, 0)
    assert (stats.win, stats.loss, stats.void) == (
        int(result == "win"),
        int(result == "loss"),
        int(result in ("tie", "missing")),
    )
    assert (
        stats.net_pnl
        == {"win": Decimal(80), "loss": Decimal(-100), "tie": Decimal(0), "missing": Decimal(0)}[
            result
        ]
    )
    bet = await session.scalar(select(SimulationBet))
    assert bet is not None and bet.assessment["entry_rule"] == entry.rule
    if horizon == 30:
        evidence = cast(dict[str, object], bet.assessment["evidence"])
        assert evidence.get("trend_pullback") is True
        assert "rsi_extreme" not in evidence

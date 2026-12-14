"""Recovery acceptance on the disposable PostgreSQL integration stack."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.errors import AppError
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_rules import Result
from alpha_radar.event_contracts.strategy import Horizon
from alpha_radar.event_simulator import recovery
from alpha_radar.event_simulator.integration_verify import freeze, tick
from alpha_radar.event_simulator.models import SimulationDecision, SimulationSession
from alpha_radar.event_simulator.recovery_models import RecoveryBet, RecoveryEpisode
from alpha_radar.event_simulator.recovery_views import live_status, recovery_view
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import SimulationStats, frozen_assessment
from alpha_radar.event_simulator.schemas import Market, SimulationSettings
from alpha_radar.event_simulator.service import control_run, new_run, open_bet

AT = datetime(2026, 11, 16, 15, 45, tzinfo=UTC)


async def frozen(symbol: Market, horizon: Horizon, at: datetime, *, strong: bool = True) -> UUID:
    async with async_session_factory() as db:
        row = await freeze(db, symbol, horizon, "higher", at, strong=strong)
        await db.commit()
        return row.id


async def result(key: UUID, outcome: Result, at: datetime) -> None:
    async with async_session_factory() as db:
        row = await db.get(EventShadowSignal, key)
        assert row is not None
        row.result = outcome
        row.settled_at = at
        row.settled_price = (
            Decimal(101 if outcome == "win" else 99) if outcome in ("win", "loss") else None
        )
        await db.commit()


async def verify_recovery(prior: UUID) -> None:
    async with async_session_factory() as db:
        run = await new_run(db, SimulationSettings(), prior, at=AT - timedelta(seconds=1))
        run_id = run.id
        switch = await recovery.activate(db, run_id, at=AT - timedelta(microseconds=1))
        again = await recovery.activate(db, run_id, at=AT)
        assert switch.activated_at == again.activated_at
        assert switch.opening_bankroll == Decimal(10000)

    btc = await frozen("BTCUSDT", 10, AT)
    eth = await frozen("ETHUSDT", 10, AT)
    long = await frozen("BTCUSDT", 30, AT)
    # Simulate pre-upgrade exposure so the existing draining path still gets exercised.
    async with async_session_factory() as db:
        run = await db.get(SimulationSession, run_id)
        assert run
        stats = SimulationStats.model_validate(run.stats)
        for key in (btc, eth, long):
            signal = await db.get(EventShadowSignal, key)
            assert signal
            assessment = frozen_assessment(signal)
            assert assessment
            bet = open_bet(run, SimulationSettings(), signal, assessment, AT)
            db.add(bet)
            stats.opened(bet)
            run.total_bets += 1
            db.add(
                SimulationDecision(
                    simulation_session_id=run_id,
                    event_signal_id=key,
                    symbol=signal.symbol,
                    horizon_minutes=signal.horizon_minutes,
                    reason="opened",
                    decided_at=AT,
                )
            )
        run.stats = stats.model_dump(mode="json")
        await db.commit()
    expired = AT + timedelta(minutes=10)
    for key in (btc, eth):
        await result(key, "loss", expired)
    assert (await tick(expired))["settled"] == 2
    draining_at = expired + timedelta(minutes=1)
    skipped = await frozen("BTCUSDT", 10, draining_at)
    assert (await tick(draining_at))["opened"] == 0
    async with async_session_factory() as db:
        run = await db.get(SimulationSession, run_id)
        assert run and run.risk_loss_count == 2
        episode = await recovery.active_episode(db, run_id)
        assert episode and episode.shadow_started_at is None
        assert (await live_status(db, [skipped])) == ("draining", {skipped: "recovery_draining"})

    drained = AT + timedelta(minutes=30)
    queued = await frozen("BTCUSDT", 10, drained - timedelta(seconds=15))
    on_boundary = await frozen("ETHUSDT", 10, drained)
    await result(long, "win", drained)
    transition = await tick(drained)
    assert (transition["settled"], transition["shadow_opened"]) == (1, 0)
    async with async_session_factory() as db:
        run = await db.get(SimulationSession, run_id)
        assert run and run.risk_loss_count == 0
        episode = await recovery.active_episode(db, run_id)
        assert episode and episode.ended_at is None and episode.shadow_started_at == drained
        assert await live_status(db, [skipped, queued, on_boundary]) == (
            "shadow",
            {skipped: "recovery_draining", queued: "before_shadow", on_boundary: "before_shadow"},
        )
        balance, peak, drawdown = run.current_bankroll, run.max_bankroll, run.max_drawdown
        stats = SimulationStats.model_validate(run.stats).overall
    assert balance == Decimal(9880)

    first_at = drained + timedelta(minutes=1)
    first = await frozen("BTCUSDT", 10, first_at)
    simultaneous = await frozen("ETHUSDT", 10, first_at)
    make_shadow = recovery.open_shadow

    def invalid_stake(
        run: SimulationSession,
        settings: SimulationSettings,
        episode: RecoveryEpisode,
        signal: EventShadowSignal,
        now: datetime,
    ) -> RecoveryBet:
        bet = make_shadow(run, settings, episode, signal, now)
        bet.hypothetical_stake = Decimal(0)
        return bet

    with patch.object(recovery, "open_shadow", invalid_stake):
        try:
            await tick(first_at)
        except IntegrityError:
            pass
        else:
            raise AssertionError("Expected the database to reject zero-stake shadow orders")
    async with async_session_factory() as db:
        assert await recovery.pending_shadow(db, run_id) is None
        assert await db.get(SimulationDecision, (run_id, first)) is None
        assert await db.get(SimulationDecision, (run_id, simultaneous)) is None

    concurrent = await asyncio.gather(tick(first_at), tick(first_at))
    assert sum(item["shadow_opened"] for item in concurrent) == 1
    async with async_session_factory() as db:
        shadow = await recovery.pending_shadow(db, run_id)
        assert shadow is not None
        winner = min(first, simultaneous)
        assert shadow.event_signal_id == winner
        mode, decisions = await live_status(db, [first, simultaneous])
        assert mode == "shadow"
        assert decisions[winner] == "shadow_opened"
        assert set(decisions.values()) == {"shadow_opened", "recovery_pending"}
        assert shadow.hypothetical_stake == Decimal("98.80")
        assert not await SimulatorRepository(db).active(run_id)
    first_expiry = first_at + timedelta(minutes=10)
    assert (await tick(first_expiry))["shadow_settled"] == 0
    await result(winner, "loss", first_expiry)
    assert (await tick(first_expiry))["shadow_settled"] == 1
    async with async_session_factory() as db:
        assert await recovery.active_episode(db, run_id) is not None

    second_at = first_expiry + timedelta(minutes=1)
    second = await frozen("BTCUSDT", 10, second_at)
    await tick(second_at)
    second_expiry = second_at + timedelta(minutes=10)
    await result(second, "missing", second_expiry)
    assert (await tick(second_expiry))["shadow_settled"] == 1
    async with async_session_factory() as db:
        assert await recovery.active_episode(db, run_id) is not None

    third_at = second_expiry + timedelta(minutes=1)
    third = await frozen("BTCUSDT", 10, third_at)
    await tick(third_at)
    third_expiry = third_at + timedelta(minutes=10)
    async with async_session_factory() as db:
        await control_run(db, run_id, running=False, at=third_at + timedelta(seconds=1))
    await result(third, "win", third_expiry)
    assert (await tick(third_expiry))["shadow_settled"] == 1
    async with async_session_factory() as db:
        current = await db.get(SimulationSession, run_id)
        assert current and current.status == "paused"
        assert SimulationStats.model_validate(current.stats).overall == stats
        assert (current.current_bankroll, current.max_bankroll, current.max_drawdown) == (
            balance,
            peak,
            drawdown,
        )
        assert current.risk_loss_count == 0 and current.cooldown_until is None
        assert (current.total_bets, current.settled_bets) == (3, 3)
        assert await recovery.active_episode(db, run_id) is None
        switch = await recovery.activate(db, run_id, at=third_expiry)
        view = await recovery_view(db, current, switch)
        assert view is not None
        assert (view.totals.wins, view.totals.losses, view.totals.voids) == (1, 1, 1)
        assert view.totals.hypothetical_pnl == Decimal("-19.76")
        assert view.recovery_count == 1
        assert switch.recovered_at == third_expiry
        episodes = list(
            await db.scalars(
                select(RecoveryEpisode).where(RecoveryEpisode.simulation_session_id == run_id)
            )
        )
        assert len(episodes) == 1
        assert episodes[0].recovery_bet_id is not None
        assert await db.get(RecoveryBet, episodes[0].recovery_bet_id) is not None

        await control_run(db, run_id, running=True, at=third_expiry + timedelta(seconds=1))
        normal_at = third_expiry + timedelta(minutes=1)
        resumed_signal = await frozen("ETHUSDT", 10, normal_at)
        assert (await tick(normal_at))["opened"] == 1
        active = await SimulatorRepository(db).active(run_id)
        assert len(active) == 1 and active[0].event_signal_id == resumed_signal
        assert active[0].risk_version == switch.version

        next_at = normal_at + timedelta(minutes=1)
        next_run = await new_run(db, SimulationSettings(), run_id, at=next_at)
        normal_expiry = normal_at + timedelta(minutes=10)
        await result(resumed_signal, "win", normal_expiry)
        assert (await tick(normal_expiry))["settled"] == 1
        await db.refresh(current)
        assert current.status == "archived" and current.settled_bets == 4
        assert current.current_bankroll == balance + Decimal("79.04")
        await db.refresh(next_run)
        assert next_run.current_bankroll == Decimal(10000)
        activation_at = normal_expiry + timedelta(seconds=1)
        old_cooldown = activation_at + timedelta(hours=1)
        next_run.cooldown_until = old_cooldown
        await db.commit()
        resumed = await recovery.activate(db, next_run.id, at=activation_at)
        assert resumed.opening_cooldown_until == old_cooldown
        inherited = await recovery.active_episode(db, next_run.id)
        assert inherited and inherited.trigger_reason == "legacy_cooldown"
        assert next_run.cooldown_until is None
        final_at = datetime(2026, 11, 17, tzinfo=UTC)
        await tick(final_at)
        await db.refresh(inherited)
        assert inherited.ended_at is None
        await new_run(db, SimulationSettings(), next_run.id, at=final_at + timedelta(minutes=1))
        await db.refresh(inherited)
        assert inherited.end_reason == "session_archived"

    print("PostgreSQL shadow recovery ordering, concurrency and bankroll isolation passed.")


async def verify_manual_controls() -> None:
    start = AT + timedelta(days=2)
    async with async_session_factory() as db:
        prior = await SimulatorRepository(db).current()
        assert prior is not None
        run = await new_run(db, SimulationSettings(), prior.id, at=start - timedelta(seconds=1))
        run_id = run.id

    formal = await frozen("BTCUSDT", 10, start)
    assert (await tick(start))["opened"] == 1
    pause_at = start + timedelta(seconds=1)
    async with async_session_factory() as db:
        await control_run(db, run_id, running=False, at=pause_at)
        try:
            await new_run(db, SimulationSettings(), run_id, at=pause_at)
        except AppError as exc:
            assert exc.code == "simulation_resume_required"
        else:
            raise AssertionError("New sessions cannot bypass a manual stop")

    paused = await frozen("ETHUSDT", 10, start + timedelta(minutes=1))
    expiry = start + timedelta(minutes=10)
    await result(formal, "win", expiry)
    after_pause = await tick(expiry)
    assert (after_pause["opened"], after_pause["shadow_opened"], after_pause["settled"]) == (
        0,
        0,
        1,
    )
    async with async_session_factory() as db:
        run = await db.get(SimulationSession, run_id)
        assert run and run.status == "paused" and run.manual_shadow_at is None
        decision = await db.get(SimulationDecision, (run_id, paused))
        assert decision and decision.reason == "simulation_paused"
        formal_stats = SimulationStats.model_validate(run.stats).overall
        balance = run.current_bankroll
        assert balance == Decimal(10080)

    manual_at = expiry + timedelta(minutes=1)
    old = await frozen("BTCUSDT", 10, manual_at - timedelta(seconds=1))
    async with async_session_factory() as db:
        await control_run(db, run_id, running=False, shadow=True, at=manual_at)
    await engine.dispose()  # A new pool must read the stored control state.
    ordinary_at = manual_at + timedelta(seconds=1)
    ordinary = await frozen("ETHUSDT", 10, ordinary_at, strong=False)
    concurrent = await asyncio.gather(tick(ordinary_at), tick(ordinary_at))
    assert sum(item["opened"] for item in concurrent) == 0
    assert sum(item["shadow_opened"] for item in concurrent) == 1
    async with async_session_factory() as db:
        run = await db.get(SimulationSession, run_id)
        assert run and run.status == "paused" and run.manual_shadow_at == manual_at
        decision = await db.get(SimulationDecision, (run_id, old))
        assert decision and decision.reason == "before_shadow"
        pending = await recovery.pending_shadow(db, run_id)
        assert pending and pending.event_signal_id == ordinary and pending.episode_id is None

    ordinary_expiry = ordinary_at + timedelta(minutes=10)
    await result(ordinary, "win", ordinary_expiry)
    assert (await tick(ordinary_expiry))["shadow_settled"] == 1
    async with async_session_factory() as db:
        run = await db.get(SimulationSession, run_id)
        assert run and run.status == "paused"
        assert SimulationStats.model_validate(run.stats).overall == formal_stats
        assert run.manual_shadow_at == manual_at and run.current_bankroll == balance
        view = await recovery_view(db, run, None)
        assert view and view.totals.wins == 1 and view.history[0].manual
        assert view.recovery_count == 0
        switch = await recovery.activate(db, run_id, at=ordinary_expiry)
        episode = recovery.trigger(db, run, ordinary_expiry, "legacy_cooldown", None)
        await db.commit()
        episode_id = episode.id
        assert switch.recovered_at is None

    strong_at = ordinary_expiry + timedelta(minutes=1)
    strong = await frozen("BTCUSDT", 10, strong_at)
    assert (await tick(strong_at))["shadow_opened"] == 1
    strong_expiry = strong_at + timedelta(minutes=10)
    await result(strong, "win", strong_expiry)
    assert (await tick(strong_expiry))["shadow_settled"] == 1
    # Manual shadow wins must leave the underlying automatic episode in force.
    async with async_session_factory() as db:
        run = await db.get(SimulationSession, run_id)
        episode = await recovery.active_episode(db, run_id)
        assert run and run.manual_shadow_at == manual_at
        assert SimulationStats.model_validate(run.stats).overall == formal_stats
        assert episode and episode.id == episode_id and episode.ended_at is None
        await control_run(db, run_id, running=False, at=strong_expiry)
        assert run.status == "paused" and run.manual_shadow_at is None
    resumed_at = strong_expiry + timedelta(minutes=1)
    before_resume = await frozen("ETHUSDT", 10, resumed_at - timedelta(seconds=1))
    async with async_session_factory() as db:
        await control_run(db, run_id, running=True, at=resumed_at)
    assert (await tick(resumed_at))["shadow_opened"] == 0
    async with async_session_factory() as db:
        decision = await db.get(SimulationDecision, (run_id, before_resume))
        assert decision and decision.reason == "simulation_paused"
        assert await live_status(db, []) == ("normal", {})
        episode = await db.get(RecoveryEpisode, episode_id)
        assert episode and episode.end_reason == "manual_resume"
    formal_at = resumed_at + timedelta(minutes=1)
    normal_signal = await frozen("ETHUSDT", 10, formal_at)
    assert (await tick(formal_at))["opened"] == 1
    formal_expiry = formal_at + timedelta(minutes=10)
    await result(normal_signal, "win", formal_expiry)
    assert (await tick(formal_expiry))["settled"] == 1
    ready_at = formal_expiry + timedelta(minutes=1)
    fresh = await frozen("BTCUSDT", 10, ready_at)
    assert (await tick(ready_at))["opened"] == 1
    async with async_session_factory() as db:
        assert await live_status(db, []) == ("normal", {})
        active = await SimulatorRepository(db).active(run_id)
        assert len(active) == 1 and active[0].event_signal_id == fresh

    print("PostgreSQL manual pause, shadow, persistence and resume passed.")


async def verify() -> None:
    settings = get_settings()
    if settings.app_env == "production" or settings.market_data_provider != "mock":
        raise RuntimeError("This fixture requires the disposable mock-provider database.")
    try:
        async with async_session_factory() as db:
            prior = await SimulatorRepository(db).current()
            assert prior is not None, "Run the paper integration fixture first"
            prior_id = prior.id
        await verify_recovery(prior_id)
        await verify_manual_controls()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(verify())

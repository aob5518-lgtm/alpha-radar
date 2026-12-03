"""Exercise an isolated production backup with both versions of the paper simulator."""

import argparse
import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select, text

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.errors import AppError
from alpha_radar.event_simulator import recovery
from alpha_radar.event_simulator.integration_verify import tick
from alpha_radar.event_simulator.models import SimulationBet
from alpha_radar.event_simulator.recovery_models import (
    FIXED_COOLDOWN,
    SHADOW_RECOVERY,
    RecoveryBet,
)
from alpha_radar.event_simulator.recovery_verify import frozen, result
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import SimulationStats
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.event_simulator.service import control_run, new_run

SCENARIOS = ("fixed", "activated", "draining", "shadow")


async def prepare(scenario: str) -> None:
    at = datetime(2021, 2, 1 + SCENARIOS.index(scenario), 0, 0, tzinfo=UTC)
    # Force the old worker to write a conflicting fixed cooldown after two losses.
    settings = SimulationSettings(max_consecutive_losses=2)
    async with async_session_factory() as db:
        previous = await SimulatorRepository(db).current()
        run = await new_run(db, settings, previous.id if previous else None, at=at)
        run_id = run.id
        if scenario != "fixed":
            await recovery.activate(db, run_id, at=at)

    opened = at + timedelta(minutes=1)
    btc = await frozen("BTCUSDT", 10, opened)
    eth = await frozen("ETHUSDT", 10, opened) if scenario != "fixed" else None
    long = await frozen("BTCUSDT", 30, opened) if scenario == "draining" else None
    assert (await tick(opened))["opened"] == 1 + int(eth is not None) + int(
        long is not None
    )
    expiry = opened + timedelta(minutes=10)
    await result(btc, "win" if scenario == "fixed" else "loss", expiry)
    if scenario == "activated":
        assert eth is not None
        assert (await tick(expiry))["settled"] == 1
        await result(eth, "loss", expiry)
    if scenario in ("draining", "shadow"):
        assert eth is not None
        await result(eth, "loss", expiry)
        assert (await tick(expiry))["settled"] == 2
        if long:
            await result(long, "win", opened + timedelta(minutes=30))
        else:
            shadow_at = expiry + timedelta(minutes=1)
            losing_shadow = await frozen("BTCUSDT", 10, shadow_at)
            assert (await tick(shadow_at))["shadow_opened"] == 1
            shadow_expiry = shadow_at + timedelta(minutes=10)
            await result(losing_shadow, "loss", shadow_expiry)
            assert (await tick(shadow_expiry))["shadow_settled"] == 1
            next_shadow_at = shadow_expiry + timedelta(minutes=1)
            winning_shadow = await frozen("BTCUSDT", 10, next_shadow_at)
            assert (await tick(next_shadow_at))["shadow_opened"] == 1
            await result(winning_shadow, "win", next_shadow_at + timedelta(minutes=10))

    async with async_session_factory() as db:
        await recovery.rollback(db, run_id, reconcile=False)
    print(run_id)


async def verify(scenario: str) -> None:
    expected = {
        "fixed": [("win", 80, 10080)],
        "activated": [("loss", -100, 9900), ("loss", -100, 9800)],
        "draining": [("loss", -100, 9900), ("loss", -100, 9800), ("win", 80, 9880)],
        "shadow": [("loss", -100, 9900), ("loss", -100, 9800)],
    }[scenario]
    async with async_session_factory() as db:
        assert (
            await db.scalar(text("SELECT version_num FROM alembic_version"))
            == "20261203_0018"
        )
        run = await SimulatorRepository(db).current()
        assert run is not None and run.status == "paused"
        run_id = run.id
        bets = list(
            await db.scalars(
                select(SimulationBet)
                .where(SimulationBet.simulation_session_id == run_id)
                .order_by(SimulationBet.settlement_sequence)
            )
        )
        assert (run.total_bets, run.settled_bets) == (len(expected), len(expected))
        assert [(b.status, b.net_pnl, b.bankroll_after) for b in bets] == expected
        assert [b.settlement_sequence for b in bets] == list(
            range(1, len(expected) + 1)
        )
        assert [b.bankroll_before for b in bets] == [
            10000,
            *(row[2] for row in expected[:-1]),
        ]
        assert all(
            b.risk_version
            == (FIXED_COOLDOWN if scenario == "fixed" else SHADOW_RECOVERY)
            for b in bets
        )
        stats = SimulationStats.model_validate(run.stats).overall
        assert (stats.wins, stats.losses, stats.voids) == (
            sum(r[0] == "win" for r in expected),
            sum(r[0] == "loss" for r in expected),
            0,
        )
        assert (stats.winning_pnl, stats.losing_pnl) == (
            sum(max(0, r[1]) for r in expected),
            -sum(min(0, r[1]) for r in expected),
        )
        assert run.current_bankroll == Decimal(expected[-1][2])
        last_bet_id = bets[-1].id
        day_start_bankroll = run.day_start_bankroll
        episode = await recovery.active_episode(db, run_id)
        episode_id = episode.id if episode else None
        pending = await recovery.pending_shadow(db, run_id)
        pending_id = pending.id if pending else None
        if scenario == "activated":
            assert (
                episode is None
                and run.cooldown_until is not None
                and run.risk_loss_count == 0
            )
        if scenario == "draining":
            assert episode and episode.shadow_started_at is None
        if scenario == "shadow":
            assert episode and episode.shadow_started_at is not None and pending
            history = list(
                await db.scalars(
                    select(RecoveryBet)
                    .where(RecoveryBet.simulation_session_id == run_id)
                    .order_by(RecoveryBet.created_at)
                )
            )
            assert [bet.status for bet in history] == ["loss", "active"]
        if scenario != "fixed":
            for action in (
                lambda: control_run(db, run_id, running=True),
                lambda: new_run(db, SimulationSettings(), run_id),
            ):
                try:
                    await action()
                except AppError as exc:
                    assert exc.code == "recovery_reconciliation_required"
                    await db.rollback()
                else:
                    raise AssertionError(
                        "Resume and session replacement must be blocked"
                    )
            assert not any((await tick(datetime.now(UTC))).values())

    async with async_session_factory() as db:
        await recovery.rollback(db, run_id, reconcile=True)
        await recovery.rollback(db, run_id, reconcile=True)
        restored = await SimulatorRepository(db).current()
        assert (
            restored and restored.status == "paused" and restored.cooldown_until is None
        )
        assert restored.risk_loss_count == (
            2 if scenario in ("activated", "shadow") else 0
        )
        restored_episode = await recovery.active_episode(db, run_id)
        if scenario == "activated":
            assert restored_episode and restored_episode.trigger_bet_id == last_bet_id
        elif episode_id is not None:
            assert restored_episode and restored_episode.id == episode_id
        else:
            assert restored_episode is None
    now = datetime.now(UTC)
    upgraded = await tick(now)
    repeat = await tick(now)
    assert (
        upgraded["opened"]
        == upgraded["settled"]
        == repeat["opened"]
        == repeat["settled"]
        == 0
    )
    assert (
        upgraded["shadow_settled"] == int(scenario == "shadow")
        and repeat["shadow_settled"] == 0
    )
    async with async_session_factory() as db:
        restored = await SimulatorRepository(db).current()
        assert (
            restored
            and restored.status == "paused"
            and restored.total_bets == len(expected)
        )
        assert restored.current_bankroll == Decimal(expected[-1][2])
        assert restored.day_start_bankroll == day_start_bankroll
        assert restored.stats["overall"] == stats.model_dump(mode="json")
        if pending_id is not None:
            settled = await db.get(RecoveryBet, pending_id)
            assert (
                settled
                and settled.status == "win"
                and settled.hypothetical_pnl == Decimal("78.40")
            )
            assert (
                await recovery.active_episode(db, run_id) is None
                and restored.risk_loss_count == 0
            )
        elif scenario in ("activated", "draining"):
            assert await recovery.active_episode(db, run_id) is not None
    print(scenario, "verified old ledger", expected, "and paused re-upgrade")


async def main(action: str, scenario: str) -> None:
    settings = get_settings()
    if (
        settings.app_env != "test"
        or not settings.database_url.startswith("postgresql+asyncpg://radar_verify:")
        or not settings.database_url.endswith("@pg/radar_verify")
    ):
        raise RuntimeError("Only run these fixtures on the private backup clone")
    try:
        await (prepare(scenario) if action == "prepare" else verify(scenario))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "verify"))
    parser.add_argument("scenario", choices=SCENARIOS)
    args = parser.parse_args()
    asyncio.run(main(args.action, args.scenario))

"""Exercise a real PostgreSQL boundary on the disposable integration database."""

import asyncio
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.event_contracts.shadow_rules import SETTLEMENT_VERSION, VERSION
from alpha_radar.event_reviews.models import WarningFact
from alpha_radar.event_reviews.periods import Period, midnight
from alpha_radar.event_reviews.service import review
from alpha_radar.event_simulator.integration_verify import freeze
from alpha_radar.event_simulator.models import SimulationSession
from alpha_radar.event_simulator.recovery_models import (
    FIXED_COOLDOWN,
    SHADOW_RECOVERY,
    RecoveryEpisode,
    RecoverySwitch,
)
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import SimulationStats, frozen_assessment
from alpha_radar.event_simulator.schemas import VERSION as PAPER_VERSION
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.event_simulator.service import open_bet, settle_bet


async def verify() -> None:
    settings = get_settings()
    if settings.app_env == "production" or settings.market_data_provider != "mock":
        raise RuntimeError("This fixture requires the disposable mock-provider database.")
    boundary = midnight(date(2026, 6, 1))  # Simultaneous Monday and month boundary.
    opened = boundary - timedelta(minutes=2)
    stopped = opened + timedelta(seconds=30)
    closed = boundary + timedelta(minutes=8)
    try:
        async with async_session_factory() as db:
            paper = SimulationSettings()
            started = opened - timedelta(days=1)
            other = await SimulatorRepository(db).current()
            assert other is not None
            other.status = "archived"  # The fixture rolls back this temporary change.
            await db.flush()
            run = SimulationSession(
                status="paused",
                started_at=started,
                created_at=started,
                stopped_at=stopped,
                accept_after=started,
                starting_bankroll=paper.starting_bankroll,
                current_bankroll=paper.starting_bankroll,
                max_bankroll=paper.starting_bankroll,
                max_drawdown=Decimal(0),
                day=started.date(),
                day_start_bankroll=paper.starting_bankroll,
                risk_loss_count=0,
                strategy_version=PAPER_VERSION,
                signal_version=VERSION,
                settlement_version=SETTLEMENT_VERSION,
                settings_snapshot=paper.model_dump(mode="json"),
                stats=SimulationStats().model_dump(mode="json"),
                settled_bets=0,
                total_bets=1,
            )
            db.add(run)
            await db.flush()
            signal = await freeze(db, "BTCUSDT", 10, "higher", opened)
            assessment = frozen_assessment(signal)
            assert assessment is not None
            bet = open_bet(run, paper, signal, assessment, opened)
            db.add(bet)
            db.add(
                WarningFact(
                    warning_id=uuid4(),
                    market_instrument_id=signal.market_instrument_id,
                    symbol="BTCUSDT",
                    horizon_minutes=10,
                    direction="lower",
                    strategy_version=VERSION,
                    episode_at=opened - timedelta(minutes=5),
                    score=70,
                    as_of=opened - timedelta(minutes=1),
                    first_observed_at=opened - timedelta(minutes=1),
                    expires_at=opened + timedelta(minutes=1),
                )
            )
            await freeze(db, "ETHUSDT", 30, "lower", stopped + timedelta(seconds=30))
            signal.result, signal.settled_at, signal.settled_price = "win", closed, Decimal(101)
            assert settle_bet(run, bet, signal, closed)
            await db.flush()
            observed = closed + timedelta(seconds=1)
            paused, _ = await review(db, run.id, "weekly", date(2026, 5, 31), at=observed)
            assert paused.signal_scope_until == paused.warnings.observed_through == observed
            assert paused.signal_quality.total == 2 and paused.signal_quality.paper_wins == 1
            assert paused.warnings.observing == 1 and paused.warnings.truncated == 0
            run.status = "archived"
            await db.flush()
            other_report, _ = await review(db, other.id, "daily", date(2026, 6, 1), at=observed)
            assert other_report.session.id != run.id and other_report.performance.settled == 0
            periods: tuple[Period, ...] = ("daily", "weekly", "monthly")
            for period in periods:
                before, _ = await review(db, run.id, period, date(2026, 5, 31), at=observed)
                after, _ = await review(db, run.id, period, date(2026, 6, 1), at=observed)
                assert (before.performance.opened, before.performance.settled) == (1, 0)
                assert before.performance.pending == 1 and before.performance.net_pnl == 0
                assert (after.performance.opened, after.performance.settled) == (0, 1)
                assert after.performance.pending == 0 and after.performance.net_pnl == 80
                assert before.performance.closing == after.performance.opening == 10000
                assert after.performance.closing == 10080
                assert after.signal_quality.total == 0 and before.signal_quality.total == 1
                assert before.signal_quality.resolved == before.signal_quality.paper_wins == 1
                assert before.signal_scope_until == before.warnings.observed_through == stopped
                assert before.observed_through == after.observed_through == observed > closed
                assert before.cutoff == boundary and after.cutoff == observed
                assert before.warnings.truncated == 1 and before.warnings.observing == 0
                assert before.warnings.unconverted == 0 and before.warnings.conversion_rate is None
                assert after.warnings.count is None
            recovered = boundary - timedelta(minutes=2)
            run.stopped_at = boundary + timedelta(minutes=30)
            recovery = RecoverySwitch(
                simulation_session_id=run.id,
                activated_at=started,
                previous_version=FIXED_COOLDOWN,
                version=SHADOW_RECOVERY,
                opening_bankroll=Decimal(10000),
                opening_bet_count=0,
                opening_active_bets=[],
                opening_loss_count=0,
            )
            db.add(recovery)
            await db.flush()
            db.add_all(
                [
                    RecoveryEpisode(
                        simulation_session_id=run.id,
                        version=SHADOW_RECOVERY,
                        triggered_at=recovered - timedelta(minutes=12),
                        trigger_reason="loss_streak",
                        trigger_loss_count=2,
                        ended_at=recovered - timedelta(minutes=10),
                        end_reason="shadow_win",
                    ),
                    RecoveryEpisode(
                        simulation_session_id=run.id,
                        version=SHADOW_RECOVERY,
                        triggered_at=recovered - timedelta(minutes=1),
                        trigger_reason="loss_streak",
                        trigger_loss_count=2,
                        ended_at=recovered,
                        end_reason="shadow_win",
                    ),
                ],
            )
            for index in range(3):
                at = boundary + timedelta(minutes=1 + index * 12)
                later_signal = await freeze(
                    db, "ETHUSDT" if index == 2 else "BTCUSDT", 10, "higher", at
                )
                later_assessment = frozen_assessment(later_signal)
                assert later_assessment is not None
                later_bet = open_bet(run, paper, later_signal, later_assessment, at)
                later_bet.risk_version = SHADOW_RECOVERY
                db.add(later_bet)
                if index == 0:
                    expiry = at + timedelta(minutes=10)
                    later_signal.result, later_signal.settled_at = "win", expiry
                    later_signal.settled_price = Decimal(101)
                    assert settle_bet(run, later_bet, later_signal, expiry)
            db.add(
                RecoveryEpisode(
                    simulation_session_id=run.id,
                    version=SHADOW_RECOVERY,
                    triggered_at=boundary + timedelta(minutes=20),
                    trigger_reason="loss_streak",
                    trigger_loss_count=2,
                )
            )
            await db.flush()
            for period in periods:
                anchor = date(2026, 5, 31)
                early, _ = await review(db, run.id, period, anchor, at=boundary)
                assert early.recovery and early.recovery.first.net_pnl is None
                assert early.recovery.recoveries_without_orders == 2
                pending_at = boundary + timedelta(minutes=2)
                pending, _ = await review(db, run.id, period, anchor, at=pending_at)
                assert pending.recovery and pending.recovery.first.pending == 1
                assert pending.recovery.first.net_pnl is None
                follow_at = boundary + timedelta(minutes=40)
                report, _ = await review(db, run.id, period, anchor, at=follow_at)
                follow = report.recovery
                assert follow and follow.follow_up_observed_through == follow_at
                assert (follow.recovered, follow.recoveries_without_orders) == (2, 1)
                assert follow.recoveries_with_fewer_than_three == 2
                assert (follow.first.samples, follow.first.wins, follow.first.net_pnl) == (
                    1,
                    1,
                    Decimal("80.64"),
                ), follow.first
                assert (follow.first_three.samples, follow.first_three.pending) == (2, 1)
                assert report.performance.net_pnl == 0 and report.performance.pending == 1
            await db.rollback()
        print("Day, Monday and month boundaries preserve opening, pending and settlement identity.")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(verify())

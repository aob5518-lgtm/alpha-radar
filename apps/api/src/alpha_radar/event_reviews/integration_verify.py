"""Exercise a real PostgreSQL boundary on the disposable integration database."""

import asyncio
from datetime import date, timedelta
from decimal import Decimal

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.event_contracts.shadow_rules import SETTLEMENT_VERSION, VERSION
from alpha_radar.event_reviews.periods import Period, midnight
from alpha_radar.event_reviews.service import review
from alpha_radar.event_simulator.integration_verify import freeze
from alpha_radar.event_simulator.models import SimulationSession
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
    closed = boundary + timedelta(minutes=8)
    try:
        async with async_session_factory() as db:
            paper = SimulationSettings()
            started = opened - timedelta(days=1)
            run = SimulationSession(
                status="archived",
                started_at=started,
                created_at=started,
                stopped_at=closed,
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
            signal.result, signal.settled_at, signal.settled_price = "win", closed, Decimal(101)
            assert settle_bet(run, bet, signal, closed)
            await db.flush()
            periods: tuple[Period, ...] = ("daily", "weekly", "monthly")
            for period in periods:
                before, _ = await review(db, run.id, period, date(2026, 5, 31), at=closed)
                after, _ = await review(
                    db, run.id, period, date(2026, 6, 1), at=closed + timedelta(seconds=1)
                )
                assert (before.performance.opened, before.performance.settled) == (1, 0)
                assert before.performance.pending == 1 and before.performance.net_pnl == 0
                assert (after.performance.opened, after.performance.settled) == (0, 1)
                assert after.performance.pending == 0 and after.performance.net_pnl == 80
                assert before.performance.closing == after.performance.opening == 10000
                assert after.performance.closing == 10080
                assert after.signal_quality.total == 0 and before.signal_quality.total == 1
            await db.rollback()
        print("Day, Monday and month boundaries preserve opening, pending and settlement identity.")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(verify())

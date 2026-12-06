"""Exercise AI review claims and order pagination on the disposable Compose ledger."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.event_reviews.ai_reports import (
    GeneratedReview,
    ReviewSections,
    ReviewUsage,
    default_day,
    generate,
    read,
)
from alpha_radar.event_reviews.periods import Period
from alpha_radar.event_simulator.history import history_page
from alpha_radar.event_simulator.integration_verify import freeze
from alpha_radar.event_simulator.recovery_models import RecoveryBet
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import frozen_assessment
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.event_simulator.service import open_bet, settle_bet


async def verify() -> None:
    settings = get_settings()
    if settings.app_env == "production" or settings.market_data_provider != "mock":
        raise RuntimeError("This fixture requires a disposable mock-provider database.")
    now = datetime.now(UTC)
    async with async_session_factory() as db:
        run = await SimulatorRepository(db).current()
        assert run is not None
        session_id = run.id
        config = SimulationSettings.model_validate(run.settings_snapshot)
        start = now - timedelta(hours=12)
        for i in range(23):
            at = start + timedelta(minutes=10 * i)
            signal = await freeze(db, "BTCUSDT", 10, "higher", at, strong=i % 2 == 0)
            assessment = frozen_assessment(signal)
            assert assessment is not None
            signal.result, signal.settled_price = "win", Decimal(101)
            settled_at = at + timedelta(minutes=10)
            signal.settled_at = settled_at
            if i < 22:
                bet = open_bet(run, config, signal, assessment, at)
                db.add(bet)
                assert settle_bet(run, bet, signal, settled_at)
            else:
                db.add(
                    RecoveryBet(
                        simulation_session_id=run.id,
                        event_signal_id=signal.id,
                        version="manual-shadow-v1",
                        created_at=at,
                        expiry_at=settled_at,
                        hypothetical_stake=Decimal(100),
                        payout_multiplier=Decimal("1.8"),
                        status="win",
                        settled_at=settled_at,
                        settlement_price=Decimal(101),
                        hypothetical_pnl=Decimal(80),
                    )
                )
            await db.flush()
        first = await history_page(db, run.id, 1, "all")
        second = await history_page(db, run.id, 2, "all")
        assert first.total == second.total and first.total >= 23
        assert len(first.items) == 20 and second.items
        assert set(row.id for row in first.items).isdisjoint(row.id for row in second.items)
        assert first.items[-1].created_at >= second.items[0].created_at
        shadow = await history_page(db, run.id, 1, "shadow")
        assert shadow.items[0].manual and shadow.items[0].bankroll_after is None
        ordinary = await history_page(db, run.id, 1, "ordinary")
        strong = await history_page(db, run.id, 1, "strong")
        assert ordinary.total >= 11 and all(75 <= row.score <= 84 for row in ordinary.items)
        assert strong.total >= 12 and all(85 <= row.score <= 100 for row in strong.items)
        await db.commit()

    provider = AsyncMock(
        return_value=GeneratedReview(
            model="disposable-test-model",
            usage=ReviewUsage(input_tokens=320, output_tokens=100),
            sections=ReviewSections(
                overall="整体表现",
                comparisons="对比",
                losses="失败证据不足",
                risk_and_recovery="影子盈亏独立",
                suggestions="继续积累样本",
            ),
        )
    )

    async def request(period: Period, attempt: int | None) -> str:
        async with async_session_factory() as db:
            return await generate(db, session_id, period, default_day(period, now), attempt)

    periods: tuple[Period, ...] = ("daily", "weekly", "monthly")
    with (
        patch("alpha_radar.event_reviews.ai_reports.config_ready", return_value=True),
        patch("alpha_radar.event_reviews.ai_reports.request_analysis", provider),
    ):
        for period in periods:
            assert sorted(await asyncio.gather(request(period, None), request(period, 0))) == [
                "ready",
                "skipped",
            ]
            assert await request(period, None) == "skipped"
            assert await request(period, 1) == "skipped"  # Manual cooldown.
            async with async_session_factory() as db:
                saved = await read(db, session_id, period, None, now)
                assert saved.state == "ready" and saved.closed and saved.attempt == 1
                assert saved.report and saved.report.usage
                assert saved.report.usage.input_tokens == 320
                assert saved.stats == saved.report.stats
        assert provider.await_count == 3
    print("PostgreSQL pagination, all 3 persistent reviews, and concurrent charge dedup verified.")


async def main() -> None:
    try:
        await verify()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())

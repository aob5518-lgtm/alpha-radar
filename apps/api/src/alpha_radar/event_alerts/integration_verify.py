"""Verify signal alert deduplication on the disposable PostgreSQL stack."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.event_alerts.models import PushDevice, SignalDelivery
from alpha_radar.event_alerts.service import active_feed, enqueue, history
from alpha_radar.event_simulator.integration_verify import freeze
from alpha_radar.event_simulator.models import SimulationBet, SimulationSession


async def fail_auxiliary_query(db: AsyncSession, _signal_ids: list[UUID]) -> None:
    # PostgreSQL marks this statement's transaction failed until the savepoint rolls back.
    await db.execute(text("SELECT 1 FROM disposable_missing_recovery_relation"))


async def verify() -> None:
    settings = get_settings()
    if settings.app_env == "production" or settings.market_data_provider != "mock":
        raise RuntimeError("Only run on the disposable mock stack")
    start = datetime.now(UTC)
    async with async_session_factory() as db:
        paper = await db.scalar(select(func.count()).select_from(SimulationBet))
        sessions = await db.scalar(select(func.count()).select_from(SimulationSession))
        assert paper and sessions, "Run the paper integration fixture first"
        assert await enqueue(db, start, False) == 0
        await db.commit()
        target = start + timedelta(seconds=1)
        first = await freeze(db, "BTCUSDT", 10, "higher", target)
        second = await freeze(db, "ETHUSDT", 30, "lower", target)
        await freeze(db, "ETHUSDT", 10, "higher", target, strong=False)
        db.add(
            PushDevice(
                id=uuid4(),
                endpoint="https://fcm.googleapis.com/fcm/send/disposable-ci",
                p256dh="p" * 87,
                auth="a" * 22,
                label="CI",
                locale="zh-CN",
                detailed=True,
                enabled=True,
                created_at=start,
            )
        )
        await db.commit()

    async def worker() -> int:
        async with async_session_factory() as db:
            queued = await enqueue(db, target, True)
            await db.commit()
            return queued

    assert sum(await asyncio.gather(worker(), worker())) == 2
    async with async_session_factory() as db:
        active = await active_feed(db, target, include_simulator=True)
        assert {row.signal_id for row in active.signals} == {first.id, second.id}
        with patch("alpha_radar.event_alerts.service.live_status", fail_auxiliary_query):
            degraded = await active_feed(db, target, include_simulator=True)
        assert degraded.signals == active.signals
        assert degraded.simulator_recovery == "unavailable" and not degraded.simulator_decisions
        assert await db.scalar(select(func.count()).select_from(SignalDelivery)) == 2
        assert not (await active_feed(db, target + timedelta(seconds=120))).signals
        assert all(row.expired for row in await history(db, target + timedelta(seconds=120)))
        assert await db.scalar(select(func.count()).select_from(SimulationBet)) == paper
        assert await db.scalar(select(func.count()).select_from(SimulationSession)) == sessions
    await engine.dispose()
    print(
        "Committed signals, concurrent outbox deduplication, expiry, and Paper retention verified."
    )


if __name__ == "__main__":
    asyncio.run(verify())

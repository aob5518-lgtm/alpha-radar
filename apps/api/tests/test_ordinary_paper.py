from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.assets.seed import seed_assets
from alpha_radar.event_alerts import tasks as alert_tasks
from alpha_radar.event_alerts.models import PushDevice, SignalAlert, SignalDelivery
from alpha_radar.event_alerts.service import enqueue
from alpha_radar.event_contracts.service import seed_indices
from alpha_radar.event_simulator.integration_verify import freeze
from alpha_radar.event_simulator.models import SimulationBet
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import SimulationStats, is_ordinary
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.event_simulator.service import new_run, process_tick
from alpha_radar.market_data.seed import seed_market_instruments

AT = datetime(2026, 12, 5, tzinfo=UTC)


async def test_parallel_paper_and_reminders(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    settings = SimulationSettings(starting_bankroll=Decimal("2000"), stake_percent=Decimal("1.25"))
    primary = await new_run(session, settings, None, at=AT - timedelta(hours=1))
    old = await freeze(session, "BTCUSDT", 10, "higher", AT - timedelta(minutes=1), strong=False)
    await session.commit()
    await enqueue(session, AT, False)
    await session.commit()
    await process_tick(session, at=AT, ordinary_enabled=True)

    signal_at = AT + timedelta(minutes=1)
    ordinary = await freeze(session, "BTCUSDT", 10, "higher", signal_at, strong=False)
    strong = await freeze(session, "ETHUSDT", 10, "lower", signal_at)
    unclosed = await freeze(session, "ETHUSDT", 30, "higher", signal_at, strong=False, closed=False)
    device_id = uuid4()
    session.add(
        PushDevice(
            id=device_id,
            endpoint="https://fcm.googleapis.com/fcm/send/disposable-fixture",
            p256dh="p" * 87,
            auth="a" * 22,
            label="Fixture",
            detailed=False,
            enabled=True,
            locale="zh-CN",
            created_at=AT,
        )
    )
    await session.commit()
    processed = await process_tick(session, at=signal_at, ordinary_enabled=True)
    assert processed["opened"] == processed["ordinary_opened"] == 1
    assert await enqueue(session, signal_at, True, ordinary_enabled=True) == 2
    await session.commit()
    assert await enqueue(session, signal_at, False, ordinary_enabled=True) == 0
    assert (await process_tick(session, at=signal_at, ordinary_enabled=True))[
        "ordinary_opened"
    ] == 0
    assert await session.get(SignalAlert, old.id) is None
    assert await session.get(SignalAlert, unclosed.id) is None
    assert set(await session.scalars(select(SignalAlert.signal_id))) == {ordinary.id, strong.id}

    send = AsyncMock(return_value="accepted")

    @asynccontextmanager
    async def fixture_session() -> AsyncIterator[AsyncSession]:
        yield session

    monkeypatch.setattr(alert_tasks, "send_push", send)
    monkeypatch.setattr(alert_tasks, "async_session_factory", fixture_session)
    await alert_tasks.dispatch(ordinary.id, device_id, signal_at)
    await alert_tasks.dispatch(ordinary.id, device_id, signal_at)
    send.assert_awaited_once()
    payload = send.call_args.args[1]
    assert payload["signal"] == str(ordinary.id) and "普通信号" in payload["title"]
    delivery = await session.get(SignalDelivery, (ordinary.id, device_id))
    assert delivery and delivery.status == "accepted"

    repo = SimulatorRepository(session)
    secondary = await repo.current("ordinary")
    assert secondary is not None
    assert (await repo.current()) is primary
    assert secondary.starting_bankroll == primary.starting_bankroll
    bets = {bet.event_signal_id: bet for bet in await session.scalars(select(SimulationBet))}
    assert bets[ordinary.id].simulation_session_id == secondary.id
    assert bets[strong.id].simulation_session_id == primary.id
    assert bets[strong.id].virtual_stake == bets[ordinary.id].virtual_stake == Decimal("25")
    assert len(bets) == 2

    settled_at = signal_at + timedelta(minutes=10)
    ordinary.settled_at = strong.settled_at = settled_at
    ordinary.settled_price = strong.settled_price = Decimal(101)
    ordinary.result, strong.result = "win", "loss"
    await session.commit()
    await process_tick(session, at=settled_at, ordinary_enabled=True)
    assert secondary.current_bankroll == Decimal("2020")
    assert primary.current_bankroll == Decimal("1975")
    assert SimulationStats.model_validate(secondary.stats).overall.current_losing_streak == 0
    assert SimulationStats.model_validate(primary.stats).overall.current_losing_streak == 1


@pytest.mark.parametrize(
    ("score", "eligible"), [(65, False), (74, False), (75, True), (84, True), (85, False)]
)
async def test_ordinary_score_bounds(session: AsyncSession, score: int, eligible: bool) -> None:
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    ordinary = await freeze(session, "BTCUSDT", 10, "higher", AT, strong=False)
    ordinary.score = score
    assert is_ordinary(ordinary) is eligible

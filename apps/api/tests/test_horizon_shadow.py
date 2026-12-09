from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.assets.seed import seed_assets
from alpha_radar.event_contracts.hour_path import observe_hour_path
from alpha_radar.event_contracts.service import seed_indices
from alpha_radar.event_contracts.shadow_repository import ShadowRepository
from alpha_radar.event_simulator import recovery
from alpha_radar.event_simulator.history import history_page
from alpha_radar.event_simulator.integration_verify import candle, freeze
from alpha_radar.event_simulator.recovery_models import HORIZON_SHADOW, RecoveryBet
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.schemas import HorizonSettings, SimulationSettings
from alpha_radar.event_simulator.service import control_run, new_run, process_tick, save_horizons
from alpha_radar.market_data.constants import MarketInterval
from alpha_radar.market_data.seed import seed_market_instruments

AT = datetime(2026, 12, 7, tzinfo=UTC)
MIN = timedelta(minutes=1)


async def test_horizon_routes_share_no_cash_or_recovery_slot(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    run = await new_run(
        session, SimulationSettings(horizons=(10,)), None, at=AT - MIN, initialize_recovery=True
    )
    daily = await freeze(session, "BTCUSDT", 1440, "higher", AT, strong=False)
    half = await freeze(session, "ETHUSDT", 30, "lower", AT)
    await freeze(session, "BTCUSDT", 60, "higher", AT + MIN, strong=False)
    await session.commit()
    first = await process_tick(session, at=AT + MIN, ordinary_enabled=True)
    assert first["shadow_opened"] == 3 and first["opened"] == 0
    assert (await process_tick(session, at=AT + MIN, ordinary_enabled=True))["shadow_opened"] == 0
    assert await recovery.pending_shadow(session, run.id) is None
    assert all(
        b.version == HORIZON_SHADOW and b.episode_id is None
        for b in await session.scalars(select(RecoveryBet))
    )
    await save_horizons(session, run.id, HorizonSettings(horizons=(10, 30)))
    await freeze(session, "BTCUSDT", 30, "higher", AT + 2 * MIN)
    await session.commit()
    assert (await process_tick(session, at=AT + 2 * MIN, ordinary_enabled=True))["opened"] == 1
    await control_run(session, run.id, running=False, at=AT + 3 * MIN)
    await freeze(session, "ETHUSDT", 60, "higher", AT + 4 * MIN)
    await session.commit()
    assert (await process_tick(session, at=AT + 4 * MIN, ordinary_enabled=True))["skipped"] == 1
    half.result, half.settled_price, half.settled_at = "win", Decimal(99), half.expires_at
    daily.result, daily.settled_price, daily.settled_at = "win", Decimal(101), daily.expires_at
    await session.commit()
    assert (await process_tick(session, at=AT + timedelta(days=1)))["shadow_settled"] == 2
    assert run.status == "paused" and run.current_bankroll == Decimal(10000)
    assert run.total_bets == 1 and run.settled_bets == 0 and run.risk_loss_count == 0
    page = await history_page(session, run.id, 1, "shadow")
    assert page.total == 2 and all(b.horizon_shadow and not b.manual for b in page.items)


async def test_hour_path_frozen_inputs(session: AsyncSession) -> None:
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    repo = ShadowRepository(session)
    bybit = await repo.instrument(symbol="BTCUSDT")
    assert bybit
    index = await repo.reference_instrument(bybit)
    assert index
    known = AT + MIN
    for i in range(61):
        opened = AT - (61 - i) * MIN
        price = Decimal(200 + i if i <= 40 else 280 - i)
        c = candle(index, MarketInterval.ONE_MINUTE, opened, opened + MIN, price, closed=True)
        c.ingested_at = known if i < 60 else known + MIN
        session.add(c)
    await session.flush()
    missing = await observe_hour_path(session, index.id, known, known)
    assert missing.group == "unknown"
    result = await observe_hour_path(session, index.id, known, known + MIN)
    assert result.anchor == AT and result.group == "middle" and len(result.closes) == 13
    assert result.efficiency == Decimal(20) / 60

"""Disposable PostgreSQL acceptance; never run against a real ledger."""

import asyncio
import os
from dataclasses import replace
from decimal import Decimal

from sqlalchemy import select

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.event_contracts.service import seed_indices
from alpha_radar.event_contracts.shadow_strategy import Candle
from alpha_radar.event_simulator.models import SimulationBet, SimulationSession
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.schemas import ProfitProtectionSettings, SimulationSettings
from alpha_radar.event_simulator.service import control_run, new_run

from .account import current, save_settings
from .formal import record_candidate, reserve, touch
from .horizon_entry import HorizonEntry
from .monitor import method_totals
from .rules import M, Snapshot, Tick, instant

B = 6000 * M


async def verify() -> None:
    settings = get_settings()
    if (
        settings.app_env == "production"
        or settings.market_data_provider != "mock"
        or os.getenv("HORIZON_PAPER_VERIFY_DISPOSABLE") != "true"
    ):
        raise RuntimeError("Requires an explicitly disposable mock-provider ledger")
    try:
        async with async_session_factory() as db:
            await seed_indices(db)
            old = await SimulatorRepository(db).current()
            if old and old.status == "paused":
                await control_run(db, old.id, running=True, at=instant(B))
            run = await new_run(db, SimulationSettings(), old.id if old else None, at=instant(B))
            session_id = run.id

        def bar(at: int, opening: float, close: float, vol: float = 10) -> Candle:
            return Candle(
                instant(at),
                instant(at + M),
                opening,
                max(opening, close) + 0.05,
                min(opening, close) - 0.05,
                close,
                vol,
            )

        model = HorizonEntry("BTCUSDT")
        model.seed(
            [bar(B - (1200 - i) * M, 100, 100 + (0.05 if i % 2 else -0.05)) for i in range(1200)], B
        )
        (setup,) = model.push(replace(bar(B, 100, 97.5, 20), low=96.8), B + M + 100)
        async with async_session_factory() as db:
            await record_candidate(db, setup, B + M + 100)
        (entry,) = [
            x for x in model.push(bar(B + M, 97.5, 98.9), B + 2 * M + 100) if x.phase == "entry"
        ]
        at = B + 2 * M + 1500
        tick = Tick(Decimal("98.9"), at, at)
        snapshot = Snapshot(tick, tick, B + 2 * M, 98.9, 98.9, 98.9, 98.9, True)

        async def request() -> bool:
            async with async_session_factory() as db:
                return await reserve(
                    db, entry.alert(snapshot), snapshot, at, strategy=entry.evidence()
                )

        assert sum(await asyncio.gather(request(), request())) == 1
        opening = B + 2 * M + 2000
        async with async_session_factory() as db:
            await touch(db, "BTCUSDT", Tick(Decimal("98.9"), opening, opening), opening)
        async with async_session_factory() as db:
            bets = list(
                await db.scalars(
                    select(SimulationBet).where(SimulationBet.simulation_session_id == session_id)
                )
            )
            assert len(bets) == 1 and bets[0].assessment["entry_rule"] == entry.rule
            assert bets[0].assessment["profit_protection_settings"] == {
                "enabled": True,
                "profit_percent": "3",
                "win_target": 3,
            }
        expiry = opening + 10 * M
        async with async_session_factory() as db:
            await touch(db, "BTCUSDT", Tick(Decimal("99"), expiry, expiry), expiry)
            totals = await method_totals(db, session_id)
            assert totals[0].win == 1 and totals[0].pending == 0 and totals[0].net_pnl == 80
        print(
            "PostgreSQL: setup evidence, concurrency, opening, settlement and version totals passed"
        )
        custom = ProfitProtectionSettings(profit_percent=Decimal("1.25"), win_target=5)
        async with async_session_factory() as db:
            await save_settings(db, session_id, custom, at=instant(expiry + 1000))
        async with async_session_factory() as db:
            persisted = await db.get(SimulationSession, session_id)
            assert persisted is not None
            assert current(persisted, instant(expiry + 2000)).settings == custom
            assert persisted.current_bankroll == 10080 and persisted.total_bets == 1
        print("PostgreSQL: custom profit settings persisted without resetting the paper ledger")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(verify())

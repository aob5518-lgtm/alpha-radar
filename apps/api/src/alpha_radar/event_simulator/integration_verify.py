"""Exercise the real PostgreSQL ledger with fixtures on the disposable Compose stack."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.event_contracts.horizons import PAPER_RULES, PaperHorizon
from alpha_radar.event_contracts.service import seed_indices
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_repository import ShadowRepository
from alpha_radar.event_contracts.shadow_rules import Direction, State
from alpha_radar.event_contracts.shadow_schemas import ShadowAssessment
from alpha_radar.event_simulator.models import SimulationBet, SimulationSession
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import SimulationStats
from alpha_radar.event_simulator.schemas import HorizonSettings, Market, SimulationSettings
from alpha_radar.event_simulator.service import control_run, new_run, process_tick, save_horizons
from alpha_radar.market_data.constants import MarketInterval
from alpha_radar.market_data.models import MarketCandle, MarketInstrument

AT = datetime(2026, 11, 14, 13, 30, tzinfo=UTC)


def candle(
    instrument: MarketInstrument,
    interval: MarketInterval,
    open_at: datetime,
    close_at: datetime,
    price: Decimal,
    *,
    closed: bool,
) -> MarketCandle:
    return MarketCandle(
        provider=instrument.provider,
        asset_id=instrument.asset_id,
        market_instrument_id=instrument.id,
        interval=interval,
        open_time=open_at,
        close_time=close_at,
        is_closed=closed,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=Decimal(1),
    )


async def freeze(
    db: AsyncSession,
    symbol: Market,
    horizon: PaperHorizon,
    direction: Direction,
    at: datetime,
    *,
    closed: bool = True,
    strong: bool = True,
) -> EventShadowSignal:
    repo = ShadowRepository(db)
    bybit = await repo.instrument(symbol=symbol)
    assert bybit is not None
    reference = await repo.reference_instrument(bybit)
    assert reference is not None
    trigger = PAPER_RULES[horizon]
    db.add(
        candle(
            bybit,
            trigger.trigger,
            at - timedelta(minutes=trigger.trigger_minutes),
            at,
            Decimal(100),
            closed=closed,
        )
    )
    state: State
    if direction == "higher":
        state = "STRONG_HIGHER" if strong else "HIGHER"
    else:
        state = "STRONG_LOWER" if strong else "LOWER"
    row = await repo.record(
        instrument=bybit,
        reference=reference,
        horizon=horizon,
        strike=Decimal(100),
        now=at,
        assessment=ShadowAssessment(
            state=state,
            direction=direction,
            score=89 if strong else 81,
            as_of=at,
            episode_at=at - timedelta(minutes=5),
            reason="signal_recorded",
        ),
    )
    assert row is not None
    return row


async def tick(at: datetime) -> dict[str, int]:
    async with async_session_factory() as db:
        return await process_tick(db, at=at)


async def verify() -> None:
    settings = get_settings()
    if settings.app_env == "production" or settings.market_data_provider != "mock":
        raise RuntimeError("Fixtures may only run on the disposable mock-provider stack")
    try:
        async with async_session_factory() as db:
            assert await SimulatorRepository(db).current() is None
            await seed_indices(db)
            await freeze(db, "ETHUSDT", 30, "higher", AT - timedelta(minutes=5))
            await db.commit()
            first = await new_run(db, SimulationSettings(), None, at=AT - timedelta(seconds=1))
            btc = await freeze(db, "BTCUSDT", 10, "higher", AT)
            eth = await freeze(db, "ETHUSDT", 10, "lower", AT)
            await freeze(db, "BTCUSDT", 30, "lower", AT, closed=False)
            await freeze(db, "ETHUSDT", 30, "lower", AT, strong=False)
            await db.commit()
        opened = await asyncio.gather(tick(AT), tick(AT))
        assert sum(item["opened"] for item in opened) == 1, opened
        assert sum(item["skipped"] for item in opened) == 3, opened
        async with async_session_factory() as db:
            repo = SimulatorRepository(db)
            active = await repo.active(first.id)
            assert len(active) == 1 and active[0].horizon_minutes == 10
            assert active[0].event_signal_id == min(btc.id, eth.id)
            assert active[0].virtual_stake == Decimal(100)
            won = active[0].symbol == "BTCUSDT"
            assert {item.reason for item in await repo.decisions(first.id)} == {
                "opened",
                "position_busy",
                "invalid_signal",
                "signal_not_strong",
            }
            minute = AT + timedelta(minutes=1)
            await freeze(db, "BTCUSDT", 10, "higher", minute)
            await db.commit()
            assert (await process_tick(db, at=minute))["skipped"] == 1
            assert any(
                item.reason in ("existing_active_bet", "position_busy")
                for item in await repo.decisions(first.id)
            )
            await control_run(db, first.id, running=False, at=minute + timedelta(seconds=1))
            await control_run(db, first.id, running=True, at=minute + timedelta(seconds=2))
            current = await new_run(
                db,
                SimulationSettings(starting_bankroll=Decimal(2000)),
                first.id,
                at=minute + timedelta(seconds=3),
            )
            expiry = AT + timedelta(minutes=10)
            for signal in (btc, eth):
                reference = await db.get(MarketInstrument, signal.reference_instrument_id)
                assert reference is not None
                db.add(
                    candle(
                        reference,
                        MarketInterval.ONE_MINUTE,
                        expiry - timedelta(minutes=1),
                        expiry,
                        Decimal(101),
                        closed=True,
                    )
                )
                await db.flush()
                await ShadowRepository(db).settle(reference.id, expiry)
            await db.commit()
        closed = await asyncio.gather(tick(expiry), tick(expiry))
        assert sum(item["settled"] for item in closed) == 1, closed
        assert not any(item["opened"] for item in closed)
        async with async_session_factory() as db:
            archived = await db.get(SimulationSession, first.id)
            fresh = await db.get(SimulationSession, current.id)
            assert (
                archived
                and archived.status == "archived"
                and archived.current_bankroll == Decimal(10080 if won else 9900)
            )
            assert fresh and fresh.current_bankroll == Decimal(2000) and fresh.total_bets == 0
            assert archived.total_bets == archived.settled_bets == 1
            stats = SimulationStats.model_validate(archived.stats).overall
            assert (stats.wins, stats.losses) == (int(won), int(not won))
            ledger = list(
                (
                    await db.scalars(
                        select(SimulationBet)
                        .where(SimulationBet.simulation_session_id == first.id)
                        .order_by(SimulationBet.settlement_sequence)
                    )
                ).all()
            )
            assert len(ledger) == 1
            assert ledger[0].bankroll_before == Decimal(10000)
            assert ledger[0].bankroll_after == archived.current_bankroll
        print("PostgreSQL simulator concurrency, idempotency and archived settlement passed.")
    finally:
        await engine.dispose()


async def verify_extended() -> None:
    settings = get_settings()
    if settings.app_env == "production" or settings.market_data_provider != "mock":
        raise RuntimeError("Fixtures may only run on the disposable mock-provider stack")
    start = (datetime.now(UTC) + timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
    async with async_session_factory() as db:
        previous = await SimulatorRepository(db).current()
        if previous and previous.status == "paused":
            await control_run(db, previous.id, running=True, at=start)
        run = await new_run(db, SimulationSettings(), previous.id if previous else None, at=start)
        current_id = run.id
        await save_horizons(db, current_id, HorizonSettings(horizons=(10, 30, 60, 1440)))
        short = await freeze(db, "BTCUSDT", 30, "higher", start)
        await db.commit()
        assert (await process_tick(db, at=start, ordinary_enabled=True))["opened"] == 1
        old = await freeze(
            db, "ETHUSDT", 1440, "higher", start + timedelta(minutes=15), strong=False
        )
        await db.commit()
        assert (await process_tick(db, at=old.confirmed_at, ordinary_enabled=True))["opened"] == 0

        async def provide_price(row: EventShadowSignal, price: Decimal) -> None:
            reference = await db.get(MarketInstrument, row.reference_instrument_id)
            assert reference is not None
            expiry = row.expires_at
            db.add(
                candle(
                    reference,
                    MarketInterval.ONE_MINUTE,
                    expiry - timedelta(minutes=1),
                    expiry,
                    price,
                    closed=True,
                )
            )
            await db.commit()

        await provide_price(short, Decimal(101))
        assert (
            await ShadowRepository(db).settle(short.reference_instrument_id, short.expires_at) >= 1
        )
        await db.commit()
        await tick(short.expires_at)
        short_bet = await db.scalar(
            select(SimulationBet).where(
                SimulationBet.simulation_session_id == current_id,
                SimulationBet.event_signal_id == short.id,
            )
        )
        assert short_bet and short_bet.status == "win" and short_bet.net_pnl == Decimal(80)
        assert not await SimulatorRepository(db).active(current_id)
        fresh = short.expires_at + timedelta(minutes=1)
        long = await freeze(db, "ETHUSDT", 1440, "higher", fresh, strong=False)
        await db.commit()
        assert (await process_tick(db, at=fresh, ordinary_enabled=True))["opened"] == 1
        await provide_price(long, Decimal(100))
        await control_run(db, current_id, running=False, at=long.expires_at)
        await save_horizons(db, current_id, HorizonSettings())
        assert await ShadowRepository(db).settle(long.reference_instrument_id, long.expires_at) >= 1
        await db.commit()
        await tick(long.expires_at)
        assert (await tick(long.expires_at))["settled"] == 0
        row = await db.scalar(select(SimulationBet).where(SimulationBet.event_signal_id == long.id))
        assert row and row.status == "void" and row.net_pnl == 0
        print("Extended paper admission, shared slot, payout and duplicate settlement passed.")


if __name__ == "__main__":
    asyncio.run(verify())

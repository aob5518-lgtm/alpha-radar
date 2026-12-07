from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.event_alerts.models import SignalAlert, SignalDelivery
from alpha_radar.event_contracts.horizons import EXTENDED_VERSION
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_reviews.models import WarningFact
from alpha_radar.event_reviews.periods import Window
from alpha_radar.event_simulator.models import SimulationBet, SimulationDecision, SimulationSession

BET = SimulationBet
SIGNAL = EventShadowSignal
FACT = WarningFact
# Event Signal V1's longest episode is 40 five-minute bars plus 90 seconds.
EPISODE_MARGIN = timedelta(hours=4)


@dataclass(slots=True)
class LedgerSlice:
    rows: list[SimulationBet]
    opening: Decimal | None
    opened: int
    pending: int
    carried: int


async def session_for(db: AsyncSession, session_id: UUID | None) -> SimulationSession | None:
    if session_id is not None:
        return await db.get(SimulationSession, session_id)
    return await db.scalar(
        select(SimulationSession).where(
            SimulationSession.status != "archived", SimulationSession.cohort == "strong"
        )
    )


async def ledger(db: AsyncSession, run: SimulationSession, window: Window) -> LedgerSlice:
    if window.cutoff <= run.started_at:
        return LedgerSlice([], None, 0, 0, 0)
    belongs = BET.simulation_session_id == run.id
    start = max(window.start, run.started_at)
    cutoff = window.cutoff
    before = await db.scalar(
        select(BET)
        .where(belongs, BET.settled_at < start, BET.settlement_sequence.is_not(None))
        .order_by(BET.settlement_sequence.desc())
        .limit(1)
    )
    prior_sequence = before.settlement_sequence if before else None
    carried = 0
    if prior_sequence is not None and before is not None and before.status != "win":
        last_win = await db.scalar(
            select(func.max(BET.settlement_sequence)).where(
                belongs, BET.status == "win", BET.settlement_sequence <= prior_sequence
            )
        )
        carried = int(
            await db.scalar(
                select(func.count())
                .select_from(BET)
                .where(
                    belongs,
                    BET.status == "loss",
                    BET.settlement_sequence <= prior_sequence,
                    BET.settlement_sequence > (last_win or 0),
                )
            )
            or 0
        )
    rows = list(
        await db.scalars(
            select(BET)
            .where(belongs, BET.settled_at >= start, BET.settled_at < cutoff)
            .order_by(BET.settlement_sequence, BET.id)
        )
    )
    counts = (
        await db.execute(
            select(
                func.count().filter(BET.bet_created_at >= start),
                func.count().filter(or_(BET.settled_at.is_(None), BET.settled_at >= cutoff)),
            ).where(belongs, BET.bet_created_at < cutoff)
        )
    ).one()
    return LedgerSlice(
        rows,
        before.bankroll_after if before else run.starting_bankroll,
        int(counts[0]),
        int(counts[1]),
        carried,
    )


async def cohort_bets(
    db: AsyncSession,
    run: SimulationSession,
    window: Window,
) -> list[SimulationBet]:
    return list(
        await db.scalars(
            select(BET)
            .where(
                BET.simulation_session_id == run.id,
                BET.signal_version.in_((run.signal_version, EXTENDED_VERSION)),
                BET.signal_generated_at >= max(window.start, run.created_at),
                BET.signal_generated_at < window.cutoff,
            )
            .order_by(BET.settlement_sequence, BET.id)
        )
    )


async def strong_cohort(
    db: AsyncSession,
    run: SimulationSession,
    window: Window,
    signal_scope_until: datetime,
) -> list[EventShadowSignal]:
    return list(
        await db.scalars(
            select(SIGNAL)
            .where(
                SIGNAL.version == run.signal_version,
                SIGNAL.settlement_version == run.settlement_version,
                SIGNAL.confirmed_at >= run.created_at,
                SIGNAL.generated_at >= max(run.created_at, window.start - EPISODE_MARGIN),
                SIGNAL.generated_at < min(signal_scope_until, window.cutoff + EPISODE_MARGIN),
                SIGNAL.symbol.in_(("BTCUSDT", "ETHUSDT")),
                or_(
                    (SIGNAL.direction == "higher")
                    & (SIGNAL.assessment["state"].as_string() == "STRONG_HIGHER"),
                    (SIGNAL.direction == "lower")
                    & (SIGNAL.assessment["state"].as_string() == "STRONG_LOWER"),
                ),
            )
            .order_by(SIGNAL.generated_at, SIGNAL.id)
        )
    )


async def decisions(
    db: AsyncSession,
    run: SimulationSession,
    signal_ids: list[UUID],
) -> list[SimulationDecision]:
    if not signal_ids:
        return []
    return list(
        await db.scalars(
            select(SimulationDecision).where(
                SimulationDecision.simulation_session_id == run.id,
                SimulationDecision.event_signal_id.in_(signal_ids),
            )
        )
    )


async def warnings(
    db: AsyncSession,
    run: SimulationSession,
    window: Window,
    observed_through: datetime,
) -> tuple[datetime | None, list[WarningFact]]:
    first = await db.scalar(
        select(FACT.first_observed_at)
        .where(
            FACT.strategy_version == run.signal_version,
            FACT.first_observed_at < observed_through,
        )
        .order_by(FACT.first_observed_at)
        .limit(1)
    )
    facts = list(
        await db.scalars(
            select(FACT)
            .where(
                FACT.strategy_version == run.signal_version,
                FACT.first_observed_at >= max(run.created_at, window.start - EPISODE_MARGIN),
                FACT.first_observed_at < min(window.cutoff, observed_through),
            )
            .order_by(FACT.first_observed_at, FACT.warning_id)
        )
    )
    return first, facts


async def alerts(
    db: AsyncSession,
    signals: list[EventShadowSignal],
) -> tuple[list[tuple[SignalAlert, EventShadowSignal]], list[SignalDelivery]]:
    by_id = {row.id: row for row in signals}
    if not by_id:
        return [], []
    queued = [
        (row, by_id[row.signal_id])
        for row in await db.scalars(select(SignalAlert).where(SignalAlert.signal_id.in_(by_id)))
    ]
    delivered = (
        list(
            await db.scalars(
                select(SignalDelivery).where(
                    SignalDelivery.signal_id.in_([row.signal_id for row, _ in queued])
                )
            )
        )
        if queued
        else []
    )
    return queued, delivered


async def settlement_sources(db: AsyncSession, run: SimulationSession) -> list[str]:
    return sorted(
        await db.scalars(
            select(BET.settlement_source).where(BET.simulation_session_id == run.id).distinct()
        )
    )

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import Numeric, cast, false, func, literal, null, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.errors import AppError
from alpha_radar.event_contracts.horizons import PaperHorizon
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_rules import ORDINARY_MIN, STRONG_MIN, Direction
from alpha_radar.event_simulator.models import SimulationBet, SimulationSession
from alpha_radar.event_simulator.recovery import MANUAL_SHADOW
from alpha_radar.event_simulator.recovery_models import HORIZON_SHADOW, RecoveryBet
from alpha_radar.event_simulator.schemas import BetStatus, Market

HistoryFilter = Literal["all", "paper", "shadow", "ordinary", "strong"]
PAGE_SIZE = 20


class HistoryOrder(BaseModel):
    id: UUID
    kind: Literal["paper", "shadow"]
    manual: bool
    horizon_shadow: bool = False
    symbol: Market
    horizon_minutes: PaperHorizon
    direction: Direction
    score: int
    created_at: datetime
    settled_at: datetime | None
    reference_price: Decimal
    settlement_price: Decimal | None
    settlement_source: str
    status: BetStatus
    stake: Decimal
    payout: Decimal
    pnl: Decimal | None
    bankroll_after: Decimal | None


class HistoryPage(BaseModel):
    page: int
    page_size: int = PAGE_SIZE
    total: int
    pages: int
    items: list[HistoryOrder]


async def history_page(
    db: AsyncSession, session_id: UUID, page: int, category: HistoryFilter
) -> HistoryPage:
    run = await db.get(SimulationSession, session_id)
    if run is None:
        raise AppError("simulation_not_found", "Simulation was not found.", 404)
    bet, shadow, signal = SimulationBet, RecoveryBet, EventShadowSignal
    paper = select(
        bet.id,
        literal("paper").label("kind"),
        false().label("manual"),
        false().label("horizon_shadow"),
        bet.symbol,
        bet.horizon_minutes,
        bet.direction,
        bet.signal_score.label("score"),
        bet.bet_created_at.label("created_at"),
        bet.settled_at,
        bet.reference_price,
        bet.settlement_price,
        bet.settlement_source,
        bet.status,
        bet.virtual_stake.label("stake"),
        bet.payout_multiplier.label("payout"),
        bet.net_pnl.label("pnl"),
        bet.bankroll_after,
    ).where(bet.simulation_session_id == run.id, bet.status != "active")
    shadows = (
        select(
            shadow.id,
            literal("shadow").label("kind"),
            (shadow.version == MANUAL_SHADOW).label("manual"),
            (shadow.version == HORIZON_SHADOW).label("horizon_shadow"),
            signal.symbol,
            signal.horizon_minutes,
            signal.direction,
            signal.score,
            shadow.created_at,
            shadow.settled_at,
            signal.reference_price,
            shadow.settlement_price,
            signal.settlement_source,
            shadow.status,
            shadow.hypothetical_stake.label("stake"),
            shadow.payout_multiplier.label("payout"),
            shadow.hypothetical_pnl.label("pnl"),
            cast(null(), Numeric()).label("bankroll_after"),
        )
        .join(signal, signal.id == shadow.event_signal_id)
        .where(shadow.simulation_session_id == run.id, shadow.status != "active")
    )
    if category == "ordinary":
        paper = paper.where(bet.signal_score.between(ORDINARY_MIN, STRONG_MIN - 1))
        shadows = shadows.where(signal.score.between(ORDINARY_MIN, STRONG_MIN - 1))
    elif category == "strong":
        paper = paper.where(bet.signal_score.between(STRONG_MIN, 100))
        shadows = shadows.where(signal.score.between(STRONG_MIN, 100))
    if category == "paper":
        orders = paper.subquery()
    elif category == "shadow":
        orders = shadows.subquery()
    else:
        orders = union_all(paper, shadows).subquery()
    total = int(await db.scalar(select(func.count()).select_from(orders)) or 0)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    rows = await db.execute(
        select(orders)
        .order_by(orders.c.created_at.desc(), orders.c.kind, orders.c.id.desc())
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
    )
    return HistoryPage(
        page=page,
        total=total,
        pages=pages,
        items=[HistoryOrder.model_validate(dict(row)) for row in rows.mappings()],
    )

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from alpha_radar.event_contracts.strategy import utc
from alpha_radar.event_reviews.periods import Window
from alpha_radar.event_simulator.models import SimulationBet, SimulationDecision
from alpha_radar.event_simulator.recovery_models import (
    HORIZON_SHADOW,
    RecoveryBet,
    RecoveryEpisode,
    RecoverySwitch,
)
from alpha_radar.event_simulator.schemas import ShadowTotals


class PostRecovery(BaseModel):
    samples: int = 0
    wins: int = 0
    losses: int = 0
    voids: int = 0
    pending: int = 0
    net_pnl: Decimal | None = None

    def add(self, bet: SimulationBet, cutoff: datetime) -> None:
        self.samples += 1
        if bet.settled_at is None or utc(bet.settled_at) >= cutoff:
            self.pending += 1
        elif bet.status == "void":
            self.voids += 1
        else:
            self.wins += int(bet.status == "win")
            self.losses += int(bet.status == "loss")
            self.net_pnl = (self.net_pnl or Decimal(0)) + (bet.net_pnl or Decimal(0))


class RecoveryReview(BaseModel):
    version: str
    previous_version: str
    activated_at: datetime
    entered: int
    recovered: int
    ongoing: int
    blocked_seconds: int
    shadow: ShadowTotals
    shadow_candidates_skipped: int
    normal_orders_by_version: dict[str, int]
    follow_up_observed_through: datetime
    recoveries_without_orders: int
    recoveries_with_fewer_than_three: int
    first: PostRecovery
    first_three: PostRecovery


async def follow_up(
    db: AsyncSession,
    episode_ids: list[UUID],
    version: str,
    observed_through: datetime,
) -> dict[UUID, list[SimulationBet]]:
    if not episode_ids:
        return {}
    later = aliased(RecoveryEpisode)
    next_trigger = (
        select(later.triggered_at)
        .where(
            later.simulation_session_id == RecoveryEpisode.simulation_session_id,
            later.triggered_at >= RecoveryEpisode.ended_at,
            later.id != RecoveryEpisode.id,
        )
        .order_by(later.triggered_at)
        .limit(1)
        .correlate(RecoveryEpisode)
        .scalar_subquery()
    )
    order = (
        SimulationBet.bet_created_at,
        SimulationBet.signal_generated_at,
        SimulationBet.event_signal_id,
    )
    following = (
        select(SimulationBet.id)
        .where(
            SimulationBet.simulation_session_id == RecoveryEpisode.simulation_session_id,
            SimulationBet.risk_version == version,
            SimulationBet.bet_created_at >= RecoveryEpisode.ended_at,
            SimulationBet.signal_generated_at > RecoveryEpisode.ended_at,
            SimulationBet.bet_created_at < observed_through,
            or_(next_trigger.is_(None), SimulationBet.bet_created_at < next_trigger),
        )
        .order_by(*order)
        .limit(3)
        .correlate(RecoveryEpisode)
        .lateral()
    )
    rows = await db.execute(
        select(RecoveryEpisode.id, SimulationBet)
        .select_from(RecoveryEpisode)
        .join(following, true())
        .join(SimulationBet, SimulationBet.id == following.c.id)
        .where(RecoveryEpisode.id.in_(episode_ids))
        .order_by(*order)
    )
    grouped: dict[UUID, list[SimulationBet]] = {}
    for episode_id, bet in rows.tuples():
        grouped.setdefault(episode_id, []).append(bet)
    return grouped


async def summarize(
    db: AsyncSession, run_id: UUID, bounds: Window, observed_through: datetime
) -> RecoveryReview | None:
    switch = await db.get(RecoverySwitch, run_id)
    if switch is None or utc(switch.activated_at) >= bounds.cutoff:
        return None
    episodes = list(
        await db.scalars(
            select(RecoveryEpisode)
            .where(
                RecoveryEpisode.simulation_session_id == run_id,
                RecoveryEpisode.triggered_at < bounds.cutoff,
                or_(RecoveryEpisode.ended_at.is_(None), RecoveryEpisode.ended_at >= bounds.start),
            )
            .order_by(RecoveryEpisode.triggered_at)
        )
    )
    shadow_bets = await db.scalars(
        select(RecoveryBet).where(
            RecoveryBet.simulation_session_id == run_id,
            RecoveryBet.version != HORIZON_SHADOW,
            RecoveryBet.created_at >= bounds.start,
            RecoveryBet.created_at < bounds.cutoff,
        )
    )
    shadow = ShadowTotals()
    for bet in shadow_bets:
        if bet.settled_at is None or utc(bet.settled_at) >= bounds.cutoff:
            shadow.pending += 1
        else:
            shadow.wins += int(bet.status == "win")
            shadow.losses += int(bet.status == "loss")
            shadow.voids += int(bet.status == "void")
            shadow.hypothetical_pnl += bet.hypothetical_pnl or Decimal(0)
    skipped = await db.scalars(
        select(SimulationDecision.reason).where(
            SimulationDecision.simulation_session_id == run_id,
            SimulationDecision.decided_at >= bounds.start,
            SimulationDecision.decided_at < bounds.cutoff,
            SimulationDecision.reason.in_(
                ("recovery_draining", "recovery_pending", "before_recovery", "before_shadow")
            ),
        )
    )
    version_counts: dict[str, int] = {}
    orders = list(
        await db.scalars(
            select(SimulationBet)
            .where(
                SimulationBet.simulation_session_id == run_id,
                SimulationBet.bet_created_at >= bounds.start,
                SimulationBet.bet_created_at < bounds.cutoff,
            )
            .order_by(
                SimulationBet.bet_created_at,
                SimulationBet.signal_generated_at,
                SimulationBet.event_signal_id,
            )
        )
    )
    for bet in orders:
        version_counts[bet.risk_version] = version_counts.get(bet.risk_version, 0) + 1
    first = PostRecovery()
    first_three = PostRecovery()
    recovered = [
        episode.id
        for episode in episodes
        if episode.end_reason == "shadow_win"
        and episode.ended_at is not None
        and bounds.start <= utc(episode.ended_at) < bounds.cutoff
    ]
    by_episode = await follow_up(db, recovered, switch.version, observed_through)
    fewer_than_three = 0
    for episode_id in recovered:
        following = by_episode.get(episode_id, [])
        fewer_than_three += int(len(following) < 3)
        if following:
            first.add(following[0], observed_through)
        for bet in following:
            first_three.add(bet, observed_through)
    return RecoveryReview(
        version=switch.version,
        previous_version=switch.previous_version,
        activated_at=switch.activated_at,
        entered=sum(utc(e.triggered_at) >= bounds.start for e in episodes),
        recovered=len(recovered),
        ongoing=sum(e.ended_at is None or utc(e.ended_at) >= bounds.cutoff for e in episodes),
        blocked_seconds=int(
            sum(
                (min(utc(e.ended_at), bounds.cutoff) if e.ended_at else bounds.cutoff).timestamp()
                - max(utc(e.triggered_at), bounds.start).timestamp()
                for e in episodes
            )
        ),
        shadow=shadow,
        shadow_candidates_skipped=len(list(skipped)),
        normal_orders_by_version=version_counts,
        follow_up_observed_through=observed_through,
        recoveries_without_orders=len(recovered) - len(by_episode),
        recoveries_with_fewer_than_three=fewer_than_three,
        first=first,
        first_three=first_three,
    )

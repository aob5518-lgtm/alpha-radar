from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.event_contracts.strategy import utc
from alpha_radar.event_reviews.periods import Window
from alpha_radar.event_simulator.models import SimulationBet, SimulationDecision
from alpha_radar.event_simulator.recovery_models import (
    RecoveryBet,
    RecoveryEpisode,
    RecoverySwitch,
)
from alpha_radar.event_simulator.schemas import ShadowTotals


class PostRecovery(BaseModel):
    wins: int = 0
    losses: int = 0
    voids: int = 0
    pending: int = 0
    net_pnl: Decimal = Decimal(0)

    def add(self, bet: SimulationBet, cutoff: datetime) -> None:
        if bet.settled_at is None or utc(bet.settled_at) >= cutoff:
            self.pending += 1
        elif bet.status == "void":
            self.voids += 1
        else:
            self.wins += int(bet.status == "win")
            self.losses += int(bet.status == "loss")
            self.net_pnl += bet.net_pnl or Decimal(0)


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
    first: PostRecovery
    first_three: PostRecovery


async def summarize(db: AsyncSession, run_id: UUID, bounds: Window) -> RecoveryReview | None:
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
                ("recovery_draining", "recovery_pending", "before_recovery")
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
    recovered = 0
    for index, episode in enumerate(episodes):
        if (
            episode.end_reason != "shadow_win"
            or episode.ended_at is None
            or not bounds.start <= utc(episode.ended_at) < bounds.cutoff
        ):
            continue
        recovered += 1
        next_trigger = (
            utc(episodes[index + 1].triggered_at) if index + 1 < len(episodes) else bounds.cutoff
        )
        following = [
            bet
            for bet in orders
            if utc(bet.signal_generated_at) > utc(episode.ended_at)
            and utc(bet.bet_created_at) < next_trigger
            and bet.risk_version == switch.version
        ][:3]
        if following:
            first.add(following[0], bounds.cutoff)
        for bet in following:
            first_three.add(bet, bounds.cutoff)
    return RecoveryReview(
        version=switch.version,
        previous_version=switch.previous_version,
        activated_at=switch.activated_at,
        entered=sum(utc(e.triggered_at) >= bounds.start for e in episodes),
        recovered=recovered,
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
        first=first,
        first_three=first_three,
    )

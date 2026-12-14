"""Reconcile a missing-price refund at the end of a paper ledger."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.strategy import Bar, utc
from alpha_radar.event_simulator.models import SimulationBet, SimulationSession
from alpha_radar.event_simulator.recovery_models import RecoveryBet
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import SimulationStats
from alpha_radar.event_simulator.service import settle_bet

from . import account
from .formal import LIVE, apply_minute
from .models import ShockRequest
from .protection import LOCAL_ZONE
from .rules import instant
from .settlement import bounded_result


async def reconcile_last_refund(db: AsyncSession, bet_id: UUID, bar: Bar, ms: int) -> SimulationBet:
    """Update all ledger state in the caller's transaction. Refuse a changed ledger."""
    now = instant(ms)
    repo = SimulatorRepository(db)
    await repo.lock()
    bet = await db.get(SimulationBet, bet_id)
    if bet is None or bet.status != "void" or bet.settled_at is None:
        raise ValueError("expected_missing_price_refund")
    order = await db.get(ShockRequest, bet.event_signal_id)
    signal = await db.get(EventShadowSignal, bet.event_signal_id)
    run = await db.get(SimulationSession, bet.simulation_session_id)
    original_at = utc(bet.settled_at)
    if (
        order is None
        or signal is None
        or run is None
        or order.session_id != run.id
        or order.status != "missing_expiry"
        or signal.result != "missing"
        or order.evidence.get("closing") is not None
        or bet.settlement_price is not None
        or signal.settled_price is not None
        or bet.gross_return != bet.virtual_stake
        or bet.net_pnl != 0
        or bet.symbol != order.symbol
        or bet.symbol != signal.symbol
        or bet.direction != signal.direction
        or bet.reference_price != signal.reference_price
        or utc(bet.expiry_at) != utc(order.expiry)
        or utc(bet.expiry_at) != utc(signal.expires_at)
    ):
        raise ValueError("missing_price_refund_identity_mismatch")
    if (
        run.status == "archived"
        or bet.settlement_sequence != run.settled_bets
        or run.total_bets != run.settled_bets
        or bet.bankroll_before != run.current_bankroll
        or bet.bankroll_after != run.current_bankroll
        or now < original_at
        or now.date() != original_at.date()
        or now.astimezone(LOCAL_ZONE).date() != original_at.astimezone(LOCAL_ZONE).date()
        or await db.scalar(
            select(ShockRequest.id)
            .where(
                ShockRequest.session_id == run.id,
                ShockRequest.id != order.id,
                ShockRequest.status.in_(LIVE),
            )
            .limit(1)
        )
        is not None
        or await db.scalar(
            select(RecoveryBet.id)
            .where(
                RecoveryBet.simulation_session_id == run.id,
                RecoveryBet.created_at > original_at,
            )
            .limit(1)
        )
        is not None
    ):
        raise ValueError("ledger_advanced_since_refund")
    if bounded_result(bar, bet.direction, bet.reference_price, bet.expiry_at, now) != "win":
        raise ValueError("missing_price_refund_win_unverified")
    stats = SimulationStats.model_validate(run.stats)
    if stats.doubling_ticket(run) != bet.assessment.get("doubling_ticket"):
        raise ValueError("doubling_state_changed_since_refund")
    if run.shock_protection is not None:
        updated = account.current(run, now).settings_updated_at
        if updated and datetime.fromisoformat(updated) > original_at:
            raise ValueError("profit_settings_changed_since_refund")
    for group in stats.groups(bet):
        if group.voids < 1:
            raise ValueError("missing_price_refund_stats_mismatch")
        group.voids -= 1

    original = {
        "request_status": order.status,
        "signal_result": signal.result,
        "bet_status": bet.status,
        "settled_at": original_at.isoformat(),
        "sequence": bet.settlement_sequence,
        "gross_return": str(bet.gross_return),
        "net_pnl": str(bet.net_pnl),
        "bankroll_after": str(bet.bankroll_after),
        "settlement_source": bet.settlement_source,
        "corrected_at": now.isoformat(),
    }
    if not apply_minute(order, signal, bar, ms):
        raise ValueError("missing_price_refund_evidence_changed")
    order.evidence = dict(order.evidence, original_refund=original)
    bet.assessment = dict(bet.assessment, original_refund=original)
    run.stats = stats.model_dump(mode="json")
    run.settled_bets -= 1  # Reuse the original sequence in the normal settlement function.
    bet.status = "active"
    if not settle_bet(run, bet, signal, now):
        raise ValueError("missing_price_refund_settlement_failed")
    return bet

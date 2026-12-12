"""Translate second-index requests into the existing, locked paper account."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import NAMESPACE_URL, UUID, uuid5

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_schemas import ShadowAssessment
from alpha_radar.event_contracts.strategy import utc
from alpha_radar.event_simulator import recovery
from alpha_radar.event_simulator.models import SimulationDecision
from alpha_radar.event_simulator.recovery_models import RecoveryEpisode, RecoverySwitch
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import CENT, SimulationStats, day_budget, stake_for
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.event_simulator.service import open_bet, process_tick
from alpha_radar.market_data.models import MarketInstrument
from alpha_radar.signal_broadcast.publisher import prepare_opened, publish_qualified

from . import account
from .horizon_entry import Candidate
from .horizon_policy import ENTRY_RULES, PULLBACK
from .models import ShockRequest
from .protection import Ticket
from .rules import ASSETS, INDEX_SOURCE, SETTLEMENT_VERSION, VERSION, Alert, Snapshot, Tick, instant

LIVE = ("requested", "opened")
logger = structlog.get_logger(__name__)


async def interrupt_setups(db: AsyncSession, observed: int) -> int:
    await SimulatorRepository(db).lock()
    rows = list(await db.scalars(select(ShockRequest).where(ShockRequest.status == "setup")))
    count = 0
    for row in rows:
        alert = row.evidence.get("alert")
        if (
            not isinstance(alert, dict)
            or cast(dict[str, object], alert).get("entry_rule") not in ENTRY_RULES
        ):
            continue
        row.status = "restart_gap"
        row.evidence = dict(row.evidence, interrupted_at=instant(observed).isoformat())
        count += 1
    await db.commit()
    return count


async def record_candidate(db: AsyncSession, candidate: Candidate, observed: int) -> None:
    repo = SimulatorRepository(db)
    await repo.lock()
    run = await repo.current()
    identity = uuid5(NAMESPACE_URL, candidate.key)
    if run is None:
        return
    row = await db.get(ShockRequest, identity)
    if row and (row.session_id != run.id or row.status != "setup"):
        return
    at = instant(observed)
    alert: dict[str, object] = dict(
        asset=ASSETS[candidate.symbol],
        symbol=candidate.symbol,
        horizon=candidate.horizon,
        period=candidate.period,
        bucket=candidate.bucket,
        close_ms=candidate.confirm_ms,
        direction=candidate.direction,
        tip=candidate.tip,
        index_tip=None,
        band=candidate.atr,
        multiple=candidate.multiple,
        rsi=candidate.rsi,
        close=candidate.close,
        index_close=None,
        entry_rule=candidate.rule,
    )
    evidence: dict[str, object] = dict(
        alert=alert,
        strategy=candidate.evidence(),
        route="not_requested",
        request_basis="not_requested",
        first_observed_at=(row.evidence.get("first_observed_at") if row else None)
        or candidate.context["first_observed_at"],
        updated_at=at.isoformat(),
    )
    target = instant((observed // 1000 + 1) * 1000)
    if row:
        row.status, row.evidence = candidate.phase, evidence
    else:
        db.add(
            ShockRequest(
                id=identity,
                session_id=run.id,
                asset_id=UUID(ASSETS[candidate.symbol]),
                symbol=candidate.symbol,
                horizon=candidate.horizon,
                status=candidate.phase,
                at=at,
                target=target,
                expiry=target + timedelta(minutes=candidate.horizon),
                evidence=evidence,
            )
        )
    await db.commit()


async def reserve(
    db: AsyncSession,
    alert: Alert,
    snapshot: Snapshot | None,
    ms: int,
    *,
    refresh: Callable[[], tuple[int, Snapshot | None]] | None = None,
    strategy: dict[str, object] | None = None,
) -> bool:
    repo = SimulatorRepository(db)
    await repo.lock()
    run = await repo.current()
    identity = uuid5(NAMESPACE_URL, alert.key)
    prior = await db.get(ShockRequest, identity)
    if (
        not run
        or prior
        and (
            prior.session_id != run.id
            or prior.status != "setup"
            or alert.entry_rule not in ENTRY_RULES
        )
    ):
        return False
    now = instant(ms)
    target = instant((ms // 1000 + 1) * 1000)
    await account.initialize(db, run, now)
    settings = SimulationSettings.model_validate(run.settings_snapshot)
    active = await repo.active(run.id)
    reserved = list(
        await db.scalars(
            select(ShockRequest).where(
                ShockRequest.session_id == run.id, ShockRequest.status.in_(LIVE)
            )
        )
    )
    episode = await recovery.active_episode(db, run.id)
    switch = await db.get(RecoverySwitch, run.id)
    state = account.current(run, now)
    reason = snapshot.reason(alert, ms) if snapshot else "quote_gap"
    route = "paper"
    if alert.horizon not in (10, 30):
        reason = "observation_only"
    elif reason == "requested":
        if run.status == "paused" and run.manual_shadow_at is None:
            reason = "manual_pause"
        elif switch and switch.rollback_checkpoint:
            reason = "reconciliation"
        elif alert.symbol not in settings.markets or instant(alert.close_ms) < utc(
            run.accept_after
        ):
            reason = "ineligible"
        elif run.manual_shadow_at and instant(alert.close_ms) < utc(run.manual_shadow_at):
            reason = "before_shadow"
        elif alert.horizon not in settings.horizons:
            if alert.horizon == 10:
                reason = "horizon_disabled"
            else:
                route = "horizon"
        elif run.manual_shadow_at:
            route = "manual"
        elif state.mode == "recovery_shadow":
            route = "profit"
        elif episode:
            route = "automatic"
        elif run.cooldown_until and utc(run.cooldown_until) > now:
            reason = "cooldown"
    stake = stake_for(settings, run.current_bankroll)
    cash_waiting = [
        r for r in reserved if r.status == "requested" and r.evidence["route"] == "paper"
    ]
    held = sum((b.virtual_stake for b in active), Decimal(0)) + sum(
        (Decimal(str(r.evidence["stake"])) for r in cash_waiting), Decimal(0)
    )
    if reason == "requested":
        if any(r.symbol == alert.symbol and r.horizon == alert.horizon for r in reserved) or any(
            b.symbol == alert.symbol and b.horizon_minutes == alert.horizon for b in active
        ):
            reason = "overlap"
        elif await db.scalar(
            select(ShockRequest.id)
            .where(
                ShockRequest.session_id == run.id,
                ShockRequest.symbol == alert.symbol,
                ShockRequest.horizon == alert.horizon,
                ShockRequest.expiry > now,
                ShockRequest.status.in_(("missing_open", "missing_expiry")),
            )
            .limit(1)
        ):
            reason = "overlap"
        elif route in ("profit", "automatic", "manual") and (
            await recovery.pending_shadow(db, run.id)
            or any(
                r.status == "requested" and r.evidence["route"] in ("profit", "manual", "automatic")
                for r in reserved
            )
        ):
            reason = "recovery_pending"
        elif route == "automatic" and (active or episode and episode.shadow_started_at is None):
            reason = "recovery_draining"
        elif stake < CENT or (route == "paper" and stake + held > run.current_bankroll):
            reason = "insufficient_bankroll"
        elif (
            route == "paper"
            and sum(b.horizon_minutes <= 30 for b in active) + len(cash_waiting)
            >= settings.max_active_bets
        ):
            reason = "max_active_bets"
        elif route == "paper" and stake + held > day_budget(run, settings, now):
            reason = "daily_loss_limit"
    if refresh is not None and reason == "requested":
        ms, snapshot = refresh()
        completed = instant(ms)
        reason = snapshot.reason(alert, ms) if snapshot else "quote_gap"
        if state.day != account.current(run, completed).day:
            reason = "day_changed"
        now, target = completed, instant((ms // 1000 + 1) * 1000)
    payout = settings.payout(10 if alert.horizon == 10 else 30)
    ticket = Ticket(
        route="paper" if route == "paper" else "recovery_shadow",
        day=state.day,
        cycle=state.cycle,
        stake=stake if route == "paper" else Decimal(0),
        payout=payout,
    )
    evidence: dict[str, Any] = dict(
        alert=asdict(alert),
        route=route,
        stake=str(stake),
        ticket=ticket.model_dump(mode="json"),
        profit_protection_settings=state.settings.model_dump(mode="json"),
        settings=settings.model_dump(mode="json"),
        episode=str(episode.id) if route == "automatic" and episode else None,
    )
    if strategy is not None:
        evidence["strategy"] = strategy
        evidence["first_observed_at"] = (
            prior.evidence.get("first_observed_at") if prior else None
        ) or strategy.get("first_observed_at")
        evidence["request_basis"] = (
            "recorded_research_request" if reason == "requested" else "not_requested"
        )
    if snapshot:
        evidence["request_quotes"] = {
            k: dict(price=str(v.price), received=v.received, event=v.event)
            for k, v in (("index", snapshot.index), ("perp", snapshot.perp))
        }
    if prior:
        prior.status, prior.at, prior.target, prior.expiry, prior.evidence = (
            reason,
            now,
            target,
            target + timedelta(minutes=alert.horizon),
            evidence,
        )
    else:
        db.add(
            ShockRequest(
                id=identity,
                session_id=run.id,
                asset_id=UUID(alert.asset),
                symbol=alert.symbol,
                horizon=alert.horizon,
                status=reason,
                at=now,
                target=target,
                expiry=target + timedelta(minutes=alert.horizon),
                evidence=evidence,
            )
        )
    await db.commit()
    return reason == "requested"


async def mark(
    db: AsyncSession, order: ShockRequest, tick: Tick | None, ms: int
) -> EventShadowSignal | None:
    from alpha_radar.event_simulator.models import SimulationSession

    data: dict[str, Any] = dict(order.evidence)
    a = Alert(**data["alert"])
    run = await db.get(SimulationSession, order.session_id)
    assert run is not None
    if order.status == "requested" and tick is None:
        order.status = "missing_open"
        return None
    if tick:
        data["opening" if order.status == "requested" else "closing"] = {
            "price": str(tick.price),
            "event": tick.event,
            "received": tick.received,
        }
    order.evidence = data
    if order.status == "requested":
        assert tick is not None
        assets = dict(
            (
                await db.execute(
                    select(MarketInstrument.provider, MarketInstrument.id).where(
                        MarketInstrument.asset_id == order.asset_id,
                        MarketInstrument.provider_instrument_id == a.symbol,
                        MarketInstrument.provider.in_(("binance_usdm", "binance_index")),
                    )
                )
            )
            .tuples()
            .all()
        )
        assessment = ShadowAssessment(
            state="HIGHER" if a.direction == "higher" else "LOWER",
            reason="signal_recorded",
            direction=a.direction,
            as_of=instant(a.close_ms),
            episode_at=instant(a.bucket),
            features={"volume_multiple": a.multiple, "rsi": a.rsi},
            evidence=(
                {"trend_pullback": True, "trend_alignment": True}
                if a.entry_rule == PULLBACK
                else {"volume_climax": True, "rsi_extreme": True}
            ),
        )
        signal = EventShadowSignal(
            id=order.id,
            asset_id=order.asset_id,
            market_instrument_id=assets["binance_usdm"],
            reference_instrument_id=assets["binance_index"],
            symbol=a.symbol,
            horizon_minutes=a.horizon,
            version=VERSION,
            settlement_version=SETTLEMENT_VERSION,
            direction=a.direction,
            score=0,
            episode_at=instant(a.bucket),
            confirmed_at=instant(a.close_ms),
            generated_at=order.at,
            expires_at=order.expiry,
            reference_price=tick.price,
            reference_source=INDEX_SOURCE,
            settlement_source=INDEX_SOURCE,
            assessment={
                **assessment.model_dump(mode="json"),
                "profit_ticket": data["ticket"],
                **(
                    {"profit_protection_settings": data["profit_protection_settings"]}
                    if "profit_protection_settings" in data
                    else {}
                ),
                "entry_rule": a.entry_rule,
                "strategy": data.get("strategy", {}),
            },
            result="pending",
        )
        db.add(signal)
        await db.flush()
        settings = SimulationSettings.model_validate(data["settings"])
        if data["route"] == "paper":
            bet = open_bet(run, settings, signal, assessment, utc(order.at))
            bet.assessment = dict(signal.assessment)
            bet.virtual_stake = Decimal(data["stake"])
            bet.risk_version = "shock-profit-protection-v1"
            db.add(bet)
            stats = SimulationStats.model_validate(run.stats)
            stats.opened(bet)
            run.stats = stats.model_dump(mode="json")
            run.total_bets += 1
        else:
            episode = (
                await db.get(RecoveryEpisode, UUID(data["episode"])) if data["episode"] else None
            )
            shadow = recovery.open_shadow(run, settings, episode, signal, utc(order.at))
            shadow.hypothetical_stake = Decimal(data["stake"])
            if data["route"] == "profit":
                shadow.version = "shock-profit-shadow-v1"
            db.add(shadow)
        db.add(
            SimulationDecision(
                simulation_session_id=run.id,
                event_signal_id=signal.id,
                symbol=a.symbol,
                horizon_minutes=a.horizon,
                decided_at=order.at,
                reason="opened" if data["route"] == "paper" else "shadow_opened",
            )
        )
        order.status = "opened"
        return signal if data["route"] == "paper" else None
    else:
        signal = await db.get(EventShadowSignal, order.id)
        assert signal is not None
        if tick is None:
            result = "missing"
        elif tick.price == signal.reference_price:
            result = "tie"
        else:
            result = (
                "win"
                if (tick.price > signal.reference_price) == (a.direction == "higher")
                else "loss"
            )
        signal.result, signal.settled_at = result, instant(ms)
        signal.settled_price = tick.price if tick else None
        order.status = result if tick else "missing_expiry"
        return None


async def touch(db: AsyncSession, symbol: str, tick: Tick | None, ms: int) -> int:
    repo = SimulatorRepository(db)
    await repo.lock()
    rows = list(
        await db.scalars(
            select(ShockRequest)
            .where(ShockRequest.status.in_(LIVE))
            .order_by(ShockRequest.expiry, ShockRequest.id)
        )
    )
    settled = False
    paper_opens: list[EventShadowSignal] = []
    for row in rows:
        target = round(
            utc(row.target if row.status == "requested" else row.expiry).timestamp() * 1000
        )
        missing = ms >= target + 1000
        matching = (
            tick
            and symbol == row.symbol
            and tick.fresh(ms)
            and target <= ms < target + 1000
            and target <= tick.event < target + 1000
        )
        if missing or matching:
            settled |= row.status == "opened"
            opened = await mark(db, row, None if missing else tick, ms)
            if opened is not None:
                paper_opens.append(opened)
    events = prepare_opened(paper_opens, instant(ms), shock_paper=True) if paper_opens else ()
    if settled:
        await db.flush()
        await process_tick(db, at=instant(ms), ordinary_enabled=True)
    else:
        await db.commit()
    # process_tick also commits. Only release the immutable events after either commit succeeds.
    if events:
        try:
            await publish_qualified(events)
        except Exception as error:
            await logger.awarning(
                "signal_broadcast_publish_failed", error_type=type(error).__name__
            )
    return sum(row.status in LIVE for row in rows)

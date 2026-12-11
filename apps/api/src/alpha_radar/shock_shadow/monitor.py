"""Read-only views of the live scanner and committed paper decisions."""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.event_contracts.shadow_strategy import Candle, rsi_series
from alpha_radar.event_contracts.strategy import utc

from .horizon_policy import PULLBACK, REVERSAL
from .horizon_policy import VERSION as HORIZON_VERSION
from .models import ShockRequest
from .rules import ALL_HORIZONS, ASSETS, VERSION, VOLUME_MULTIPLE, M, instant

HEALTH_KEY = "alpha-radar:shock-paper:scan"


def enabled() -> bool:
    settings = get_settings()
    return settings.event_shock_paper_enabled and settings.event_simulator_enabled


class VolumeNotice(BaseModel):
    id: UUID
    symbol: str
    horizon: int
    period: int
    expires_at: datetime
    dedup_until: datetime


class ScanSlot(BaseModel):
    symbol: str
    period: int
    horizon: int
    bucket: int
    multiple: float
    rsi: float
    reason: str
    notice: VolumeNotice | None = None
    strategy: str = VERSION
    environment: str | None = None


def describe(
    symbol: str,
    period: int,
    at: int,
    prior: list[Candle],
    minutes: list[Candle],
    *,
    triggered: bool,
) -> ScanSlot:
    # Called only after detect() has validated both causal series.
    baseline = sum(c.volume or 0 for c in prior[-20:]) / 20
    bucket = (at - 1) // (period * M) * period * M
    volume = 0.0
    first = None
    for candle in minutes:
        volume += candle.volume or 0
        if first is None and baseline > 0 and volume / baseline >= VOLUME_MULTIPLE:
            first = candle.closed
    multiple = volume / baseline if baseline > 0 else 0
    rsi = rsi_series([*prior, minutes[-1]])[-1]
    up = max(c.high for c in minutes) > max(c.high for c in prior[-20:])
    down = min(c.low for c in minutes) < min(c.low for c in prior[-20:])
    horizon = ALL_HORIZONS[period]
    notice = None
    if baseline <= 0:
        reason = "volume_unavailable"
    elif first is None:
        reason = "waiting_volume"
    elif triggered:
        reason = "qualified"
    elif up and down:
        reason = "both_extremes"
    elif not up and not down:
        reason = "no_breakout"
    elif up and rsi < 70 or down and rsi > 30:
        reason = "rsi_not_extreme"
    else:
        reason = "first_alert_only"
    if first is not None and horizon <= 30 and first + timedelta(minutes=1) > instant(at):
        notice = VolumeNotice(
            id=uuid5(NAMESPACE_URL, f"volume/{VERSION}/{ASSETS[symbol]}/{period}/{bucket}"),
            symbol=symbol,
            period=period,
            horizon=horizon,
            expires_at=first + timedelta(minutes=1),
            dedup_until=instant(bucket + (period + 2) * M),
        )
    return ScanSlot(
        symbol=symbol,
        period=period,
        horizon=horizon,
        bucket=bucket,
        multiple=multiple,
        rsi=rsi,
        reason=reason,
        notice=notice,
    )


class ScanFrame(BaseModel):
    scan_ms: int
    slots: list[ScanSlot]
    version: str = VERSION


class EventEvidence(BaseModel):
    bucket: int
    direction: str
    multiple: float
    rsi: float
    entry_rule: str = VERSION


class PaperEvent(BaseModel):
    id: UUID
    symbol: str
    horizon: int
    bucket: int
    at: datetime
    direction: str
    status: str
    route: str
    multiple: float
    rsi: float
    strategy: str = VERSION


class MethodTotals(BaseModel):
    strategy: str
    horizon: int
    total: int = 0
    win: int = 0
    loss: int = 0
    pending: int = 0
    void: int = 0
    net_pnl: Decimal = Decimal(0)
    win_rate: Decimal | None = None


class ShockBoard(BaseModel):
    version: str = HORIZON_VERSION
    scan_at: datetime | None = None
    slots: list[ScanSlot] = []
    recent: list[PaperEvent] = []
    warnings: list[VolumeNotice] = []
    strategies: list[MethodTotals] = []


async def board(
    db: AsyncSession, redis: Redis, now: datetime, session_id: UUID | None
) -> ShockBoard:
    result = ShockBoard()
    if session_id is None:
        return result
    result.strategies = await method_totals(db, session_id)
    rows = await db.scalars(
        select(ShockRequest)
        .where(
            ShockRequest.session_id == session_id,
        )
        .order_by(ShockRequest.at.desc(), ShockRequest.id)
        .limit(24)
    )
    opened_or_pending: set[tuple[str, int, int]] = set()
    for row in rows:
        try:
            a = EventEvidence.model_validate(row.evidence.get("alert"))
        except ValidationError:
            continue
        result.recent.append(
            PaperEvent(
                id=row.id,
                symbol=row.symbol,
                horizon=row.horizon,
                bucket=a.bucket,
                at=utc(row.at),
                direction=a.direction,
                status=row.status,
                route=str(row.evidence["route"]),
                multiple=a.multiple,
                rsi=a.rsi,
                strategy=a.entry_rule,
            )
        )
        if row.status in ("requested", "opened", "win", "loss", "tie", "missing_expiry"):
            opened_or_pending.add((row.symbol, row.horizon, a.bucket))
    try:
        raw = await redis.get(HEALTH_KEY)
        if isinstance(raw, str | bytes):
            frame = ScanFrame.model_validate_json(raw)
            if timedelta(0) <= now - instant(frame.scan_ms) < timedelta(seconds=90):
                result.scan_at = instant(frame.scan_ms)
                result.version = frame.version
                result.slots = frame.slots
                result.warnings = [
                    s.notice
                    for s in frame.slots
                    if s.notice
                    and now < s.notice.expires_at
                    and (s.symbol, s.horizon, s.bucket) not in opened_or_pending
                ]
    except (RedisError, ValidationError):
        pass
    return result


async def method_totals(db: AsyncSession, session_id: UUID) -> list[MethodTotals]:
    from alpha_radar.event_simulator.models import SimulationBet

    method = SimulationBet.assessment["entry_rule"].as_string()
    rows = await db.execute(
        select(
            method,
            func.count(),
            func.sum(case((SimulationBet.status == "win", 1), else_=0)),
            func.sum(case((SimulationBet.status == "loss", 1), else_=0)),
            func.sum(case((SimulationBet.status == "active", 1), else_=0)),
            func.sum(case((SimulationBet.status == "void", 1), else_=0)),
            func.coalesce(func.sum(SimulationBet.net_pnl), 0),
        )
        .where(
            SimulationBet.simulation_session_id == session_id,
            method.in_((REVERSAL, PULLBACK)),
        )
        .group_by(method)
    )
    values = {
        name: MethodTotals(strategy=name, horizon=h) for name, h in ((REVERSAL, 10), (PULLBACK, 30))
    }
    for row in rows:
        name, total, win, loss, pending, void, pnl = cast(
            tuple[str, int, int, int, int, int, Decimal], tuple(row)
        )
        values[name] = MethodTotals(
            strategy=name,
            horizon=values[name].horizon,
            total=total,
            win=win,
            loss=loss,
            pending=pending,
            void=void,
            net_pnl=pnl,
            win_rate=Decimal(win) / Decimal(win + loss) if win + loss else None,
        )
    return list(values.values())


def paper_route(assessment: dict[str, object]) -> Literal["paper", "shadow"] | None:
    ticket = assessment.get("profit_ticket")
    if isinstance(ticket, dict):
        route = cast(dict[str, object], ticket).get("route")
        if route == "paper":
            return "paper"
        if route == "recovery_shadow":
            return "shadow"
    return None

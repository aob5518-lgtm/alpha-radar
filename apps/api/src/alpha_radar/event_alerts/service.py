from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

import structlog
from pydantic import BaseModel
from sqlalchemy import Select, and_, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.event_alerts.models import AlertActivation, PushDevice, SignalAlert, SignalDelivery
from alpha_radar.event_alerts.push import key_string
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_rules import FRESHNESS, ORDINARY_MIN, STRONG_MIN, VERSION
from alpha_radar.event_contracts.strategy import utc
from alpha_radar.event_simulator.recovery_views import LiveRecoveryMode, live_status
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import frozen_assessment, is_ordinary
from alpha_radar.event_simulator.schemas import DecisionReason
from alpha_radar.shock_shadow.monitor import enabled as shock_enabled
from alpha_radar.shock_shadow.monitor import paper_route
from alpha_radar.shock_shadow.rules import VERSION as SHOCK_VERSION

MAX_DEVICES = 8
WINDOWS = {10: 60, 30: 120}
MAX_WINDOW = timedelta(seconds=max(WINDOWS.values()))
ACTIVE_STATES = ("STRONG_HIGHER", "STRONG_LOWER")
logger = structlog.get_logger(__name__)


def alerts_enabled() -> bool:
    settings = get_settings()
    return settings.event_alerts_enabled and settings.event_signal_shadow_enabled


def reference_expiry(
    signal: EventShadowSignal, now: datetime, *, allow_ordinary: bool = False
) -> datetime | None:
    seconds = WINDOWS.get(signal.horizon_minutes)
    ordinary = allow_ordinary and is_ordinary(signal)
    if signal.version == SHOCK_VERSION:
        if not (
            shock_enabled()
            and seconds
            and signal.symbol in ("BTCUSDT", "ETHUSDT")
            and signal.direction in ("higher", "lower")
            and signal.result == "pending"
            and paper_route(signal.assessment)
            and utc(signal.generated_at) <= now
        ):
            return None
        deadline = min(
            utc(signal.expires_at), utc(signal.generated_at) + timedelta(seconds=seconds)
        )
        return deadline if now < deadline else None
    if (
        signal.version != VERSION
        or signal.symbol not in ("BTCUSDT", "ETHUSDT")
        or seconds is None
        or signal.result != "pending"
        or signal.direction not in ("higher", "lower")
        or (
            not ordinary
            and (
                signal.score < STRONG_MIN
                or signal.assessment.get("state") != f"STRONG_{signal.direction.upper()}"
            )
        )
        or utc(signal.generated_at) > now
    ):
        return None
    deadline = min(utc(signal.expires_at), utc(signal.generated_at) + timedelta(seconds=seconds))
    if ordinary:
        if frozen_assessment(signal) is None:
            return None
        deadline = min(deadline, utc(signal.confirmed_at) + FRESHNESS)
    return deadline if now < deadline else None


async def enqueue(
    db: AsyncSession, now: datetime, push_available: bool, *, ordinary_enabled: bool = False
) -> int:
    # The first enabled worker tick is the activation boundary. This persists
    # across worker restarts and excludes signals from the legacy rollout.
    await db.execute(
        insert(AlertActivation).values(id=1, activated_at=now).on_conflict_do_nothing()
    )
    started = await db.scalar(select(AlertActivation.activated_at).where(AlertActivation.id == 1))
    assert started is not None
    repo = SimulatorRepository(db)
    strong_scope = and_(
        EventShadowSignal.score >= STRONG_MIN,
        EventShadowSignal.assessment["state"].as_string().in_(ACTIVE_STATES),
    )
    scope = strong_scope
    if ordinary_enabled:
        scope = or_(
            strong_scope,
            and_(
                EventShadowSignal.confirmed_at >= started,
                EventShadowSignal.score >= ORDINARY_MIN,
                EventShadowSignal.score < STRONG_MIN,
                EventShadowSignal.assessment["state"].as_string().in_(("HIGHER", "LOWER")),
            ),
        )
    version = SHOCK_VERSION if shock_enabled() else VERSION
    signals = await db.scalars(
        select(EventShadowSignal)
        .where(
            EventShadowSignal.version == version,
            EventShadowSignal.generated_at > max(utc(started), now - MAX_WINDOW),
            EventShadowSignal.generated_at <= now,
            EventShadowSignal.expires_at > now,
            EventShadowSignal.result == "pending",
            EventShadowSignal.horizon_minutes.in_(WINDOWS.keys())
            if version == SHOCK_VERSION
            else scope,
            ~select(SignalAlert.signal_id)
            .where(SignalAlert.signal_id == EventShadowSignal.id)
            .exists(),
        )
        .order_by(EventShadowSignal.generated_at, EventShadowSignal.id)
    )
    devices = (
        list(
            await db.scalars(
                select(PushDevice.id)
                .where(PushDevice.enabled.is_(True))
                .order_by(PushDevice.id)
                .limit(MAX_DEVICES)
            )
        )
        if push_available
        else []
    )
    count = 0
    for signal in signals:
        ordinary = ordinary_enabled and is_ordinary(signal)
        deadline = reference_expiry(signal, now, allow_ordinary=ordinary)
        if deadline is None:
            continue
        if ordinary and not await repo.has_closed_trigger(signal):
            continue
        created = await db.scalar(
            insert(SignalAlert)
            .values(signal_id=signal.id, queued_at=now, expires_at=deadline)
            .on_conflict_do_nothing()
            .returning(SignalAlert.signal_id)
        )
        if created is None:
            continue
        count += 1
        db.add_all(
            [
                SignalDelivery(
                    signal_id=created,
                    device_id=device,
                    status="queued",
                    attempt_count=0,
                    retry_at=now,
                )
                for device in devices
            ]
        )
    return count


class SignalView(BaseModel):
    version: str = VERSION
    entry_rule: str | None = None
    route: Literal["paper", "shadow"] | None = None
    signal_id: UUID
    symbol: str
    horizon_minutes: int
    direction: str
    score: int
    generated_at: datetime
    expires_at: datetime


class SignalFeed(BaseModel):
    server_now: datetime
    signals: list[SignalView]
    simulator_recovery: LiveRecoveryMode | Literal["unavailable"] | None = None
    simulator_decisions: dict[UUID, DecisionReason] = {}


class SignalDetail(BaseModel):
    server_now: datetime
    signal: SignalView | None


def signal_view(alert: SignalAlert, signal: EventShadowSignal) -> SignalView:
    return SignalView(
        version=signal.version,
        entry_rule=str(signal.assessment["entry_rule"])
        if signal.assessment.get("entry_rule")
        else None,
        route=paper_route(signal.assessment) if signal.version == SHOCK_VERSION else None,
        signal_id=signal.id,
        symbol=signal.symbol,
        horizon_minutes=signal.horizon_minutes,
        direction=signal.direction,
        score=signal.score,
        generated_at=utc(signal.generated_at),
        expires_at=utc(alert.expires_at),
    )


def alert_query() -> Select[tuple[SignalAlert, EventShadowSignal]]:
    return select(SignalAlert, EventShadowSignal).join(
        EventShadowSignal, SignalAlert.signal_id == EventShadowSignal.id
    )


async def active_feed(
    db: AsyncSession, now: datetime, *, include_simulator: bool = False
) -> SignalFeed:
    rows = (
        await db.execute(
            alert_query()
            .where(
                SignalAlert.expires_at > now,
                EventShadowSignal.version == (SHOCK_VERSION if shock_enabled() else VERSION),
            )
            .order_by(EventShadowSignal.generated_at.desc(), SignalAlert.signal_id)
        )
    ).tuples()
    signals = [signal_view(alert, signal) for alert, signal in rows]
    feed = SignalFeed(server_now=now, signals=signals)
    if include_simulator and signals and get_settings().event_simulator_enabled:
        try:
            async with db.begin_nested():
                mode, decisions = await live_status(db, [signal.signal_id for signal in signals])
        except Exception as exc:
            logger.warning("simulator_recovery_status_unavailable", error_type=type(exc).__name__)
            feed.simulator_recovery = "unavailable"
        else:
            feed.simulator_recovery, feed.simulator_decisions = mode, decisions
    return feed


async def detail(db: AsyncSession, signal_id: UUID, now: datetime) -> SignalDetail:
    row = (
        (await db.execute(alert_query().where(SignalAlert.signal_id == signal_id)))
        .tuples()
        .one_or_none()
    )
    return SignalDetail(server_now=now, signal=signal_view(*row) if row else None)


class HistoryView(SignalView):
    expired: bool
    push_status: Literal["none", "queued", "accepted", "failed", "expired", "cancelled"]


async def history(db: AsyncSession, now: datetime) -> list[HistoryView]:
    rows = (
        (
            await db.execute(
                alert_query()
                .order_by(SignalAlert.queued_at.desc(), SignalAlert.signal_id)
                .limit(25)
            )
        )
        .tuples()
        .all()
    )
    by_signal: dict[UUID, set[str]] = {}
    if rows:
        deliveries = await db.execute(
            select(SignalDelivery.signal_id, SignalDelivery.status).where(
                SignalDelivery.signal_id.in_([row[0].signal_id for row in rows])
            )
        )
        for signal_id, delivery_status in deliveries.tuples():
            by_signal.setdefault(signal_id, set()).add(delivery_status)
    result: list[HistoryView] = []
    for alert, signal in rows:
        statuses = by_signal.get(signal.id, set())
        expired = utc(alert.expires_at) <= now
        status: Literal["none", "queued", "accepted", "failed", "expired", "cancelled"]
        if "accepted" in statuses:
            status = "accepted"
        elif "failed" in statuses:
            status = "failed"
        elif statuses and (expired or "expired" in statuses):
            status = "expired"
        elif statuses & {"queued", "sending"}:
            status = "queued"
        elif statuses:
            status = "cancelled"
        else:
            status = "none"
        result.append(
            HistoryView(
                **signal_view(alert, signal).model_dump(), expired=expired, push_status=status
            )
        )
    return result


def push_payload(
    device: PushDevice, signal: EventShadowSignal | None, deadline: datetime
) -> dict[str, str]:
    zh = device.locale == "zh-CN"
    if signal is None:
        return {
            "title": "ALPHA RADAR",
            "body": "测试提醒 · 非真实策略信号" if zh else "Test alert · No strategy signal",
            "test": "true",
        }
    body = "新的事件合约信号 · 点击查看" if zh else "New Event Contract signal · Tap to view"
    if device.detailed:
        direction = "上涨" if signal.direction == "higher" else "下跌"
        duration = f"{signal.horizon_minutes}分钟" if zh else f"{signal.horizon_minutes}m"
        score = "证据评分" if zh else "Evidence score"
        body = (
            f"{signal.symbol}｜{duration}｜{direction if zh else signal.direction.upper()}\n"
            f"{score}：{signal.score}/100"
        )
    title = "ALPHA RADAR · 新信号" if zh else "ALPHA RADAR · New signal"
    if signal.version == SHOCK_VERSION:
        title = "ALPHA RADAR · 模拟开仓" if zh else "ALPHA RADAR · Paper entry"
        if device.detailed:
            route = (
                ("正式模拟" if zh else "Paper")
                if paper_route(signal.assessment) == "paper"
                else ("影子单" if zh else "Shadow")
            )
            side = (
                ("看涨" if signal.direction == "higher" else "看跌")
                if zh
                else signal.direction.upper()
            )
            entry_rule = signal.assessment.get("entry_rule")
            method = (
                ("趋势回踩" if zh else "Trend pullback")
                if entry_rule == "horizon-pullback-30m-v1"
                else ("衰竭反转" if zh else "Exhaustion reversal")
                if entry_rule == "horizon-reversal-10m-v1"
                else ("放量反转" if zh else "Volume reversal")
            )
            body = f"{signal.symbol} · {signal.horizon_minutes}m · {method} · {side} · {route}"
    if ORDINARY_MIN <= signal.score < STRONG_MIN:
        title = "ALPHA RADAR · 普通信号" if zh else "ALPHA RADAR · Ordinary signal"
    return {
        "title": title,
        "body": body,
        "signal": str(signal.id),
        # Installed legacy workers can open the same UUID via the archived-link alias.
        "intent": str(signal.id),
        "expires": deadline.isoformat(),
    }


def push_topic(signal_id: UUID) -> str:
    return key_string(signal_id.bytes)

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import structlog
from sqlalchemy import select, update

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.event_alerts.early_dispatch import run_early_dispatch
from alpha_radar.event_alerts.models import PushDevice, SignalAlert, SignalDelivery
from alpha_radar.event_alerts.push import public_key, send_push
from alpha_radar.event_alerts.service import alerts_enabled, enqueue, push_payload, push_topic
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.strategy import utc
from alpha_radar.shock_shadow.monitor import enabled as shock_enabled
from alpha_radar.shock_shadow.rules import VERSION as SHOCK_VERSION
from alpha_radar.worker import app

log = structlog.get_logger()
TASK = "alpha_radar.event_alerts.dispatch"
MAX_ATTEMPTS = 3
LEASE = timedelta(seconds=8)


async def dispatch(signal_id: UUID, device_id: UUID, at: datetime | None = None) -> None:
    async with async_session_factory() as db:
        delivery = await db.get(SignalDelivery, (signal_id, device_id), with_for_update=True)
        now = at or datetime.now(UTC)
        if not delivery or delivery.status != "queued" or utc(delivery.retry_at) > now:
            return
        device = await db.get(PushDevice, device_id)
        alert = await db.get(SignalAlert, signal_id)
        signal = await db.get(EventShadowSignal, signal_id)
        if not alert or not signal:
            return
        deadline = utc(alert.expires_at)
        if deadline <= now:
            delivery.status = "expired"
            await db.commit()
            return
        if (
            not device
            or not device.enabled
            or signal.result != "pending"
            or (signal.version == SHOCK_VERSION) != shock_enabled()
        ):
            delivery.status = "cancelled"
            await db.commit()
            return
        now = at or datetime.now(UTC)
        if deadline <= now:
            delivery.status = "expired"
            await db.commit()
            return
        delivery.status = "sending"
        delivery.attempt_count += 1
        delivery.attempted_at = delivery.attempted_at or now
        delivery.retry_at = now + LEASE
        await db.commit()
        result = await send_push(
            device, push_payload(device, signal, deadline), deadline, push_topic(signal_id)
        )
        completed = at or datetime.now(UTC)
        await db.refresh(delivery, with_for_update=True)
        if delivery.status != "sending":
            return
        delivery.failure_code = None if result == "accepted" else result
        if result == "accepted":
            delivery.status = "accepted"
            delivery.accepted_at = completed
            device.last_success_at = completed
        elif result == "invalid":
            delivery.status = "failed"
            device.enabled = False
        elif result == "expired":
            delivery.status = "expired"
        elif (
            result == "retry"
            and delivery.attempt_count < MAX_ATTEMPTS
            and completed + timedelta(seconds=5) < deadline
        ):
            delivery.status = "queued"
            delivery.retry_at = completed + timedelta(seconds=2)
        else:
            delivery.status = "failed"
        await db.commit()
        log.info(
            "event_alert_push_attempt",
            signal_id=str(signal_id),
            attempt=delivery.attempt_count,
            result=result,
            dispatch_ms=int((now - utc(signal.generated_at)).total_seconds() * 1000),
        )


async def run_dispatch() -> None:
    try:
        async with async_session_factory() as db:
            now = datetime.now(UTC)
            push_available = bool(public_key())
            await enqueue(
                db,
                now,
                push_available,
                ordinary_enabled=get_settings().event_ordinary_signals_enabled,
            )
            if not push_available:
                await db.commit()
                return
            # A worker may die after the provider accepted the request. Never
            # resend an ambiguous in-flight attempt.
            await db.execute(
                update(SignalDelivery)
                .where(SignalDelivery.status == "sending", SignalDelivery.retry_at <= now)
                .values(status="failed", failure_code="attempt_outcome_unknown")
            )
            rows = (
                (
                    await db.execute(
                        select(SignalDelivery.signal_id, SignalDelivery.device_id)
                        .where(SignalDelivery.status == "queued", SignalDelivery.retry_at <= now)
                        .order_by(
                            SignalDelivery.retry_at,
                            SignalDelivery.signal_id,
                            SignalDelivery.device_id,
                        )
                        .limit(32)
                    )
                )
                .tuples()
                .all()
            )
            await db.commit()
        if rows:
            results = await asyncio.gather(
                *(dispatch(signal_id, device_id) for signal_id, device_id in rows),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    log.warning("event_alert_dispatch_failed", error_type=type(result).__name__)
    finally:
        await engine.dispose()


async def run_alert_cycle() -> None:
    await run_dispatch()
    await run_early_dispatch(bool(public_key()))


@app.task(name=TASK, soft_time_limit=12, time_limit=14, ignore_result=True)  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
def dispatch_task() -> None:
    if alerts_enabled():
        asyncio.run(run_alert_cycle())

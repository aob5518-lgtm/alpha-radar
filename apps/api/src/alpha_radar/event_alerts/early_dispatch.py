import asyncio
from datetime import UTC, datetime

import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.event_alerts.early_warning import Warning
from alpha_radar.event_alerts.models import PushDevice
from alpha_radar.event_alerts.monitor import read_monitor
from alpha_radar.event_alerts.push import send_push
from alpha_radar.event_alerts.service import MAX_DEVICES, push_topic
from alpha_radar.event_reviews.recording import record_warning_facts
from alpha_radar.shock_shadow.monitor import VolumeNotice
from alpha_radar.shock_shadow.monitor import enabled as shock_enabled

log = structlog.get_logger()


async def claim_warning(redis: Redis, warning: Warning | VolumeNotice, now: datetime) -> bool:
    if now >= min(warning.expires_at, warning.dedup_until):
        return False
    return bool(
        await redis.set(
            f"alpha-radar:event-early-warning-v1:{warning.id}",
            "seen",
            nx=True,
            exat=warning.dedup_until,
        )
    )


def warning_payload(device: PushDevice, warning: Warning | VolumeNotice) -> dict[str, str]:
    zh = device.locale == "zh-CN"
    if isinstance(warning, VolumeNotice):
        body = "检测到放量 · 点击查看" if zh else "Volume surge · Tap to view"
        if device.detailed:
            body = f"{warning.symbol} · {warning.period}m · " + (
                "成交量达到前20根均量的1.7倍，仅供观察"
                if zh
                else "Volume reached 1.7× the 20-bar mean · Observation"
            )
        return {
            "title": "Alpha Radar · 放量观察" if zh else "Alpha Radar · Volume watch",
            "body": body,
            "warning": str(warning.id),
            "expires": warning.expires_at.isoformat(),
        }
    body = "候选条件出现 · 点击查看" if zh else "A setup is developing · Tap to view"
    if device.detailed:
        direction = "潜在上涨" if warning.direction == "higher" else "潜在下跌"
        if not zh:
            direction = f"Potential {warning.direction}"
        duration = f"{warning.horizon_minutes}分钟" if zh else f"{warning.horizon_minutes}m"
        if warning.reason == "no_rejection":
            wait = "等待价格拒绝" if zh else "Awaiting price rejection"
        else:
            wait = "等待更完整的证据" if zh else "Awaiting stronger evidence"
        body = f"{warning.symbol} · {duration} · {direction} · {warning.score}/100\n{wait}"
    return {
        "title": "Alpha Radar · 提前预警" if zh else "Alpha Radar · Early warning",
        "body": body,
        "warning": str(warning.id),
        "expires": warning.expires_at.isoformat(),
    }


async def collect_warnings(
    db: AsyncSession,
    redis: Redis,
    now: datetime,
    *,
    observations: list[tuple[Warning, datetime]] | None = None,
) -> list[Warning]:
    monitor = await read_monitor(db, redis, now)
    accepted: list[Warning] = []
    for slot in monitor.signals:
        warning = slot.warning
        observed_at = datetime.now(UTC)
        if warning is None or not await claim_warning(redis, warning, observed_at):
            continue
        accepted.append(warning)
        if observations is not None:
            observations.append((warning, observed_at))
        log.info(
            "event_early_warning_observed",
            **warning.model_dump(mode="json"),
            observed_at=observed_at.isoformat(),
        )
    return accepted


async def run_early_dispatch(push_available: bool) -> None:
    observations: list[tuple[Warning, datetime]] = []
    try:
        async with (
            asyncio.timeout(4),
            async_session_factory() as db,
            Redis.from_url(get_settings().redis_url, socket_timeout=1) as redis,  # pyright: ignore[reportUnknownMemberType]
        ):
            warnings: list[Warning | VolumeNotice] = []
            if shock_enabled():
                current = await read_monitor(db, redis, datetime.now(UTC))
                if current.shock and push_available:
                    for notice in current.shock.warnings:
                        if await claim_warning(redis, notice, datetime.now(UTC)):
                            warnings.append(notice)
            else:
                warnings.extend(
                    await collect_warnings(db, redis, datetime.now(UTC), observations=observations)
                )
            if not warnings or not push_available:
                return
            devices = list(
                await db.scalars(
                    select(PushDevice)
                    .where(PushDevice.enabled.is_(True), PushDevice.early_warning.is_(True))
                    .order_by(PushDevice.id)
                    .limit(MAX_DEVICES)
                )
            )

            async def deliver(device: PushDevice, warning: Warning | VolumeNotice) -> None:
                result = await send_push(
                    device,
                    warning_payload(device, warning),
                    warning.expires_at,
                    push_topic(warning.id),
                )
                log.info(
                    "event_early_warning_push_attempt", warning_id=str(warning.id), result=result
                )

            await asyncio.gather(
                *(deliver(device, item) for item in warnings for device in devices)
            )
    except Exception as error:
        log.warning("event_early_warning_dispatch_failed", error_type=type(error).__name__)
    finally:
        await record_warning_facts(observations)
        await engine.dispose()

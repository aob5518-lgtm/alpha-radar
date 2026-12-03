from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.db.session import get_db_session
from alpha_radar.errors import AppError, app_error_handler
from alpha_radar.event_alerts import sessions
from alpha_radar.event_alerts.models import PushDevice
from alpha_radar.event_alerts.monitor import MonitorView, monitor_snapshot
from alpha_radar.event_alerts.push import public_key, push_destination, send_push, validate_keys
from alpha_radar.event_alerts.service import (
    MAX_DEVICES,
    HistoryView,
    SignalDetail,
    SignalFeed,
    active_feed,
    alerts_enabled,
    detail,
    history,
    push_payload,
)
from alpha_radar.event_alerts.sessions import problem

Database = Annotated[AsyncSession, Depends(get_db_session)]


async def authorized(request: Request) -> None:
    if not await sessions.valid(request.headers.get(sessions.SESSION_HEADER, "")):
        raise problem("operator_required", status=401)


class AlertRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[object, object, Response]]:
        handler = super().get_route_handler()

        async def uncached(request: Request) -> Response:
            try:
                response = await handler(request)
            except RequestValidationError:
                response = await app_error_handler(request, problem("invalid_request", status=422))
            except AppError as error:
                response = await app_error_handler(request, error)
            response.headers["Cache-Control"] = "private, no-store"
            return response

        return uncached


def require_alerts() -> None:
    if not alerts_enabled():
        raise problem("alerts_unavailable", status=404)


def require_monitor() -> None:
    if not get_settings().event_signal_shadow_enabled:
        raise problem("signals_unavailable", status=404)


router = APIRouter(
    prefix="/event-alerts",
    tags=["event-alerts"],
    route_class=AlertRoute,
)
alerts_only = [Depends(require_alerts)]
private = [*alerts_only, Depends(authorized)]


class PairBrowser(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=43, max_length=43)


@router.post("/session", status_code=204, dependencies=alerts_only)
async def pair_browser(payload: PairBrowser, request: Request, response: Response) -> None:
    value = await sessions.grant(payload.code, request.headers.get(sessions.SESSION_HEADER, ""))
    response.set_cookie(
        sessions.SESSION_COOKIE,
        value,
        max_age=sessions.SESSION_TTL,
        path=sessions.SESSION_PATH,
        secure=True,
        httponly=True,
        samesite="strict",
    )


@router.get("/session", status_code=204, dependencies=private)
async def session_status() -> None:
    pass


@router.delete("/session", status_code=204, dependencies=alerts_only)
async def log_out(request: Request, response: Response) -> None:
    await sessions.revoke(request.headers.get(sessions.SESSION_HEADER, ""))
    response.delete_cookie(
        sessions.SESSION_COOKIE,
        path=sessions.SESSION_PATH,
        secure=True,
        httponly=True,
        samesite="strict",
    )


class Configuration(BaseModel):
    vapid_public_key: str | None


class Subscription(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoint: str = Field(min_length=1, max_length=2048)
    p256dh: str = Field(min_length=87, max_length=87)
    auth: str = Field(min_length=22, max_length=22)
    label: str = Field(min_length=1, max_length=60)
    locale: Literal["en", "zh-CN"]
    detailed: bool = False
    early_warning: bool | None = None


class DeviceView(BaseModel):
    id: UUID
    label: str
    detailed: bool
    early_warning: bool
    enabled: bool
    last_success_at: datetime | None


class TestResult(BaseModel):
    provider_accepted: bool


def device_view(device: PushDevice) -> DeviceView:
    return DeviceView(
        id=device.id,
        label=device.label,
        detailed=device.detailed,
        early_warning=device.early_warning,
        enabled=device.enabled,
        last_success_at=device.last_success_at,
    )


@router.get("/config", dependencies=private)
async def config() -> Configuration:
    return Configuration(vapid_public_key=public_key())


@router.get("/monitor", dependencies=[Depends(require_monitor)])
async def monitor(db: Database) -> MonitorView:
    return await monitor_snapshot(db, datetime.now(UTC))


@router.get("/live", dependencies=alerts_only)
async def live(db: Database) -> SignalFeed:
    return await active_feed(db, datetime.now(UTC), include_simulator=True)


@router.get("/signals/{signal_id}", dependencies=alerts_only)
async def signal_detail(signal_id: UUID, db: Database) -> SignalDetail:
    return await detail(db, signal_id, datetime.now(UTC))


@router.get("", dependencies=private)
async def feed(db: Database) -> SignalFeed:
    return await active_feed(db, datetime.now(UTC))


@router.get("/history", dependencies=private)
async def recent(db: Database) -> list[HistoryView]:
    return await history(db, datetime.now(UTC))


@router.get("/devices", dependencies=private)
async def devices(db: Database) -> list[DeviceView]:
    rows = await db.scalars(select(PushDevice).order_by(PushDevice.created_at.desc()))
    return [device_view(device) for device in rows]


@router.post("/devices", dependencies=private)
async def subscribe(payload: Subscription, db: Database) -> DeviceView:
    if not public_key():
        raise problem("push_unavailable", status=503)
    try:
        endpoint = str(push_destination(payload.endpoint))
        validate_keys(payload.p256dh, payload.auth)
    except Exception:
        raise problem("invalid_subscription", status=422) from None
    await db.execute(text("SELECT pg_advisory_xact_lock(7852512918)"))
    device = await db.scalar(select(PushDevice).where(PushDevice.endpoint == endpoint))
    if device is None:
        if (await db.scalar(select(func.count()).select_from(PushDevice)) or 0) >= MAX_DEVICES:
            raise problem("device_limit")
        device = PushDevice(id=uuid4(), endpoint=endpoint, created_at=datetime.now(UTC))
        db.add(device)
    device.p256dh = payload.p256dh
    device.auth = payload.auth
    device.label = payload.label.strip() or "Browser"
    device.locale = payload.locale
    device.detailed = payload.detailed
    if payload.early_warning is not None:
        device.early_warning = payload.early_warning
    device.enabled = True
    await db.commit()
    await db.refresh(device)
    return device_view(device)


@router.delete("/devices/{device_id}", status_code=204, dependencies=private)
async def unsubscribe(device_id: UUID, db: Database) -> None:
    device = await db.get(PushDevice, device_id)
    if device:
        await db.delete(device)
        await db.commit()


@router.post("/devices/{device_id}/test", dependencies=private)
async def test_notice(device_id: UUID, db: Database) -> TestResult:
    if not public_key():
        raise problem("push_unavailable", status=503)
    device = await db.get(PushDevice, device_id, with_for_update=True)
    now = datetime.now(UTC)
    if not device or not device.enabled:
        raise problem("push_device_unavailable", status=404)
    if device.last_test_at and device.last_test_at > now - timedelta(seconds=15):
        raise problem("push_test_rate_limited", status=429)
    device.last_test_at = now
    await db.commit()
    result = await send_push(
        device, push_payload(device, None, now), now + timedelta(seconds=25), "test"
    )
    if result in ("accepted", "invalid"):
        if result == "accepted":
            device.last_success_at = datetime.now(UTC)
        else:
            device.enabled = False
        await db.commit()
    return TestResult(provider_accepted=result == "accepted")

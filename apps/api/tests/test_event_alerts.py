from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.assets.seed import seed_assets
from alpha_radar.config import get_settings
from alpha_radar.event_alerts import sessions
from alpha_radar.event_alerts.models import PushDevice, SignalAlert, SignalDelivery
from alpha_radar.event_alerts.push import push_destination
from alpha_radar.event_alerts.service import (
    active_feed,
    enqueue,
    history,
    push_payload,
    reference_expiry,
)
from alpha_radar.event_contracts.service import seed_indices
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_rules import STRONG_MIN, VERSION
from alpha_radar.event_simulator.integration_verify import freeze
from alpha_radar.main import app
from alpha_radar.market_data.seed import seed_market_instruments

AT = datetime(2026, 11, 29, 12, tzinfo=UTC)


@pytest.mark.parametrize("state", ["WAIT", "HIGHER", "LOWER", "STRONG_LOWER"])
def test_only_consistent_strong_signal_can_notify(state: str) -> None:
    signal = EventShadowSignal(
        version=VERSION,
        symbol="BTCUSDT",
        horizon_minutes=10,
        score=STRONG_MIN,
        direction="higher",
        assessment={"state": state},
        generated_at=AT,
        expires_at=AT + timedelta(seconds=30),
        result="pending",
    )
    assert reference_expiry(signal, AT) is None
    signal.assessment = {"state": "STRONG_HIGHER"}
    assert reference_expiry(signal, AT) == signal.expires_at
    assert reference_expiry(signal, signal.expires_at) is None
    signal.score = STRONG_MIN - 1
    assert reference_expiry(signal, AT) is None


@pytest.mark.asyncio
async def test_worker_delivers_committed_signals_once_and_preserves_history(
    session: AsyncSession,
) -> None:
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    previous = await freeze(session, "BTCUSDT", 10, "higher", AT - timedelta(minutes=1))
    await session.commit()
    assert await enqueue(session, AT, True) == 0
    await session.commit()
    generated = AT + timedelta(seconds=1)
    first = await freeze(session, "BTCUSDT", 10, "lower", generated)
    second = await freeze(session, "ETHUSDT", 30, "higher", generated)
    ordinary = await freeze(session, "ETHUSDT", 10, "lower", generated, strong=False)
    session.add(
        PushDevice(
            id=uuid4(),
            endpoint="https://fcm.googleapis.com/fcm/send/local-fixture",
            p256dh="p" * 87,
            auth="a" * 22,
            label="Fixture",
            detailed=False,
            enabled=True,
            locale="zh-CN",
            created_at=AT,
        )
    )
    await session.commit()
    assert await enqueue(session, generated, True) == 2
    await session.commit()
    assert await enqueue(session, generated, True) == 0
    assert await session.scalar(select(func.count()).select_from(SignalDelivery)) == 2
    records = (await active_feed(session, generated)).signals
    assert {row.signal_id for row in records} == {first.id, second.id}
    assert {row.horizon_minutes: row.expires_at - generated for row in records} == {
        10: timedelta(seconds=60),
        30: timedelta(seconds=120),
    }
    assert await session.get(SignalAlert, previous.id) is None
    assert await session.get(SignalAlert, ordinary.id) is None
    assert {
        row.signal_id
        for row in (await active_feed(session, generated + timedelta(seconds=60))).signals
    } == {second.id}
    assert all(item.expired for item in await history(session, generated + timedelta(seconds=120)))


def test_push_contains_only_research_fields_and_has_a_distinct_test_label() -> None:
    signal = EventShadowSignal(
        id=uuid4(), symbol="BTCUSDT", horizon_minutes=10, direction="higher", score=95
    )
    device = PushDevice(locale="zh-CN", detailed=False)
    data = push_payload(device, signal, AT)
    assert set(data) == {"title", "body", "signal", "intent", "expires"}
    assert data["signal"] == str(signal.id) and "BTC" not in data["body"]
    device.detailed = True
    assert "BTCUSDT" in push_payload(device, signal, AT)["body"]
    assert push_payload(device, None, AT) == {
        "title": "ALPHA RADAR",
        "body": "测试提醒 · 非真实策略信号",
        "test": "true",
    }


@pytest.mark.parametrize(
    "url",
    [
        "http://fcm.googleapis.com/fcm/send/a",
        "https://fcm.googleapis.com.attacker.test/fcm/send/a",
        "https://fcm.googleapis.com@127.0.0.1/fcm/send/a",
        "https://x@fcm.googleapis.com/fcm/send/a",
        "https://fcm.googleapis.com:8443/fcm/send/a",
        "https://fcm.googleapis.com/fcm/send/../a",
        "https://fcm.googleapis.com/fcm/send/a?secret=x",
        "https://web.push.apple.com/",
    ],
)
def test_push_does_not_accept_arbitrary_destinations(url: str) -> None:
    with pytest.raises((ValueError, httpx.InvalidURL)):
        push_destination(url)


def test_devices_need_private_session_and_execution_routes_are_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EVENT_ALERTS_ENABLED", "true")
    monkeypatch.setenv("EVENT_SIGNAL_SHADOW_ENABLED", "true")
    monkeypatch.setenv("EVENT_SEMI_AUTO_AVAILABLE", "true")
    monkeypatch.setenv("LIVE_EXECUTION_ENABLED", "true")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        prefix = "/api/v1/event-alerts"
        for path in ("", "/devices", "/session", "/config", "/history"):
            response = client.get(
                prefix + path, headers={"Authorization": "Bearer old-device-token"}
            )
            assert response.status_code == 401
            assert response.headers["Cache-Control"] == "private, no-store"
        monkeypatch.setattr(sessions, "valid", AsyncMock(return_value=True))
        assert client.get(prefix + "/config").json() == {"vapid_public_key": None}
        retired = "/api/v1/event-semi-auto"
        assert client.get(retired).status_code == 404
        assert client.get(retired + "/mac-executor/observation").status_code == 404
        assert client.post(f"{retired}/intents/{uuid4()}/confirm", json={}).status_code == 404
    finally:
        get_settings.cache_clear()

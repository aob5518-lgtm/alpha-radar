import asyncio
import json
import os
import socket
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import perf_counter
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import uvicorn
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from alpha_radar.api.v1.signal_broadcast import router
from alpha_radar.assets.seed import seed_assets
from alpha_radar.config import get_settings
from alpha_radar.event_contracts.service import seed_indices
from alpha_radar.event_simulator.models import SimulationBet
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import SimulationStats
from alpha_radar.event_simulator.schemas import DoublingSettings, SimulationSettings
from alpha_radar.event_simulator.service import build_run
from alpha_radar.market_data.seed import seed_market_instruments
from alpha_radar.shock_shadow.formal import reserve, touch
from alpha_radar.shock_shadow.rules import Tick, instant
from alpha_radar.signal_broadcast.hub import CHANNEL, BroadcastHub
from alpha_radar.signal_broadcast.schemas import SignalMessage
from test_shock_shadow import candidate, snapshot
from test_signal_broadcast import TOKEN, configuration, event


@asynccontextmanager
async def server(hub: BroadcastHub, *, ping_interval: float = 15) -> AsyncIterator[str]:
    app = FastAPI()
    app.state.signal_broadcast = hub
    app.include_router(router, prefix="/api/v1")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        ws="websockets",
        ws_max_size=65536,
        ws_per_message_deflate=False,
        ws_ping_interval=ping_interval,
        ws_ping_timeout=1,
        lifespan="off",
        log_config=None,
        access_log=False,
        timeout_graceful_shutdown=1,
    )
    running = uvicorn.Server(config)
    task = asyncio.create_task(running.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(5):
            while not running.started:
                if task.done():
                    task.result()
                await asyncio.sleep(0.01)
        yield f"ws://127.0.0.1:{port}/api/v1/signal-broadcast/stream"
    finally:
        running.should_exit = True
        await asyncio.wait_for(task, timeout=5)
        listener.close()


def setup(monkeypatch: pytest.MonkeyPatch) -> BroadcastHub:
    monkeypatch.setenv("EVENT_SIGNAL_SHADOW_ENABLED", "true")
    monkeypatch.setenv("EVENT_SIMULATOR_ENABLED", "true")
    monkeypatch.setenv("SIGNAL_BROADCAST_ENABLED", "true")
    monkeypatch.setenv("SIGNAL_BROADCAST_PROVIDER_ID", "alpha_radar")
    monkeypatch.setenv(
        "SIGNAL_BROADCAST_SUBSCRIBERS", json.dumps([{"id": "receiver", "token": TOKEN}])
    )
    get_settings.cache_clear()
    hub = BroadcastHub(configuration())
    hub.ready.set()
    return hub


async def test_real_upgrade_authentication_compression_ping_and_live_only_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = setup(monkeypatch)
    try:
        async with server(hub) as url:
            for headers, suffix, code in (
                ({}, "", 401),
                ({"Authorization": "Bearer wrong"}, "", 401),
                ({"Authorization": f"Bearer {TOKEN}"}, "?token=forbidden", 400),
            ):
                with pytest.raises(InvalidStatus) as denied:
                    async with connect(url + suffix, additional_headers=headers):
                        pytest.fail("Invalid subscription was upgraded")
                assert denied.value.response.status_code == code
            headers = {"Authorization": f"Bearer {TOKEN}"}
            async with (
                connect(url, additional_headers=headers) as first,
                connect(url, additional_headers=headers) as second,
            ):
                assert first.response is not None
                assert "Sec-WebSocket-Extensions" not in first.response.headers
                pong = await first.ping(b"exact-payload")
                await asyncio.wait_for(pong, 1)
                # The heartbeat works without any business signal or fabricated heartbeat JSON.
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(first.recv(), 0.02)
                with pytest.raises(InvalidStatus) as limited:
                    async with connect(url, additional_headers=headers):
                        pytest.fail("Per-subscriber connection limit was bypassed")
                assert limited.value.response.status_code == 429
                current = event(datetime.now(UTC), multiplier=1.5)
                hub.dispatch(current.model_dump_json(by_alias=True))
                expected = current.message.model_dump_json(by_alias=True)
                raw = await asyncio.wait_for(first.recv(), 1)
                assert raw == expected
                assert json.loads(raw)["data"]["doublingMultiplier"] == 1.5
                assert await asyncio.wait_for(second.recv(), 1) == expected
            await asyncio.sleep(0.01)
            assert not hub.clients
            old = event(datetime.now(UTC))
            hub.dispatch(old.model_dump_json(by_alias=True))
            async with connect(url, additional_headers=headers) as recovered:
                # Even if an old event arrives late on the relay, it must not be replayed.
                hub.dispatch(old.model_dump_json(by_alias=True))
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(recovered.recv(), 0.02)
                current = event(datetime.now(UTC), identifier="b" * 32)
                hub.dispatch(current.model_dump_json(by_alias=True))
                assert await asyncio.wait_for(
                    recovered.recv(), 1
                ) == current.message.model_dump_json(by_alias=True)
                hub.disconnect()
                with pytest.raises(ConnectionClosed) as closed:
                    await asyncio.wait_for(recovered.recv(), 1)
                assert closed.value.rcvd is not None and closed.value.rcvd.code == 1013
    finally:
        get_settings.cache_clear()


async def test_real_message_size_limit_and_no_client_business_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = setup(monkeypatch)
    try:
        async with server(hub) as url:
            headers = {"Authorization": f"Bearer {TOKEN}"}
            async with connect(url, additional_headers=headers) as client:
                await client.send("x" * (65536 + 1))
                with pytest.raises(ConnectionClosed) as closed:
                    await client.recv()
                assert closed.value.rcvd is not None and closed.value.rcvd.code == 1009
            async with connect(url, additional_headers=headers) as client:
                await client.send('{"type":"subscribe"}')
                with pytest.raises(ConnectionClosed) as closed:
                    await client.recv()
                assert closed.value.rcvd is not None and closed.value.rcvd.code == 1008
    finally:
        get_settings.cache_clear()


async def test_real_redis_relay_fanout_without_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    redis_url = os.environ.get("SIGNAL_BROADCAST_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("Set SIGNAL_BROADCAST_TEST_REDIS_URL to a disposable Redis instance")
    setup(monkeypatch)
    monkeypatch.setenv("REDIS_URL", redis_url)
    get_settings.cache_clear()
    hub = BroadcastHub(get_settings())
    hub.start()
    try:
        await asyncio.wait_for(hub.ready.wait(), 3)
        async with server(hub) as url, Redis.from_url(redis_url) as redis:  # pyright: ignore[reportUnknownMemberType]
            # Publish before the subscriber connects: there is no cached snapshot to replay.
            prior = event(datetime.now(UTC) - timedelta(seconds=1))
            await redis.publish(  # pyright: ignore[reportUnknownMemberType]
                CHANNEL, prior.model_dump_json(by_alias=True)
            )
            headers = {"Authorization": f"Bearer {TOKEN}"}
            async with connect(url, additional_headers=headers) as client:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(client.recv(), 0.02)
                current = event(datetime.now(UTC))
                await redis.publish(  # pyright: ignore[reportUnknownMemberType]
                    CHANNEL, current.model_dump_json(by_alias=True)
                )
                assert await asyncio.wait_for(client.recv(), 1) == current.message.model_dump_json(
                    by_alias=True
                )
                # A relay gap closes live connections rather than silently resuming a stale queue.
                await redis.client_kill_filter(_type="pubsub")  # pyright: ignore[reportUnknownMemberType]
                with pytest.raises(ConnectionClosed) as closed:
                    await asyncio.wait_for(client.recv(), 3)
                assert closed.value.rcvd is not None and closed.value.rcvd.code == 1013
            await asyncio.wait_for(hub.ready.wait(), 3)
            async with connect(url, additional_headers=headers) as recovered:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(recovered.recv(), 0.02)
    finally:
        await hub.stop()
        get_settings.cache_clear()


async def test_funded_shock_open_reaches_authenticated_socket(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    redis_url = os.environ.get("SIGNAL_BROADCAST_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("Requires a disposable Redis instance")
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    settings = SimulationSettings(
        doubling=DoublingSettings(enabled=True, multiplier=Decimal("1.5"))
    )
    run = build_run(settings, datetime.now(UTC) - timedelta(minutes=1), "strong")
    run.stats = SimulationStats(doubling_step=1).model_dump(mode="json")
    session.add(run)
    await session.commit()
    setup(monkeypatch)
    monkeypatch.setenv("REDIS_URL", redis_url)
    get_settings.cache_clear()
    hub = BroadcastHub(get_settings())
    hub.start()
    try:
        await asyncio.wait_for(hub.ready.wait(), 3)
        async with (
            server(hub) as url,
            connect(url, additional_headers={"Authorization": f"Bearer {TOKEN}"}) as ws,
        ):
            await asyncio.sleep(0.01)
            ms = int(datetime.now(UTC).timestamp() * 1000)
            a = replace(candidate(), close_ms=ms, bucket=ms - 60_000)
            assert await reserve(session, a, snapshot(a, ms), ms)
            target = (ms // 1000 + 1) * 1000
            await asyncio.sleep(max(0, instant(target).timestamp() - datetime.now(UTC).timestamp()))
            tick = Tick(Decimal("103.25"), target, target)
            await touch(session, a.symbol, tick, target)
            raw = await asyncio.wait_for(ws.recv(), 3)
            assert json.loads(raw)["data"]["doublingMultiplier"] == 1.5
            msg = SignalMessage.model_validate_json(raw)
            bet = await session.scalar(select(SimulationBet))
            assert bet and msg.data.id == bet.event_signal_id.hex
            assert bet.virtual_stake == Decimal("1.50")
            assert msg.data.reference_price == "103.25" and msg.data.score == "0"
            await touch(session, a.symbol, tick, target)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.1)
    finally:
        await hub.stop()
        get_settings.cache_clear()


@pytest.mark.parametrize("subscribers", [1, 10])
async def test_real_redis_broadcast_latency(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], subscribers: int
) -> None:
    redis_url = os.environ.get("SIGNAL_BROADCAST_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("Set SIGNAL_BROADCAST_TEST_REDIS_URL to a disposable Redis instance")
    setup(monkeypatch)
    hub = BroadcastHub(configuration(redis_url=redis_url, signal_broadcast_per_subscriber_limit=20))
    hub.start()
    latencies: list[float] = []
    try:
        await asyncio.wait_for(hub.ready.wait(), 3)
        async with server(hub) as url, AsyncExitStack() as stack:
            clients = [
                await stack.enter_async_context(
                    connect(url, additional_headers={"Authorization": f"Bearer {TOKEN}"})
                )
                for _ in range(subscribers)
            ]
            redis = await stack.enter_async_context(Redis.from_url(redis_url))  # pyright: ignore[reportUnknownMemberType]
            for sample in range(110):
                current = event(datetime.now(UTC), identifier=uuid4().hex)
                wire = current.message.model_dump_json(by_alias=True)
                encoded = current.model_dump_json(by_alias=True)
                started = perf_counter()
                await redis.publish(CHANNEL, encoded)  # pyright: ignore[reportUnknownMemberType]
                received = await asyncio.wait_for(
                    asyncio.gather(*(client.recv() for client in clients)), timeout=2
                )
                elapsed = (perf_counter() - started) * 1000
                assert received == [wire] * subscribers
                if sample >= 10:
                    latencies.append(elapsed)
        ordered = sorted(latencies)
        with capsys.disabled():
            print(
                json.dumps(
                    {
                        "benchmark": "redis_publish_to_all_websocket_clients_received_ms",
                        "subscribers": subscribers,
                        "samples": len(ordered),
                        "warmup": 10,
                        "p50_ms": round(ordered[49], 3),
                        "p95_ms": round(ordered[94], 3),
                        "p99_ms": round(ordered[98], 3),
                        "max_ms": round(ordered[-1], 3),
                    }
                )
            )
    finally:
        await hub.stop()
        get_settings.cache_clear()

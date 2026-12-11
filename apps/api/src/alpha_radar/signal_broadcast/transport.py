import asyncio
import hmac
from datetime import UTC, datetime
from time import perf_counter

import structlog
from fastapi import WebSocket, WebSocketDisconnect
from starlette.responses import JSONResponse

from alpha_radar.config import Settings
from alpha_radar.signal_broadcast.hub import BroadcastHub, Subscriber

logger = structlog.get_logger(__name__)


def authenticate(headers: list[str], settings: Settings) -> str | None:
    if len(headers) != 1 or len(headers[0]) > 300:
        return None
    scheme, separator, token = headers[0].partition(" ")
    if not separator or scheme.lower() != "bearer" or not token or not token.isascii():
        return None
    matched: str | None = None
    for subscriber in settings.signal_broadcast_subscribers:
        if hmac.compare_digest(token, subscriber.token.get_secret_value()):
            matched = subscriber.id
    return matched


async def deny(websocket: WebSocket, status: int, code: str) -> None:
    if "websocket.http.response" in websocket.scope.get("extensions", {}):
        await websocket.send_denial_response(
            JSONResponse(
                {"error": {"code": code, "message": "Signal subscription unavailable."}},
                status_code=status,
                headers={"WWW-Authenticate": "Bearer"} if status == 401 else None,
            )
        )
    else:
        # ASGI servers without the denial extension return HTTP 403 before upgrade.
        await websocket.close(code=1008)


async def write_signals(websocket: WebSocket, client: Subscriber, settings: Settings) -> None:
    while True:
        delivery = await client.queue.get()
        if delivery is None:
            await websocket.close(code=1013)
            return
        message = delivery.event.message
        remaining = (message.data.expiry - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            client.expired += 1
            continue
        try:
            async with asyncio.timeout(
                min(remaining, settings.signal_broadcast_send_timeout_seconds)
            ):
                await websocket.send_text(delivery.wire)
        except TimeoutError:
            await websocket.close(code=1013)
            return
        client.sent += 1
        now = datetime.now(UTC)
        await logger.ainfo(
            "signal_broadcast_transport_written",
            signal_id=message.data.id,
            subscriber_id=client.subscriber_id,
            generated_to_write_ms=round((now - message.data.occurrence).total_seconds() * 1000, 3),
            qualified_to_write_ms=round(
                (now - datetime.fromisoformat(delivery.event.qualified_at)).total_seconds() * 1000,
                3,
            ),
            relay_to_write_ms=round((perf_counter() - delivery.received_at) * 1000, 3),
        )


async def read_disconnect(websocket: WebSocket) -> None:
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return
        if message["type"] == "websocket.receive":
            # V1 has no login, subscription or business ACK messages.
            await websocket.close(code=1008)
            return


async def serve(
    websocket: WebSocket, hub: BroadcastHub, subscriber_id: str, settings: Settings
) -> None:
    client = hub.register(subscriber_id)
    if client is None:
        await deny(websocket, 429, "signal_connection_limit")
        return
    tasks: list[asyncio.Task[None]] = []
    try:
        await websocket.accept()
        client.connected_at = datetime.now(UTC)
        tasks = [
            asyncio.create_task(write_signals(websocket, client, settings)),
            asyncio.create_task(read_disconnect(websocket)),
        ]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except (WebSocketDisconnect, OSError):
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        hub.remove(client)
        await logger.ainfo(
            "signal_broadcast_disconnected",
            subscriber_id=subscriber_id,
            sent=client.sent,
            expired=client.expired,
            dropped=client.dropped,
        )

from typing import cast

from fastapi import APIRouter, WebSocket

from alpha_radar.config import get_settings
from alpha_radar.signal_broadcast.hub import BroadcastHub
from alpha_radar.signal_broadcast.transport import authenticate, deny, serve

router = APIRouter(prefix="/signal-broadcast", tags=["signal-broadcast"])


@router.websocket("/stream")
async def signal_stream(websocket: WebSocket) -> None:
    settings = get_settings()
    if not settings.signal_broadcast_enabled:
        await deny(websocket, 404, "signal_broadcast_disabled")
        return
    subscriber_id = authenticate(websocket.headers.getlist("authorization"), settings)
    if subscriber_id is None:
        await deny(websocket, 401, "invalid_signal_credentials")
        return
    if websocket.scope.get("query_string"):
        await deny(websocket, 400, "signal_query_forbidden")
        return
    hub = cast(BroadcastHub | None, getattr(websocket.app.state, "signal_broadcast", None))
    if hub is None or not hub.ready.is_set():
        await deny(websocket, 503, "signal_broadcast_unavailable")
        return
    await serve(websocket, hub, subscriber_id, settings)

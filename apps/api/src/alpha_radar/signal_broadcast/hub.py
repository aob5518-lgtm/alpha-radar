import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import perf_counter
from typing import cast
from uuid import UUID, uuid4

import structlog
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from alpha_radar.config import Settings
from alpha_radar.signal_broadcast.schemas import BroadcastEvent, parse_event

CHANNEL = "alpha-radar:signal-broadcast:v1"
logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Delivery:
    event: BroadcastEvent
    wire: str
    received_at: float


@dataclass(eq=False, slots=True)
class Subscriber:
    subscriber_id: str
    queue: asyncio.Queue[Delivery | None]
    id: UUID = field(default_factory=uuid4)
    connected_at: datetime | None = None
    sent: int = 0
    expired: int = 0
    dropped: int = 0


class BroadcastHub:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.ready = asyncio.Event()
        self.clients: dict[UUID, Subscriber] = {}
        self.task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self.task = asyncio.create_task(self._run(), name="signal-broadcast-relay")

    async def stop(self) -> None:
        self.disconnect()
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task

    def register(self, subscriber_id: str) -> Subscriber | None:
        if (
            not self.ready.is_set()
            or len(self.clients) >= self.settings.signal_broadcast_connection_limit
            or sum(client.subscriber_id == subscriber_id for client in self.clients.values())
            >= self.settings.signal_broadcast_per_subscriber_limit
        ):
            return None
        client = Subscriber(subscriber_id, asyncio.Queue(self.settings.signal_broadcast_queue_size))
        self.clients[client.id] = client
        return client

    def remove(self, client: Subscriber) -> None:
        self.clients.pop(client.id, None)

    def disconnect(self) -> None:
        self.ready.clear()
        for client in self.clients.values():
            client.connected_at = None
            while not client.queue.empty():
                client.queue.get_nowait()
            client.queue.put_nowait(None)

    def dispatch(self, payload: str | bytes, *, now: datetime | None = None) -> None:
        try:
            event = parse_event(payload)
        except (ValueError, UnicodeError):
            logger.warning("signal_broadcast_invalid_event")
            return
        at = now or datetime.now(UTC)
        message = event.message
        if (
            message.provider_id != self.settings.signal_broadcast_provider_id
            or message.data.expiry <= at
            or message.data.occurrence > at + timedelta(seconds=5)
        ):
            return
        delivery = Delivery(event, message.model_dump_json(by_alias=True), perf_counter())
        for client in self.clients.values():
            # A newly connected client never receives a signal produced before its handshake.
            if client.connected_at is None or event.production <= client.connected_at:
                continue
            if client.queue.full():
                client.queue.get_nowait()
                client.dropped += 1
            client.queue.put_nowait(delivery)

    async def _run(self) -> None:
        while True:
            try:
                async with (
                    Redis.from_url(  # pyright: ignore[reportUnknownMemberType]
                        self.settings.redis_url,
                        decode_responses=True,
                        socket_connect_timeout=1,
                        socket_timeout=2,
                        retry=Retry(NoBackoff(), 0),
                    ) as redis,
                    redis.pubsub() as pubsub,  # pyright: ignore[reportUnknownMemberType]
                ):
                    await pubsub.subscribe(CHANNEL)  # pyright: ignore[reportUnknownMemberType]
                    last_pong = last_ping = perf_counter()
                    while True:
                        raw = cast(
                            dict[str, object] | None,
                            await pubsub.get_message(timeout=1),
                        )
                        if raw is not None:
                            if raw.get("type") == "subscribe":
                                # Also handles redis-py's automatic resubscription after a gap.
                                self.disconnect()
                                self.ready.set()
                                await logger.ainfo("signal_broadcast_relay_ready")
                            elif raw.get("type") == "pong":
                                last_pong = perf_counter()
                            elif raw.get("type") == "message":
                                payload = raw.get("data")
                                if isinstance(payload, str | bytes):
                                    self.dispatch(payload)
                        elapsed = perf_counter()
                        if elapsed - last_pong > 15:
                            raise TimeoutError("Broadcast relay heartbeat timed out")
                        if elapsed - last_ping >= 5:
                            await pubsub.ping()  # pyright: ignore[reportUnknownMemberType]
                            last_ping = elapsed
            except (RedisError, OSError, TimeoutError) as error:
                self.disconnect()
                await logger.awarning(
                    "signal_broadcast_relay_unavailable", error_type=type(error).__name__
                )
                await asyncio.sleep(1)

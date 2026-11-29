from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hmac import digest
from re import fullmatch
from secrets import token_urlsafe

from redis.asyncio import Redis
from redis.exceptions import RedisError

from alpha_radar.config import get_settings
from alpha_radar.event_semi_auto.service import problem

SESSION_COOKIE = "__Secure-alpha_radar_operator"
SESSION_HEADER = "X-Alpha-Radar-Operator-Session"
SESSION_PATH = "/api/v1/event-semi-auto"
SESSION_TTL = 7 * 24 * 60 * 60


def session_key(secret: str, value: str) -> str | None:
    if not fullmatch(r"[a-zA-Z0-9_-]{43}", value):
        return None
    return "alpha-radar:operator-session:" + digest(secret.encode(), value.encode(), "sha256").hex()


@asynccontextmanager
async def store() -> AsyncIterator[Redis]:
    try:
        async with Redis.from_url(  # pyright: ignore[reportUnknownMemberType]
            get_settings().redis_url, socket_connect_timeout=2, socket_timeout=2
        ) as redis:
            yield redis
    except RedisError:
        raise problem("semi_auto_unavailable", status=503) from None


async def grant(secret: str, previous: str) -> str:
    value = token_urlsafe(32)
    key = session_key(secret, value)
    assert key is not None
    old = session_key(secret, previous)
    async with store() as redis, redis.pipeline(transaction=True) as transaction:  # pyright: ignore[reportUnknownMemberType]
        transaction.set(key, "1", ex=SESSION_TTL)
        if old is not None:
            transaction.delete(old)
        await transaction.execute()
    return value


async def valid(secret: str, value: str) -> bool:
    key = session_key(secret, value)
    if key is None:
        return False
    async with store() as redis:
        return bool(await redis.exists(key))


async def revoke(secret: str, value: str) -> None:
    key = session_key(secret, value)
    if key is not None:
        async with store() as redis:
            await redis.delete(key)

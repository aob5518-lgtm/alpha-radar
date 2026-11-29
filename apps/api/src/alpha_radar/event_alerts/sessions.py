from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hashlib import sha256
from re import fullmatch
from secrets import token_urlsafe

from redis.asyncio import Redis
from redis.exceptions import RedisError

from alpha_radar.config import get_settings
from alpha_radar.errors import AppError


def problem(code: str, status: int = 409) -> AppError:
    return AppError(code, "Event alert request could not be completed", status)


SESSION_COOKIE = "__Secure-alpha_radar_operator"
SESSION_HEADER = "X-Alpha-Radar-Operator-Session"
SESSION_PATH = "/api/event-semi-auto"
SESSION_TTL = 30 * 24 * 60 * 60
PAIR_TTL = 10 * 60


def redis_key(kind: str, value: str) -> str | None:
    if not fullmatch(r"[a-zA-Z0-9_-]{43}", value):
        return None
    return f"alpha-radar:operator:{kind}:" + sha256(value.encode()).hexdigest()


@asynccontextmanager
async def store() -> AsyncIterator[Redis]:
    try:
        async with Redis.from_url(  # pyright: ignore[reportUnknownMemberType]
            get_settings().redis_url, socket_connect_timeout=2, socket_timeout=2
        ) as redis:
            yield redis
    except RedisError:
        raise problem("alerts_unavailable", status=503) from None


async def issue_pairing() -> str:
    code = token_urlsafe(32)
    key = redis_key("pair", code)
    assert key is not None
    async with store() as redis:
        await redis.set(key, "1", ex=PAIR_TTL)
    return code


async def grant(code: str, previous: str) -> str:
    pairing_key = redis_key("pair", code)
    if pairing_key is None:
        raise problem("operator_pairing_invalid", status=401)
    value = token_urlsafe(32)
    key = redis_key("session", value)
    assert key is not None
    old = redis_key("session", previous)
    async with store() as redis:
        if not await redis.getdel(pairing_key):  # pyright: ignore[reportUnknownMemberType]
            raise problem("operator_pairing_invalid", status=401)
        async with redis.pipeline(transaction=True) as transaction:  # pyright: ignore[reportUnknownMemberType]
            transaction.set(key, "1", ex=SESSION_TTL)
            if old is not None:
                transaction.delete(old)
            await transaction.execute()
    return value


async def valid(value: str) -> bool:
    key = redis_key("session", value)
    if key is None:
        return False
    async with store() as redis:
        return bool(await redis.exists(key))


async def revoke(value: str) -> None:
    key = redis_key("session", value)
    if key is not None:
        async with store() as redis:
            await redis.delete(key)

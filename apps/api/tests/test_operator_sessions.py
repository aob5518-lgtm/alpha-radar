from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from redis.asyncio import Redis
from redis.exceptions import RedisError

from alpha_radar.errors import AppError
from alpha_radar.event_semi_auto import operator_sessions as sessions


@pytest.mark.asyncio
async def test_pairing_is_single_use_and_session_can_expire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = AsyncMock()
    transaction = MagicMock()
    transaction.execute = AsyncMock()
    transaction.__aenter__ = AsyncMock(return_value=transaction)
    transaction.__aexit__ = AsyncMock(return_value=False)
    redis.pipeline = MagicMock(return_value=transaction)

    @asynccontextmanager
    async def store() -> AsyncIterator[Redis]:
        yield cast(Redis, redis)

    monkeypatch.setattr(sessions, "store", store)
    code = await sessions.issue_pairing()
    pairing_key = sessions.redis_key("pair", code)
    assert pairing_key and code not in pairing_key
    redis.set.assert_awaited_once_with(pairing_key, "1", ex=600)
    redis.getdel.side_effect = ["1", None]
    previous = "A" * 43
    session = await sessions.grant(code, previous)
    original_key = sessions.redis_key("session", session)
    assert session != code and session != previous
    assert original_key and session not in original_key
    transaction.set.assert_called_once_with(original_key, "1", ex=2592000)
    transaction.delete.assert_called_once_with(sessions.redis_key("session", previous))
    transaction.execute.assert_awaited_once()

    with pytest.raises(AppError) as failure:
        await sessions.grant(code, "")
    assert failure.value.status_code == 401

    def exists(key: str) -> int:
        return int(key == original_key)

    redis.exists.side_effect = exists
    assert await sessions.valid(session)
    assert not await sessions.valid(code)
    redis.exists.side_effect = None
    redis.exists.return_value = 0
    assert not await sessions.valid(session)
    assert not await sessions.valid("invalid")

    await sessions.revoke(session)
    redis.delete.assert_awaited_once_with(original_key)


@pytest.mark.asyncio
async def test_redis_unavailable_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = MagicMock()
    failed.__aenter__ = AsyncMock(side_effect=RedisError("redis unavailable"))
    monkeypatch.setattr(Redis, "from_url", MagicMock(return_value=failed))

    with pytest.raises(AppError) as failure:
        await sessions.valid("A" * 43)
    assert failure.value.status_code == 503

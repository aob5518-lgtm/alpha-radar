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
async def test_session_expiry_and_token_rotation(monkeypatch: pytest.MonkeyPatch) -> None:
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
    old_token = "disposable-operator-rotation-fixture-original"
    new_token = "disposable-operator-rotation-fixture-replacement"
    previous = "A" * 43
    session = await sessions.grant(old_token, previous)
    original_key = sessions.session_key(old_token, session)
    assert session != old_token and session != previous
    assert original_key and session not in original_key
    transaction.set.assert_called_once_with(original_key, "1", ex=604800)
    transaction.delete.assert_called_once_with(sessions.session_key(old_token, previous))
    transaction.execute.assert_awaited_once()

    def exists(key: str) -> int:
        return int(key == original_key)

    redis.exists.side_effect = exists
    assert await sessions.valid(old_token, session)
    assert not await sessions.valid(new_token, session)
    redis.exists.side_effect = None
    redis.exists.return_value = 0
    assert not await sessions.valid(old_token, session)
    assert not await sessions.valid(old_token, "invalid")

    await sessions.revoke(old_token, session)
    redis.delete.assert_awaited_once_with(original_key)


@pytest.mark.asyncio
async def test_redis_unavailable_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = MagicMock()
    failed.__aenter__ = AsyncMock(side_effect=RedisError("redis unavailable"))
    monkeypatch.setattr(Redis, "from_url", MagicMock(return_value=failed))

    with pytest.raises(AppError) as failure:
        await sessions.valid("disposable-operator-fixture", "A" * 43)
    assert failure.value.status_code == 503

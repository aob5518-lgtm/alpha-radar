"""PostgreSQL + Redis + real WebSocket acceptance on the disposable Compose stack."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from time import perf_counter

from sqlalchemy.ext.asyncio import AsyncSession
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.event_contracts.shadow_schemas import ShadowObservation
from alpha_radar.event_simulator.integration_verify import freeze
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.event_simulator.service import control_run, new_run, process_tick
from alpha_radar.signal_broadcast.schemas import SignalMessage


async def tick() -> dict[str, int]:
    async with async_session_factory() as db:
        return await process_tick(db)


class HeldOpeningCommit(AsyncSession):
    def __init__(self, started: asyncio.Event, release: asyncio.Event) -> None:
        super().__init__(bind=engine, expire_on_commit=False)
        self.started = started
        self.release = release

    async def commit(self) -> None:
        self.started.set()
        await self.release.wait()
        await super().commit()


async def verify() -> None:
    settings = get_settings()
    if (
        settings.app_env == "production"
        or settings.market_data_provider != "mock"
        or not settings.signal_broadcast_enabled
        or os.environ.get("SIGNAL_BROADCAST_VERIFY_DISPOSABLE") != "true"
    ):
        raise RuntimeError(
            "Broadcast fixtures require an explicitly disposable mock-provider stack"
        )
    url = "ws://127.0.0.1:8000/api/v1/signal-broadcast/stream"
    token = settings.signal_broadcast_subscribers[0].token.get_secret_value()
    try:
        with_invalid_token = {"Authorization": "Bearer deliberately-invalid"}
        try:
            async with connect(url, additional_headers=with_invalid_token):
                raise AssertionError("Invalid credentials were upgraded")
        except InvalidStatus as denied:
            assert denied.response.status_code == 401
        headers = {"Authorization": f"Bearer {token}"}
        async with connect(url, additional_headers=headers) as socket:
            pong = await socket.ping(b"disposable-acceptance")
            await asyncio.wait_for(pong, 1)
            cutoff = datetime.now(UTC).replace(second=0, microsecond=0)
            async with async_session_factory() as db:
                prior = await SimulatorRepository(db).current()
                run = await new_run(
                    db,
                    SimulationSettings(),
                    prior.id if prior else None,
                    at=cutoff - timedelta(seconds=1),
                )
                row = await freeze(db, "BTCUSDT", 10, "higher", cutoff)
                row.generated_at = datetime.now(UTC)
                await db.commit()
                observation = ShadowObservation.model_validate(row)
                run_id = run.id
            commit_started, release_commit = asyncio.Event(), asyncio.Event()
            async with HeldOpeningCommit(commit_started, release_commit) as held:
                started = perf_counter()
                opening = asyncio.create_task(process_tick(held))
                competing: asyncio.Task[dict[str, int]] | None = None
                try:
                    await asyncio.wait_for(commit_started.wait(), 2)
                    competing = asyncio.create_task(tick())
                    payload = await asyncio.wait_for(socket.recv(), 2)
                    latency = (perf_counter() - started) * 1000
                    # Real PostgreSQL transaction remains uncommitted when the client reads it.
                    assert not opening.done() and held.in_transaction()
                    async with async_session_factory() as observer:
                        assert await SimulatorRepository(observer).active(run_id) == []
                finally:
                    release_commit.set()
                    tasks = [opening] + ([competing] if competing is not None else [])
                    results = await asyncio.wait_for(asyncio.gather(*tasks), 5)
                assert sum(item["opened"] for item in results) == 1
            received = SignalMessage.model_validate_json(payload)
            assert received.data.id == observation.id.hex
            assert received.data.reference_price == format(observation.reference_price, "f")
            assert received.provider_id == settings.signal_broadcast_provider_id
            assert received.data.expiry == cutoff + timedelta(seconds=90)
            async with async_session_factory() as db:
                bets = await SimulatorRepository(db).active(run_id)
                assert len(bets) == 1 and bets[0].event_signal_id == observation.id
                await control_run(db, run_id, running=False)
                blocked = await freeze(db, "BTCUSDT", 30, "lower", cutoff)
                blocked.generated_at = datetime.now(UTC)
                await db.commit()
            assert (await tick())["opened"] == 0
            try:
                await asyncio.wait_for(socket.recv(), 0.1)
                raise AssertionError("Paused or duplicate signal was broadcast")
            except TimeoutError:
                pass
        async with connect(url, additional_headers=headers) as recovered:
            try:
                await asyncio.wait_for(recovered.recv(), 0.1)
                raise AssertionError("Reconnection replayed prior signals")
            except TimeoutError:
                pass
        print(
            json.dumps(
                {
                    "status": "passed",
                    "concurrent_opens": 1,
                    "commit_pending_at_delivery": True,
                    "paused_duplicate_reconnect": "no_messages",
                    "paper_tick_to_client_received_ms": round(latency, 3),
                }
            )
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(verify())

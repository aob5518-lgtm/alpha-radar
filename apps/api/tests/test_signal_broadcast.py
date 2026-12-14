import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import WebSocket
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.assets.seed import seed_assets
from alpha_radar.config import Settings, SignalSubscriber, get_settings
from alpha_radar.event_contracts.service import seed_indices
from alpha_radar.event_contracts.shadow_repository import ShadowRepository
from alpha_radar.event_contracts.shadow_schemas import ShadowAssessment
from alpha_radar.event_simulator import recovery, service
from alpha_radar.event_simulator.integration_verify import freeze
from alpha_radar.event_simulator.models import SimulationSession
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import SimulationStats
from alpha_radar.event_simulator.schemas import DoublingSettings, SimulationSettings
from alpha_radar.market_data.seed import seed_market_instruments
from alpha_radar.signal_broadcast import publisher
from alpha_radar.signal_broadcast.hub import BroadcastHub
from alpha_radar.signal_broadcast.schemas import (
    BroadcastEvent,
    SignalData,
    SignalMessage,
    parse_event,
    timestamp,
)
from alpha_radar.signal_broadcast.transport import authenticate, write_signals

AT = datetime(2026, 12, 5, 12, tzinfo=UTC)
TOKEN = "disposable-signal-test-credential-0001"


def configuration(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "event_signal_shadow_enabled": True,
        "event_simulator_enabled": True,
        "signal_broadcast_enabled": True,
        "signal_broadcast_provider_id": "alpha_radar",
        "signal_broadcast_subscribers": [{"id": "receiver", "token": TOKEN}],
    }
    values.update(overrides)
    return Settings.model_validate(values)


def message(
    at: datetime = AT, *, identifier: str = "a" * 32, multiplier: int | float = 1
) -> SignalMessage:
    return SignalMessage(
        version=1,
        type="signal",
        providerId="alpha_radar",
        data=SignalData(
            id=identifier,
            symbol="BTCUSDT",
            timeframe="10m",
            direction="up",
            referencePrice="91823.12345678901234567890123456789",
            score="86.25",
            doublingMultiplier=multiplier,
            occurredAt=timestamp(at),
            expiresAt=timestamp(at + timedelta(seconds=30)),
        ),
    )


def event(
    at: datetime = AT, *, identifier: str = "a" * 32, multiplier: int | float = 1
) -> BroadcastEvent:
    return BroadcastEvent(
        qualified_at=timestamp(at),
        produced_at=timestamp(at, microseconds=True),
        message=message(at, identifier=identifier, multiplier=multiplier),
    )


def test_strict_wire_contract_preserves_decimals_and_has_no_internal_fields() -> None:
    original = event()
    restored = parse_event(original.model_dump_json(by_alias=True))
    assert restored == original
    wire = restored.message.model_dump(by_alias=True)
    assert set(wire) == {"version", "type", "providerId", "data"}
    assert restored.message.data.reference_price == "91823.12345678901234567890123456789"
    assert restored.message.data.score == "86.25"
    assert restored.message.data.occurred_at == "2026-12-05T12:00:00.000Z"
    assert restored.message.data.doubling_multiplier == 1


def test_legacy_message_defaults_to_no_doubling() -> None:
    payload = event().model_dump_json(by_alias=True).replace(',"doublingMultiplier":1', "")
    assert "doublingMultiplier" not in payload
    assert parse_event(payload).message.data.doubling_multiplier == 1


def test_wire_accepts_the_maximum_effective_multiplier() -> None:
    payload = event(multiplier=1_000_000).model_dump_json(by_alias=True)
    assert parse_event(payload).message.data.doubling_multiplier == 1_000_000


@pytest.mark.parametrize(
    ("initial_stake", "step_factor", "step", "stake", "applied_factor"),
    [("0.03", "1.5", 1, "0.04", 4 / 3), ("0.01", "10", 6, "10000.00", 1_000_000)],
)
def test_multiplier_tracks_funded_amount_with_cent_truncation(
    initial_stake: str, step_factor: str, step: int, stake: str, applied_factor: int | float
) -> None:
    from test_event_simulator import signal

    row, assessment = signal(cutoff=AT)
    simulation = SimulationSettings(
        doubling=DoublingSettings(
            enabled=True, initial_stake=Decimal(initial_stake), multiplier=Decimal(step_factor)
        )
    )
    run = service.build_run(simulation, AT, "strong")
    run.stats = SimulationStats(doubling_step=step).model_dump(mode="json")
    bet = service.open_bet(run, simulation, row, assessment, AT)
    wire = publisher.opened_message(row, configuration(), AT, bet=bet)
    assert bet.virtual_stake == Decimal(stake)
    assert wire is not None and wire.data.doubling_multiplier == applied_factor


@pytest.mark.parametrize("score", ["0", "100", "0.00", "99.99999999999999999999"])
def test_score_boundaries(score: str) -> None:
    payload = message().data.model_dump(by_alias=True)
    payload["score"] = score
    assert SignalData.model_validate(payload).score == score


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("referencePrice", "0"),
        ("referencePrice", "01.2"),
        ("referencePrice", "1e5"),
        ("referencePrice", "+1"),
        ("referencePrice", "-1"),
        ("referencePrice", " 1"),
        ("referencePrice", "NaN"),
        ("referencePrice", "Infinity"),
        ("referencePrice", "1" * 129),
        ("referencePrice", 123.45),
        ("score", "100.0000000000000000001"),
        ("score", "-1"),
        ("score", None),
        ("doublingMultiplier", "1.5"),
        ("doublingMultiplier", True),
        ("doublingMultiplier", 0),
        ("doublingMultiplier", 1_000_000.1),
        ("doublingMultiplier", float("nan")),
        ("doublingMultiplier", float("inf")),
        ("symbol", "btc-usdt"),
        ("timeframe", "5m"),
        ("direction", "higher"),
        ("id", "A" * 32),
        ("occurredAt", "2026-12-05T12:00:00Z"),
        ("occurredAt", "2026-12-05T12:00:00.000+00:00"),
        ("occurredAt", "2026-13-05T12:00:00.000Z"),
        ("expiresAt", "2026-12-05T12:00:00.000Z"),
        ("origin", "internal"),
    ],
)
def test_illegal_wire_fields_are_rejected(field: str, value: object) -> None:
    payload = message().data.model_dump(by_alias=True)
    payload[field] = value
    with pytest.raises(ValidationError):
        SignalData.model_validate(payload)


@pytest.mark.parametrize("version", [True, 1.0, "1", 2])
def test_protocol_version_is_an_exact_integer(version: object) -> None:
    payload = message().model_dump(by_alias=True)
    payload["version"] = version
    with pytest.raises(ValidationError):
        SignalMessage.model_validate(payload)


@pytest.mark.parametrize("field", ["version", "type", "providerId", "data"])
def test_all_envelope_fields_are_required(field: str) -> None:
    payload = message().model_dump(by_alias=True)
    del payload[field]
    with pytest.raises(ValidationError):
        SignalMessage.model_validate(payload)


def test_duplicate_keys_and_oversize_are_rejected() -> None:
    raw = event().model_dump_json(by_alias=True)
    with pytest.raises(ValueError, match="Duplicate"):
        parse_event(raw.replace('"score":"86.25"', '"score":"85","score":"86.25"'))
    with pytest.raises(ValueError, match="size"):
        parse_event(" " * (64 * 1024 + 1))


def test_authentication_and_configuration_fail_closed() -> None:
    settings = configuration()
    assert authenticate([f"Bearer {TOKEN}"], settings) == "receiver"
    assert authenticate([f"bEaReR {TOKEN}"], settings) == "receiver"
    for headers in ([], [TOKEN], ["Bearer wrong"], [f"Bearer {TOKEN}"] * 2, ["Bearer 非ASCII"]):
        assert authenticate(headers, settings) is None
    assert TOKEN not in str(settings)
    with pytest.raises(ValidationError):
        configuration(signal_broadcast_subscribers=[])
    with pytest.raises(ValidationError):
        configuration(event_simulator_enabled=False)
    with pytest.raises(ValidationError):
        configuration(signal_broadcast_provider_id="Invalid")
    with pytest.raises(ValidationError) as duplicate:
        configuration(signal_broadcast_subscribers=[{"id": "receiver", "token": TOKEN}] * 2)
    assert TOKEN not in str(duplicate.value)
    with pytest.raises(ValidationError):
        SignalSubscriber(id="receiver", token=SecretStr(" " * 32))


async def test_live_only_fanout_and_overload_keep_latest() -> None:
    hub = BroadcastHub(configuration(signal_broadcast_queue_size=1))
    assert hub.register("receiver") is None
    hub.ready.set()
    client = hub.register("receiver")
    assert client is not None
    client.connected_at = AT
    hub.dispatch(event(AT - timedelta(seconds=1)).model_dump_json(by_alias=True), now=AT)
    hub.dispatch(event(AT).model_dump_json(by_alias=True), now=AT)
    hub.dispatch(event(AT + timedelta(seconds=6)).model_dump_json(by_alias=True), now=AT)
    hub.dispatch(event(AT - timedelta(minutes=1)).model_dump_json(by_alias=True), now=AT)
    assert client.queue.empty()
    hub.dispatch(event(AT + timedelta(seconds=1)).model_dump_json(by_alias=True), now=AT)
    hub.dispatch(
        event(AT + timedelta(seconds=2), identifier="b" * 32).model_dump_json(by_alias=True), now=AT
    )
    latest = client.queue.get_nowait()
    assert latest is not None and latest.event.message.data.id == "b" * 32
    assert client.dropped == 1
    hub.disconnect()
    assert client.queue.get_nowait() is None
    assert hub.register("receiver") is None
    hub.remove(client)
    assert not hub.clients


async def test_connections_have_independent_backpressure_and_expiry() -> None:
    class Socket:
        def __init__(self, slow: bool) -> None:
            self.slow = slow
            self.sent: list[str] = []
            self.closed: int | None = None

        async def send_text(self, value: str) -> None:
            if self.slow:
                await asyncio.sleep(10)
            self.sent.append(value)

        async def close(self, code: int) -> None:
            self.closed = code

    settings = configuration(signal_broadcast_send_timeout_seconds=0.01)
    hub = BroadcastHub(settings)
    hub.ready.set()
    fast, slow = hub.register("receiver"), hub.register("receiver")
    assert fast is not None and slow is not None
    assert hub.register("receiver") is None
    now = datetime.now(UTC)
    fast.connected_at = slow.connected_at = now - timedelta(seconds=1)
    hub.dispatch(event(now).model_dump_json(by_alias=True))
    fast.queue.put_nowait(None)
    fast_socket, slow_socket = Socket(False), Socket(True)
    await asyncio.gather(
        write_signals(cast(WebSocket, fast_socket), fast, settings),
        write_signals(cast(WebSocket, slow_socket), slow, settings),
    )
    assert len(fast_socket.sent) == 1 and not slow_socket.sent
    assert slow_socket.closed == 1013
    # A message that expired while waiting is never written.
    fast.connected_at = now - timedelta(minutes=2)
    hub.dispatch(
        event(now - timedelta(seconds=31)).model_dump_json(by_alias=True),
        now=now - timedelta(seconds=31),
    )
    fast.queue.put_nowait(None)
    await write_signals(cast(WebSocket, fast_socket), fast, settings)
    assert fast.expired == 1 and len(fast_socket.sent) == 1


async def prepare(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> SimulationSession:
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    # SQLite has no PostgreSQL advisory locks; the real-DB acceptance checks cover serialization.
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    return await service.new_run(session, SimulationSettings(), None, at=AT - timedelta(minutes=2))


@pytest.mark.parametrize(
    "condition",
    [
        "opened",
        "paused",
        "cooldown",
        "active",
        "daily_limit",
        "balance",
        "invalid",
        "regular",
        "regular_unified",
        "shadow",
    ],
)
async def test_only_normal_opens_passing_all_account_gates_are_published(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    run = await prepare(session, monkeypatch)
    monkeypatch.setattr(publisher, "get_settings", configuration)
    publish = AsyncMock()
    monkeypatch.setattr(service, "publish_qualified", publish)
    if condition == "opened":
        run.settings_snapshot = SimulationSettings(
            doubling=DoublingSettings(enabled=True, multiplier=Decimal(3))
        ).model_dump(mode="json")
    if condition == "active":
        await freeze(session, "BTCUSDT", 10, "higher", AT - timedelta(minutes=1))
        await session.commit()
        await service.process_tick(session, at=AT - timedelta(minutes=1))
        publish.reset_mock()
    elif condition == "paused":
        run.status = "paused"
    elif condition == "cooldown":
        run.cooldown_until = AT + timedelta(minutes=1)
    elif condition == "daily_limit":
        run.current_bankroll = Decimal(9500)
    elif condition == "balance":
        run.current_bankroll = Decimal("0.01")
    elif condition == "shadow":
        await recovery.activate(session, run.id, at=AT - timedelta(minutes=1))
        recovery.trigger(
            session, run, AT - timedelta(seconds=30), "loss_streak", None, draining=False
        )
    row = await freeze(
        session,
        "BTCUSDT",
        10,
        "higher",
        AT,
        closed=condition != "invalid",
        strong=condition not in ("regular", "regular_unified"),
    )
    await session.commit()

    result = await service.process_tick(
        session, at=AT, ordinary_enabled=condition == "regular_unified"
    )
    if condition in ("opened", "regular_unified"):
        sent = cast(tuple[BroadcastEvent, ...], publish.call_args.args[0])
        assert len(sent) == 1 and sent[0].message.data.id == row.id.hex
        assert sent[0].qualified_at == timestamp(AT)
        assert sent[0].message.data.doubling_multiplier == 1
    else:
        publish.assert_not_awaited()
    assert result["opened"] == (1 if condition in ("opened", "regular_unified") else 0)
    assert result["shadow_opened"] == (1 if condition == "shadow" else 0)
    publish.reset_mock()
    await service.process_tick(session, at=AT + timedelta(seconds=1))
    publish.assert_not_awaited()


async def test_failed_commit_can_publish_and_preserves_stable_identity_on_readjudication(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await prepare(session, monkeypatch)
    await freeze(session, "BTCUSDT", 10, "higher", AT)
    await session.commit()
    monkeypatch.setattr(publisher, "get_settings", configuration)
    publish = AsyncMock()
    monkeypatch.setattr(service, "publish_qualified", publish)
    real_commit = session.commit
    monkeypatch.setattr(session, "commit", AsyncMock(side_effect=RuntimeError("commit failed")))
    with pytest.raises(RuntimeError, match="commit failed"):
        await service.process_tick(session, at=AT)
    publish.assert_awaited_once()
    first = cast(tuple[BroadcastEvent, ...], publish.call_args.args[0])
    await session.rollback()
    monkeypatch.setattr(session, "commit", real_commit)
    await service.process_tick(session, at=AT + timedelta(seconds=1))
    repeated = cast(tuple[BroadcastEvent, ...], publish.call_args.args[0])
    assert first[0].message == repeated[0].message


async def test_publication_finishes_before_blocked_opening_commit(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await prepare(session, monkeypatch)
    row = await freeze(session, "BTCUSDT", 10, "higher", AT)
    await session.commit()
    monkeypatch.setattr(publisher, "get_settings", configuration)
    commit_started, release_commit, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_commit = session.commit

    async def blocked_commit() -> None:
        commit_started.set()
        await release_commit.wait()
        await real_commit()

    async def publish(events: tuple[BroadcastEvent, ...]) -> None:
        await commit_started.wait()
        assert session.in_transaction()
        assert events[0].message.data.id == row.id.hex
        delivered.set()

    monkeypatch.setattr(session, "commit", blocked_commit)
    monkeypatch.setattr(service, "publish_qualified", publish)
    task = asyncio.create_task(service.process_tick(session, at=AT))
    try:
        await asyncio.wait_for(delivered.wait(), 1)
        assert not task.done()
    finally:
        release_commit.set()
        result = await asyncio.wait_for(task, 1)
    assert result["opened"] == 1 and not session.in_transaction()


async def test_opening_commit_finishes_while_publisher_waits_and_worker_drains_it(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    committed, release_publisher, published = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_commit = session.commit

    async def commit() -> None:
        await real_commit()
        committed.set()

    async def publish(_events: tuple[BroadcastEvent, ...]) -> None:
        await committed.wait()
        await release_publisher.wait()
        published.set()

    monkeypatch.setattr(session, "commit", commit)
    monkeypatch.setattr(service, "publish_qualified", publish)
    task = asyncio.create_task(service.commit_with_broadcast(session, (event(),)))
    try:
        await asyncio.wait_for(committed.wait(), 1)
        assert not task.done() and not published.is_set()
    finally:
        release_publisher.set()
        await asyncio.wait_for(task, 1)
    assert published.is_set()


async def test_commit_failure_does_not_cancel_parallel_publisher(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed, delivered = asyncio.Event(), asyncio.Event()

    async def commit() -> None:
        failed.set()
        raise RuntimeError("commit failed")

    async def publish(_events: tuple[BroadcastEvent, ...]) -> None:
        await failed.wait()
        delivered.set()

    monkeypatch.setattr(session, "commit", commit)
    monkeypatch.setattr(service, "publish_qualified", publish)
    with pytest.raises(RuntimeError, match="commit failed"):
        await service.commit_with_broadcast(session, (event(),))
    assert delivered.is_set()


async def test_unexpected_publisher_failure_does_not_fail_opening_commit(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = AsyncMock()
    monkeypatch.setattr(session, "commit", commit)
    monkeypatch.setattr(service, "publish_qualified", AsyncMock(side_effect=RuntimeError("relay")))
    await service.commit_with_broadcast(session, (event(),))
    commit.assert_awaited_once()


async def test_worker_cancellation_drains_both_parallel_tasks(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit_started, publish_started = asyncio.Event(), asyncio.Event()
    commit_stopped, publish_stopped = asyncio.Event(), asyncio.Event()

    async def commit() -> None:
        commit_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            commit_stopped.set()

    async def publish(_events: tuple[BroadcastEvent, ...]) -> None:
        publish_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            publish_stopped.set()

    monkeypatch.setattr(session, "commit", commit)
    monkeypatch.setattr(service, "publish_qualified", publish)
    task = asyncio.create_task(service.commit_with_broadcast(session, (event(),)))
    await asyncio.wait_for(asyncio.gather(commit_started.wait(), publish_started.wait()), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert commit_stopped.is_set() and publish_stopped.is_set()


async def test_frozen_identity_new_record_tracking_and_execution_deadline(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await prepare(session, monkeypatch)
    row = await freeze(session, "BTCUSDT", 30, "lower", AT)
    row.reference_price = Decimal("91823.12345678")
    row.generated_at = AT + timedelta(seconds=40)
    repository = ShadowRepository(session)
    instrument = await repository.instrument(symbol=row.symbol)
    assert instrument is not None
    reference = await repository.reference_instrument(instrument)
    assert reference is not None
    repeated = await repository.record(
        instrument=instrument,
        reference=reference,
        horizon=30,
        assessment=ShadowAssessment.model_validate(row.assessment),
        strike=Decimal(1),
        now=AT,
    )
    assert repeated is not None and repeated.id == row.id
    settings = configuration()
    wire = publisher.opened_message(row, settings, AT + timedelta(seconds=40))
    assert wire is not None
    assert wire.data.id == row.id.hex and wire.data.direction == "down"
    assert wire.data.reference_price == "91823.12345678"
    assert wire.data.occurred_at == "2026-12-05T12:00:40.000Z"
    assert wire.data.expires_at == "2026-12-05T12:01:30.000Z"
    assert publisher.opened_message(row, settings, AT + timedelta(seconds=90)) is None


async def test_publisher_is_fail_soft_without_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = configuration()
    monkeypatch.setattr(publisher, "get_settings", lambda: settings)
    client = AsyncMock()
    client.publish.side_effect = TimeoutError("unavailable")
    client.__aenter__.return_value = client
    monkeypatch.setattr(publisher.Redis, "from_url", Mock(return_value=client))
    # Build a complete frozen row using the same paper acceptance fixture instead of fake prices.
    from test_event_simulator import signal

    now = datetime.now(UTC)
    row, assessment = signal(cutoff=now)
    simulation = SimulationSettings()
    run = service.build_run(simulation, now, "strong")
    bet = service.open_bet(run, simulation, row, assessment, now)
    events = publisher.prepare_opened([(row, bet)], now)
    row.reference_price = Decimal("1")
    await publisher.publish_qualified(events)
    client.publish.assert_awaited_once()
    data = json.loads(client.publish.call_args.args[1])["message"]["data"]
    assert data["id"] == row.id.hex
    assert data["referencePrice"] != "1"
    get_settings.cache_clear()

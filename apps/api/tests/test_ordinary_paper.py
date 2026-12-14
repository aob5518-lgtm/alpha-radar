from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.assets.seed import seed_assets
from alpha_radar.errors import AppError
from alpha_radar.event_alerts import tasks as alert_tasks
from alpha_radar.event_alerts.models import PushDevice, SignalAlert, SignalDelivery
from alpha_radar.event_alerts.service import enqueue
from alpha_radar.event_contracts.service import seed_indices
from alpha_radar.event_contracts.shadow_schemas import ShadowAssessment
from alpha_radar.event_contracts.strategy import utc
from alpha_radar.event_simulator import recovery
from alpha_radar.event_simulator.integration_verify import freeze
from alpha_radar.event_simulator.models import SimulationBet, SimulationDecision
from alpha_radar.event_simulator.recovery_models import RecoveryBet, RecoverySwitch
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import SimulationStats, is_ordinary
from alpha_radar.event_simulator.schemas import RecoverySettings, SimulationSettings
from alpha_radar.event_simulator.service import (
    build_run,
    control_run,
    new_run,
    open_bet,
    process_tick,
)
from alpha_radar.market_data.seed import seed_market_instruments

AT = datetime(2026, 12, 5, tzinfo=UTC)


async def test_unified_account_keeps_experiment_history_and_reminders(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    settings = SimulationSettings(starting_bankroll=Decimal("2000"), stake_percent=Decimal("1.25"))
    primary = await new_run(session, settings, None, at=AT - timedelta(hours=1))
    await recovery.activate(session, primary.id, at=AT - timedelta(minutes=10))
    secondary = build_run(settings, AT - timedelta(hours=1), "ordinary")
    session.add(secondary)
    await session.flush()
    old = await freeze(session, "BTCUSDT", 10, "higher", AT - timedelta(minutes=1), strong=False)
    old_bet = open_bet(
        secondary, settings, old, ShadowAssessment.model_validate(old.assessment), AT
    )
    session.add(old_bet)
    secondary.total_bets = 1
    old_stats = SimulationStats()
    old_stats.opened(old_bet)
    secondary.stats = old_stats.model_dump(mode="json")
    await session.commit()
    await enqueue(session, AT, False)
    await session.commit()
    await process_tick(session, at=AT, ordinary_enabled=True)
    assert secondary.status == "archived"
    assert old_bet.status == "active"
    assert primary.current_bankroll == Decimal("2000")
    duplicate = await session.get(SimulationDecision, (primary.id, old.id))
    assert duplicate and duplicate.reason == "duplicate_signal"

    signal_at = AT + timedelta(minutes=1)
    ordinary = await freeze(session, "BTCUSDT", 10, "higher", signal_at, strong=False)
    unclosed = await freeze(session, "ETHUSDT", 30, "higher", signal_at, strong=False, closed=False)
    device_id = uuid4()
    session.add(
        PushDevice(
            id=device_id,
            endpoint="https://fcm.googleapis.com/fcm/send/disposable-fixture",
            p256dh="p" * 87,
            auth="a" * 22,
            label="Fixture",
            detailed=False,
            enabled=True,
            locale="zh-CN",
            created_at=AT,
        )
    )
    await session.commit()
    processed = await process_tick(session, at=signal_at, ordinary_enabled=True)
    assert processed["opened"] == 1
    assert await enqueue(session, signal_at, True, ordinary_enabled=True) == 1
    await session.commit()
    assert await enqueue(session, signal_at, False, ordinary_enabled=True) == 0
    assert (await process_tick(session, at=signal_at, ordinary_enabled=True))["opened"] == 0
    assert await session.get(SignalAlert, old.id) is None
    assert await session.get(SignalAlert, unclosed.id) is None
    assert set(await session.scalars(select(SignalAlert.signal_id))) == {ordinary.id}

    next_at = signal_at + timedelta(minutes=1)
    overlapping = await freeze(session, "BTCUSDT", 10, "lower", next_at)
    await session.commit()
    assert (await process_tick(session, at=next_at, ordinary_enabled=True))["opened"] == 0
    rejected = await session.get(SimulationDecision, (primary.id, overlapping.id))
    assert rejected and rejected.reason == "existing_active_bet"

    send = AsyncMock(return_value="accepted")

    @asynccontextmanager
    async def fixture_session() -> AsyncIterator[AsyncSession]:
        yield session

    monkeypatch.setattr(alert_tasks, "send_push", send)
    monkeypatch.setattr(alert_tasks, "async_session_factory", fixture_session)
    await alert_tasks.dispatch(ordinary.id, device_id, signal_at)
    await alert_tasks.dispatch(ordinary.id, device_id, signal_at)
    send.assert_awaited_once()
    payload = send.call_args.args[1]
    assert payload["signal"] == str(ordinary.id) and "普通信号" in payload["title"]
    delivery = await session.get(SignalDelivery, (ordinary.id, device_id))
    assert delivery and delivery.status == "accepted"

    repo = SimulatorRepository(session)
    assert await repo.current("ordinary") is None
    assert (await repo.current()) is primary
    assert secondary.starting_bankroll == primary.starting_bankroll
    settled_at = signal_at + timedelta(minutes=10)
    old.settled_at = settled_at - timedelta(minutes=1)
    ordinary.settled_at = settled_at
    ordinary.settled_price = old.settled_price = Decimal(101)
    ordinary.result = old.result = "win"
    await session.commit()
    await process_tick(session, at=settled_at, ordinary_enabled=True)

    strong_at = settled_at + timedelta(minutes=1)
    strong = await freeze(session, "ETHUSDT", 10, "lower", strong_at)
    await session.commit()
    assert (await process_tick(session, at=strong_at, ordinary_enabled=True))["opened"] == 1
    assert await enqueue(session, strong_at, True, ordinary_enabled=True) == 1
    await session.commit()
    bets = {bet.event_signal_id: bet for bet in await session.scalars(select(SimulationBet))}
    assert bets[ordinary.id].simulation_session_id == primary.id
    assert bets[strong.id].simulation_session_id == primary.id
    assert bets[ordinary.id].virtual_stake == Decimal("25")
    assert bets[strong.id].virtual_stake == Decimal("25.25")
    assert bets[ordinary.id].risk_version == bets[strong.id].risk_version == "shadow-recovery-v1"
    assert primary.settings_snapshot == settings.model_dump(mode="json")
    assert len(bets) == 3

    strong.settled_at, strong.settled_price, strong.result = strong.expires_at, Decimal(101), "loss"
    await session.commit()
    await process_tick(session, at=utc(strong.expires_at), ordinary_enabled=True)
    assert secondary.current_bankroll == Decimal("2020")
    assert primary.current_bankroll == Decimal("1994.75")
    assert await repo.class_totals(primary.id, 75, 84) == (1, 1, 0, Decimal(20))
    assert await repo.class_totals(primary.id, 85, 100) == (1, 0, 1, Decimal("-25.25"))
    assert SimulationStats.model_validate(secondary.stats).overall.current_losing_streak == 0


async def test_ordinary_shadow_win_recovers_the_formal_account(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    primary = await new_run(session, SimulationSettings(), None, at=AT - timedelta(hours=1))
    await recovery.activate(session, primary.id, at=AT - timedelta(minutes=5))
    primary.risk_loss_count = 2
    recovery.trigger(
        session, primary, AT - timedelta(minutes=1), "loss_streak", None, draining=False
    )
    candidate = await freeze(session, "BTCUSDT", 10, "higher", AT, strong=False)
    await session.commit()
    assert (await process_tick(session, at=AT, ordinary_enabled=True))["shadow_opened"] == 1
    assert await session.scalar(select(SimulationBet)) is None
    shadow_bet = await session.scalar(select(RecoveryBet))
    assert shadow_bet and shadow_bet.event_signal_id == candidate.id
    end = AT + timedelta(minutes=10)
    candidate.settled_at, candidate.settled_price, candidate.result = end, Decimal(101), "win"
    await session.commit()
    assert (await process_tick(session, at=end, ordinary_enabled=True))["shadow_settled"] == 1
    switch = await session.get(RecoverySwitch, primary.id)
    assert switch and switch.recovered_at is not None
    assert primary.risk_loss_count == 0
    assert primary.current_bankroll == Decimal(10000)


@pytest.mark.parametrize(
    ("score", "eligible"), [(65, False), (74, False), (75, True), (84, True), (85, False)]
)
async def test_ordinary_score_bounds(session: AsyncSession, score: int, eligible: bool) -> None:
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    ordinary = await freeze(session, "BTCUSDT", 10, "higher", AT, strong=False)
    ordinary.score = score
    assert is_ordinary(ordinary) is eligible


@pytest.mark.parametrize("value", [0, 11, 1.5, True, "2"])
def test_recovery_thresholds_require_bounded_integers(value: object) -> None:
    for field in ("loss_limit", "win_target"):
        with pytest.raises(ValidationError):
            RecoverySettings.model_validate({field: value})


async def test_recovery_settings_preserve_manual_state_and_settlement(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    primary = await new_run(
        session, SimulationSettings(), None, at=AT - timedelta(hours=1), initialize_recovery=True
    )
    original = await freeze(session, "BTCUSDT", 10, "higher", AT, strong=False)
    await session.commit()
    assert (await process_tick(session, at=AT, ordinary_enabled=True))["opened"] == 1
    bet = await session.scalar(select(SimulationBet))
    assert bet is not None
    terms = bet.settings_snapshot.copy(), bet.virtual_stake, bet.payout_multiplier

    settings = RecoverySettings(enabled=False, loss_limit=1, win_target=10)
    with pytest.raises(AppError) as stale:
        await recovery.save_settings(session, uuid4(), settings)
    assert stale.value.status_code == 409
    await control_run(session, primary.id, running=False, at=AT + timedelta(seconds=1))
    await recovery.save_settings(session, primary.id, settings)
    assert primary.status == "paused" and primary.manual_shadow_at is None
    await control_run(session, primary.id, running=False, shadow=True, at=AT + timedelta(seconds=2))
    manual_at = primary.manual_shadow_at
    await recovery.save_settings(session, primary.id, settings)
    assert primary.status == "paused" and manual_at and primary.manual_shadow_at == manual_at
    switch = await session.get(RecoverySwitch, primary.id, populate_existing=True)
    assert switch and (switch.enabled, switch.loss_limit, switch.win_target) == (False, 1, 10)
    assert (bet.settings_snapshot, bet.virtual_stake, bet.payout_multiplier) == terms
    assert primary.current_bankroll == Decimal(10000)
    end = AT + timedelta(minutes=10)
    original.settled_at, original.settled_price, original.result = end, Decimal(99), "loss"
    await session.commit()
    assert (await process_tick(session, at=end, ordinary_enabled=True))["settled"] == 1
    assert primary.current_bankroll == Decimal(9900) and primary.status == "paused"
    assert primary.manual_shadow_at == manual_at
    assert await recovery.active_episode(session, primary.id) is None
    await control_run(session, primary.id, running=True, at=end)
    assert primary.status == "running" and primary.manual_shadow_at is None
    candidate = await freeze(session, "BTCUSDT", 10, "higher", end + timedelta(minutes=1))
    await session.commit()
    assert (await process_tick(session, at=utc(candidate.generated_at), ordinary_enabled=True))[
        "opened"
    ]
    assert await recovery.active_episode(session, primary.id) is None


async def test_automatic_shadow_counts_consecutive_wins_and_keeps_active_phase(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    primary = await new_run(
        session, SimulationSettings(), None, at=AT - timedelta(hours=1), initialize_recovery=True
    )
    primary.risk_loss_count = 1
    await recovery.save_settings(session, primary.id, RecoverySettings(loss_limit=1, win_target=2))
    assert await recovery.active_episode(session, primary.id) is None
    await process_tick(session, at=AT, ordinary_enabled=True)
    episode = await recovery.active_episode(session, primary.id)
    assert episode and episode.shadow_started_at
    for offset, (result, price, streak) in enumerate(
        [("win", 101, 1), ("missing", None, 1), ("loss", 99, 0), ("win", 101, 1), ("win", 101, 2)]
    ):
        at = AT + timedelta(minutes=1 + offset * 11)
        signal = await freeze(session, "BTCUSDT", 10, "higher", at, strong=False)
        await session.commit()
        assert (await process_tick(session, at=at, ordinary_enabled=True))["shadow_opened"] == 1
        if offset == 0:
            await recovery.save_settings(
                session, primary.id, RecoverySettings(enabled=False, loss_limit=10, win_target=2)
            )
            assert episode.ended_at is None and primary.status == "running"
        signal.settled_at, signal.result = signal.expires_at, result
        signal.settled_price = Decimal(price) if price is not None else None
        await session.commit()
        assert (await process_tick(session, at=utc(signal.expires_at), ordinary_enabled=True))[
            "shadow_settled"
        ] == 1
        assert episode.shadow_win_streak == streak
        assert (episode.ended_at is None) == (streak < 2)
        assert primary.current_bankroll == Decimal(10000)

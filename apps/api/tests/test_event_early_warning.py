from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.assets.seed import seed_assets
from alpha_radar.event_alerts import monitor
from alpha_radar.event_alerts.early_dispatch import claim_warning
from alpha_radar.event_alerts.early_warning import project
from alpha_radar.event_alerts.models import PushDevice
from alpha_radar.event_alerts.service import active_feed, enqueue
from alpha_radar.event_contracts.horizons import (
    EXTENDED_SETTLEMENT_VERSION,
    EXTENDED_VERSION,
    freshness,
    paper_snapshot_key,
)
from alpha_radar.event_contracts.service import seed_indices
from alpha_radar.event_contracts.shadow_repository import ShadowRepository
from alpha_radar.event_contracts.shadow_rules import Reason, snapshot_key
from alpha_radar.event_contracts.shadow_schemas import (
    ShadowAssessment,
    ShadowObservation,
    ShadowResponse,
)
from alpha_radar.event_simulator.integration_verify import freeze
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.event_simulator.service import new_run
from alpha_radar.market_data.seed import seed_market_instruments

AT = datetime(2026, 11, 30, 12, tzinfo=UTC)
BAR = timedelta(minutes=1)


def sample(score: int | None = 70, *, reason: Reason = "no_rejection") -> ShadowResponse:
    return ShadowResponse(
        asset_id=uuid4(),
        market_instrument_id=uuid4(),
        reference_instrument_id=uuid4(),
        symbol="BTC",
        horizon_minutes=10,
        valid_until=AT + timedelta(seconds=90),
        assessment=ShadowAssessment(
            reason=reason,
            score=score,
            as_of=AT,
            episode_at=AT - 4 * BAR,
            features={"extreme_rsi": 77.0},
            evidence={
                "rsi_extreme": True,
                "vwap_extension": True,
                "trend_conflict": False,
                "acceleration": False,
            },
        ),
    )


@pytest.mark.parametrize(
    ("score", "state"),
    [
        (None, "WAITING"),
        (0, "WAITING"),
        (64, "WAITING"),
        (65, "DEVELOPING"),
        (74, "DEVELOPING"),
        (75, "WATCH"),
        (85, "WATCH"),
        (94, "WATCH"),
    ],
)
def test_score_bands_do_not_confirm(score: int | None, state: str) -> None:
    view = project("BTCUSDT", sample(score), AT)
    assert view.state == state
    assert view.assessment.score == score
    assert (view.warning is not None) == (state != "WAITING")
    assert view.potential_direction == "lower"


@pytest.mark.parametrize(
    "reason",
    [
        "stale_data",
        "history_gap",
        "insufficient_history",
        "identity_mismatch",
        "reference_unavailable",
        "volume_unavailable",
        "macro_event",
        "trend_conflict",
        "episode_unanchored",
        "episode_already_seen",
    ],
)
def test_hard_blocker_always_wins(reason: Reason) -> None:
    view = project("BTCUSDT", sample(92, reason=reason), AT)
    assert view.state == "BLOCKED" and view.warning is None and view.reason == reason


def test_checked_evidence_and_closed_cutoff_are_required() -> None:
    candidate = sample(85)
    assert project("BTCUSDT", candidate, AT).warning
    candidate.assessment.evidence["acceleration"] = True
    assert project("BTCUSDT", candidate, AT).reason == "acceleration"
    candidate.assessment.evidence["acceleration"] = False
    candidate.assessment.evidence["trend_conflict"] = True
    assert project("BTCUSDT", candidate, AT).reason == "trend_conflict"
    candidate.assessment.evidence["trend_conflict"] = False
    candidate.assessment.evidence["vwap_extension"] = False
    assert project("BTCUSDT", candidate, AT).warning is None
    candidate.assessment.evidence["vwap_extension"] = True
    assert project("BTCUSDT", candidate, AT, seen_episode=True).reason == "episode_already_seen"
    candidate.valid_until = AT + 5 * BAR
    expired = project("BTCUSDT", candidate, AT + timedelta(seconds=90))
    assert expired.assessment.score is None and expired.warning is None
    assert project("BTCUSDT", candidate, AT - timedelta(seconds=1)).warning is None


async def test_warning_dedup_uses_exact_episode_not_candle_or_score() -> None:
    rows = sample(66)
    first = project("BTCUSDT", rows, AT).warning
    assert first
    rows.assessment.as_of = AT + BAR
    rows.assessment.score = 85
    second = project("BTCUSDT", rows, AT + BAR).warning
    assert second and first.id == second.id
    rows.horizon_minutes = 30
    other_horizon = project("BTCUSDT", rows, AT + BAR).warning
    assert other_horizon and first.id != other_horizon.id
    rows.market_instrument_id = uuid4()
    other_asset = project("ETHUSDT", rows, AT + BAR).warning
    assert other_asset and other_asset.id != other_horizon.id
    set_key = AsyncMock(side_effect=[True, None, True, True])
    redis = cast(Redis, AsyncMock(set=set_key))
    assert await claim_warning(redis, first, AT)
    assert not await claim_warning(redis, second, AT + BAR)
    assert await claim_warning(redis, other_horizon, AT + BAR)
    assert await claim_warning(redis, other_asset, AT + BAR)
    assert not await claim_warning(redis, first, first.expires_at)
    assert set_key.await_count == 4 and set_key.await_args_list[1].kwargs["nx"] is True


async def test_monitor_only_confirms_committed_reminder_after_warning(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(monitor, "alerts_enabled", lambda: True)
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    instruments = ShadowRepository(session)
    btc = await instruments.instrument(symbol="BTCUSDT")
    eth = await instruments.instrument(symbol="ETHUSDT")
    assert btc and eth
    ref = await instruments.reference_instrument(btc)
    assert ref
    pending = sample(89)
    pending.market_instrument_id, pending.asset_id = btc.id, btc.asset_id
    pending.reference_instrument_id = ref.id
    pending.assessment.episode_at = AT - 4 * BAR
    second = sample(70)
    second.symbol, second.horizon_minutes = "ETH", 30
    second.market_instrument_id, second.asset_id = eth.id, eth.asset_id
    snapshots = {
        snapshot_key(btc.id, 10): pending.model_dump_json(),
        snapshot_key(eth.id, 30): second.model_dump_json(),
    }

    async def get(key: str) -> str | None:
        return snapshots.get(key)

    redis = cast(Redis, AsyncMock(get=get))
    views = (await monitor.read_monitor(session, redis, AT)).signals
    assert len(views) == 4 and len([view for view in views if view.warning]) == 2
    assert views[0].state == "WATCH"
    assert await enqueue(session, AT, False) == 0
    await session.commit()
    signal = await freeze(session, "BTCUSDT", 10, "lower", AT + BAR)
    await session.commit()
    views = (await monitor.read_monitor(session, redis, AT + BAR)).signals
    assert views[0].state == "BLOCKED" and views[0].reason == "episode_already_seen"
    assert await enqueue(session, AT + BAR, False) == 1
    await session.commit()
    views = (await monitor.read_monitor(session, redis, AT + BAR)).signals
    assert views[0].confirmed is not None and views[0].warning is None
    assert views[-1].warning and views[-1].warning.market_instrument_id == eth.id
    assert (await active_feed(session, AT + BAR)).signals[0].signal_id == signal.id
    assert (await monitor.read_monitor(session, redis, AT + 2 * BAR)).signals[0].state == "BLOCKED"


async def test_monitor_keeps_frozen_confirmation_separate_from_live_slots(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(monitor, "alerts_enabled", lambda: True)
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    repo = ShadowRepository(session)
    btc = await repo.instrument(symbol="BTCUSDT")
    eth = await repo.instrument(symbol="ETHUSDT")
    assert btc and eth
    assert await enqueue(session, AT, False) == 0
    await session.commit()

    generated = AT + BAR
    btc_signal = await freeze(session, "BTCUSDT", 10, "higher", generated)
    btc_signal.score = 92
    btc_signal.assessment = {**btc_signal.assessment, "score": 92}
    eth_signal = await freeze(session, "ETHUSDT", 30, "lower", generated)
    assert await enqueue(session, generated, False) == 2
    await session.commit()

    snapshot = sample(68)
    snapshot.market_instrument_id, snapshot.asset_id = btc.id, btc.asset_id
    snapshot.assessment.as_of = generated
    snapshot.valid_until = generated + timedelta(seconds=90)
    other = sample(76)
    other.market_instrument_id, other.asset_id, other.horizon_minutes = btc.id, btc.asset_id, 30
    other.assessment.as_of = generated
    other.valid_until = snapshot.valid_until
    snapshots = {
        snapshot_key(btc.id, 10): snapshot.model_dump_json(),
        snapshot_key(btc.id, 30): other.model_dump_json(),
    }

    async def get(key: str) -> str | None:
        return snapshots.get(key)

    redis = cast(Redis, AsyncMock(get=get))
    btc10, btc30, eth10, eth30 = (await monitor.read_monitor(session, redis, generated)).signals
    assert btc10.confirmed is not None
    assert btc10.confirmed.model_dump() == {
        "signal_id": btc_signal.id,
        "symbol": "BTCUSDT",
        "horizon_minutes": 10,
        "direction": "higher",
        "score": 92,
        "confirmed_at": generated,
        "expires_at": generated + BAR,
    }
    assert btc10.assessment.score == 68 and btc10.potential_direction == "lower"
    assert btc10.state == "DEVELOPING" and btc10.warning is None
    assert btc30.state == "WATCH" and btc30.warning is not None and btc30.confirmed is None
    assert eth10.assessment.score is None and eth10.confirmed is None
    assert eth30.assessment.score is None and eth30.confirmed is not None
    assert eth30.confirmed.signal_id == eth_signal.id and eth30.confirmed.direction == "lower"

    expired_btc, _, _, active_eth = (
        await monitor.read_monitor(session, redis, generated + BAR)
    ).signals
    assert expired_btc.confirmed is None
    assert expired_btc.state == "DEVELOPING" and expired_btc.warning is not None
    assert expired_btc.warning.score == 68 and expired_btc.warning.direction == "lower"
    assert active_eth.confirmed == eth30.confirmed


async def test_push_subscriptions_default_to_off(session: AsyncSession) -> None:
    device = PushDevice(
        id=UUID(int=1),
        endpoint="https://fcm.googleapis.com/fcm/send/test",
        p256dh="p",
        auth="a",
        label="Test",
        locale="en",
        detailed=True,
        enabled=True,
        created_at=AT,
    )
    session.add(device)
    await session.commit()
    assert device.early_warning is False


async def test_live_monitor_shows_paper_horizons_without_dispatching_alerts(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        monitor, "get_settings", lambda: SimpleNamespace(event_simulator_enabled=True)
    )
    monkeypatch.setattr(monitor, "alerts_enabled", lambda: False)
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    await seed_assets(session)
    await seed_market_instruments(session)
    await seed_indices(session)
    await new_run(session, SimulationSettings(horizons=(10, 30, 60, 1440)), None, at=AT - BAR)
    repo = ShadowRepository(session)
    btc = await repo.instrument(symbol="BTCUSDT")
    eth = await repo.instrument(symbol="ETHUSDT")
    assert btc and eth
    confirmed = await freeze(session, "ETHUSDT", 1440, "lower", AT, strong=False)
    await session.commit()
    eth_day = ShadowResponse(
        version=EXTENDED_VERSION,
        settlement_version=EXTENDED_SETTLEMENT_VERSION,
        asset_id=eth.asset_id,
        market_instrument_id=eth.id,
        reference_instrument_id=confirmed.reference_instrument_id,
        symbol="ETH",
        horizon_minutes=1440,
        valid_until=AT + freshness(1440),
        assessment=ShadowAssessment.model_validate(confirmed.assessment),
        signal=ShadowObservation.model_validate(confirmed),
    )
    btc_hour = sample(83).model_copy(
        update={
            "version": EXTENDED_VERSION,
            "settlement_version": EXTENDED_SETTLEMENT_VERSION,
            "asset_id": btc.asset_id,
            "market_instrument_id": btc.id,
            "horizon_minutes": 60,
        }
    )
    snapshots = {
        paper_snapshot_key(btc.id, 60): btc_hour.model_dump_json(),
        paper_snapshot_key(eth.id, 1440): eth_day.model_dump_json(),
    }

    async def get(key: str) -> str | None:
        return snapshots.get(key)

    redis = cast(Redis, AsyncMock(get=get))

    async def views(now: datetime):
        response = await monitor.read_monitor(session, redis, now, include_paper=True)
        return {(row.symbol, row.horizon_minutes): row for row in response.signals}

    fresh = await views(AT + timedelta(seconds=80))
    assert list(fresh) == [
        (symbol, horizon) for symbol in ("BTCUSDT", "ETHUSDT") for horizon in (10, 30, 60, 1440)
    ]
    assert fresh["BTCUSDT", 60].assessment.score == 83
    assert fresh["BTCUSDT", 60].confirmed is None
    assert fresh["BTCUSDT", 60].warning is None
    assert fresh["ETHUSDT", 60].reason == "warming_up"
    daily = fresh["ETHUSDT", 1440]
    assert daily.confirmed and daily.confirmed.signal_id == confirmed.id
    assert daily.ordinary and daily.warning is None
    later = await views(AT + timedelta(minutes=4))
    assert later["ETHUSDT", 1440].confirmed == daily.confirmed
    assert later["BTCUSDT", 60].reason == "awaiting_next_close"
    expired = await views(AT + freshness(1440))
    assert expired["ETHUSDT", 1440].confirmed is None
    assert expired["ETHUSDT", 1440].reason == "awaiting_next_close"
    wrong_version = btc_hour.model_copy(update={"version": "event-signal-v1"})
    snapshots[paper_snapshot_key(btc.id, 60)] = wrong_version.model_dump_json()
    assert (await views(AT))["BTCUSDT", 60].reason == "identity_mismatch"
    dispatch = await monitor.read_monitor(session, redis, AT)
    assert len(dispatch.signals) == 4 and all(row.horizon_minutes <= 30 for row in dispatch.signals)
    monkeypatch.setattr(
        monitor, "get_settings", lambda: SimpleNamespace(event_simulator_enabled=False)
    )
    assert (await views(AT))["ETHUSDT", 1440].reason == "disabled"

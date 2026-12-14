from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr, TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.api.v1 import event_simulator as api
from alpha_radar.config import get_settings
from alpha_radar.db.session import get_db_session
from alpha_radar.errors import AppError, register_error_handlers
from alpha_radar.event_simulator import recovery
from alpha_radar.event_simulator.models import SimulationSession
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.schemas import (
    ProfitProtectionSettings,
    SaveProfitProtectionSettings,
    SimulationSettings,
)
from alpha_radar.event_simulator.service import build_run
from alpha_radar.shock_shadow import account
from alpha_radar.shock_shadow.protection import DailyProtection, Ticket

AT = datetime(2026, 12, 12, 6, tzinfo=UTC)
MS = int(AT.timestamp() * 1000)


def options(**changes: object) -> ProfitProtectionSettings:
    return ProfitProtectionSettings.model_validate(
        {"enabled": True, "profit_percent": "1.25", "win_target": 5, **changes}
    )


def test_legacy_state_and_ticket_keep_original_defaults() -> None:
    old = {"equity": "10350", "day_start": "10000", "day": "2026-12-12"}
    state = TypeAdapter(DailyProtection).validate_python(old)
    assert state.settings == ProfitProtectionSettings()
    assert state.settings.enabled and state.settings.profit_percent == 3
    assert state.settings.win_target == 3
    assert "settings" not in state.report() and "settings_updated_at" not in state.report()
    legacy = state.ticket(10).model_dump(mode="json")
    assert set(legacy) == {"route", "day", "cycle", "stake", "payout"}
    assert Ticket.model_validate(legacy) == state.ticket(10)


@pytest.mark.parametrize("percent", ["0", "-1", "100.01", "0.001", "NaN", "Infinity"])
def test_invalid_profit_percent(percent: str) -> None:
    with pytest.raises(ValidationError):
        options(profit_percent=percent)


@pytest.mark.parametrize("target", [0, 101, 1.5, True, "3"])
def test_invalid_shadow_target(target: object) -> None:
    with pytest.raises(ValidationError):
        options(win_target=target)


def test_settings_require_all_three_fields_and_strict_switch() -> None:
    for missing in ("enabled", "profit_percent", "win_target"):
        raw = options().model_dump(mode="json")
        raw.pop(missing)
        with pytest.raises(ValidationError):
            SaveProfitProtectionSettings.model_validate(
                {"session_id": str(uuid4()), "settings": raw}
            )
    with pytest.raises(ValidationError):
        options(enabled="true")


def test_custom_threshold_uses_settled_day_profit_without_changing_stakes() -> None:
    state = DailyProtection(settings=options()).on_date(MS)
    ticket = state.ticket(10)
    assert ticket.stake == 100 and ticket.payout == Decimal("1.80")
    below = replace(state, equity=Decimal("10044.99")).settle(ticket, "win")
    exact = replace(state, equity=Decimal("10045")).settle(ticket, "win")
    assert below.equity == Decimal("10124.99") and below.mode == "normal"
    assert exact.equity == 10125 and exact.mode == "protected_paper"
    assert exact.settle(ticket, "win").mode == "protected_paper"
    assert exact.settle(ticket, "loss").mode == "recovery_shadow"
    disabled = replace(state, settings=options(enabled=False), equity=Decimal("12000"))
    assert disabled.settle(ticket, "win").mode == "normal"


@pytest.mark.parametrize("target", [1, 2, 5, 100])
def test_configured_consecutive_wins_and_unchanged_shadow_capital(target: int) -> None:
    state = DailyProtection(
        equity=Decimal("10125"), mode="protected_paper", settings=options(win_target=target)
    ).on_date(MS)
    state = replace(state, mode="protected_paper").settle(state.ticket(10), "loss")
    assert state.mode == "recovery_shadow"
    ticket = state.ticket(10)
    capital = state.equity
    state = replace(state, shadow_wins=target - 1).settle(ticket, "loss")
    assert state.shadow_wins == 0
    for index in range(target):
        assert state.settle(ticket, "tie") == state
        state = state.settle(ticket, "win")
        assert state.equity == capital
        assert state.mode == ("protected_paper" if index == target - 1 else "recovery_shadow")


@pytest.mark.parametrize("enabled", [True, False])
def test_settings_survive_restart_and_utc8_midnight(enabled: bool) -> None:
    state = DailyProtection(settings=options(enabled=enabled)).on_date(MS)
    saved = TypeAdapter(DailyProtection).validate_python(state.report())
    tomorrow = saved.on_date(MS + 24 * 3600_000)
    assert tomorrow.settings == state.settings
    assert tomorrow.mode == "normal" and tomorrow.day_start == state.equity


async def make_run(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> SimulationSession:
    monkeypatch.setattr(SimulatorRepository, "lock", AsyncMock())
    monkeypatch.setattr(get_settings(), "event_shock_paper_enabled", True)
    run = build_run(SimulationSettings(), AT, "strong")
    session.add(run)
    await session.commit()
    await account.initialize(session, run, AT)
    await session.commit()
    return run


@pytest.mark.parametrize(
    "kind", ["normal", "manual_pause", "manual_shadow", "loss_shadow", "profit_shadow"]
)
async def test_save_preserves_account_and_other_risk_states(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    run = await make_run(session, monkeypatch)
    switch = await recovery.activate(session, run.id, at=AT)
    episode = None
    if kind in ("manual_pause", "manual_shadow"):
        run.status = "paused"
        run.stopped_at = AT
        if kind == "manual_shadow":
            run.manual_shadow_at = AT
    if kind == "loss_shadow":
        run.risk_loss_count = 2
        episode = recovery.trigger(session, run, AT, "loss_streak", None, draining=False)
    if kind == "profit_shadow":
        run.shock_protection = replace(
            account.current(run, AT), mode="recovery_shadow", cycle=7, shadow_wins=2
        ).report()
    await session.commit()
    before = (
        run.current_bankroll,
        run.total_bets,
        run.stats,
        run.settings_snapshot,
        run.status,
        run.manual_shadow_at,
        run.risk_loss_count,
    )
    before_mode = account.current(run, AT).mode
    settings = options(win_target=1)
    await account.save_settings(session, run.id, settings, at=AT + timedelta(seconds=1))
    assert before == (
        run.current_bankroll,
        run.total_bets,
        run.stats,
        run.settings_snapshot,
        run.status,
        run.manual_shadow_at,
        run.risk_loss_count,
    )
    run_id = run.id
    session.expire_all()
    persisted = await session.get(SimulationSession, run_id)
    assert persisted is not None
    state = account.current(persisted, AT + timedelta(seconds=2))
    assert state.settings == settings and state.mode == before_mode
    await session.refresh(switch)
    assert switch.enabled and switch.loss_limit == 2 and switch.win_target == 1
    if kind == "profit_shadow":
        assert state.shadow_wins == 2 and state.cycle == 7
        # Lowering a target cannot resume at save time; a subsequent known win is required.
        assert state.settle(state.ticket(10), "win").mode == "protected_paper"
    if episode:
        await session.refresh(episode)
        assert episode.ended_at is None


async def test_switch_off_is_scoped_and_late_shadow_cannot_restore_new_cycle(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await make_run(session, monkeypatch)
    await recovery.activate(session, run.id, at=AT)
    run.status, run.manual_shadow_at = "paused", AT
    run.risk_loss_count = 2
    episode = recovery.trigger(session, run, AT, "loss_streak", None, draining=False)
    state = replace(account.current(run, AT), mode="recovery_shadow", cycle=7, shadow_wins=2)
    old_ticket = state.ticket(10)
    run.shock_protection = state.report()
    await session.commit()
    await account.save_settings(session, run.id, options(enabled=False), at=AT)
    off = account.current(run, AT)
    assert off.mode == "normal" and off.cycle == 8 and off.shadow_wins == 0
    assert run.status == "paused" and run.manual_shadow_at == AT and run.risk_loss_count == 2
    assert episode.ended_at is None and run.current_bankroll == 10000
    await account.save_settings(session, run.id, options(), at=AT)
    following = replace(account.current(run, AT), mode="recovery_shadow", cycle=9)
    assert following.settle(old_ticket, "win") == following


async def test_stale_account_cannot_change_settings(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await make_run(session, monkeypatch)
    before = dict(run.shock_protection or {})
    with pytest.raises(AppError) as caught:
        await account.save_settings(session, uuid4(), options(), at=AT)
    assert caught.value.status_code == 409 and run.shock_protection == before


async def test_api_auth_validation_and_immediate_save(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await make_run(session, monkeypatch)
    settings = get_settings()
    monkeypatch.setattr(settings, "event_simulator_enabled", True)
    monkeypatch.setattr(settings, "event_signal_shadow_enabled", True)
    monkeypatch.setattr(settings, "event_simulator_admin_token", SecretStr("test-operator-" * 4))
    monkeypatch.setattr(api.sessions, "valid", AsyncMock(return_value=False))
    application = FastAPI()
    register_error_handlers(application)
    application.include_router(api.router, prefix="/api/v1")

    async def database() -> AsyncIterator[AsyncSession]:
        yield session

    application.dependency_overrides[get_db_session] = database
    terms = options().model_dump(mode="json")
    payload = {"session_id": str(run.id), "settings": terms}
    url = "/api/v1/event-simulator/profit-protection-settings"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        assert (await client.put(url, json=payload)).status_code == 401
        headers = {
            "Authorization": "Bearer " + settings.event_simulator_admin_token.get_secret_value()
        }
        invalid = {**payload, "settings": {**terms, "win_target": 0}}
        assert (await client.put(url, json=invalid, headers=headers)).status_code == 422
        assert (
            await client.put(url, json={**payload, "session_id": str(uuid4())}, headers=headers)
        ).status_code == 409
        result = await client.put(url, json=payload, headers=headers)
        assert result.status_code == 200 and result.json() == payload["settings"]
        assert result.headers["cache-control"] == "private, no-store"
        assert account.current(run, datetime.now(UTC)).settings == options()

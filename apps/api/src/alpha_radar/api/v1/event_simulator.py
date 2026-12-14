from secrets import compare_digest
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.db.session import get_db_session
from alpha_radar.errors import AppError
from alpha_radar.event_alerts import sessions
from alpha_radar.event_simulator import recovery
from alpha_radar.event_simulator.history import HistoryFilter, HistoryPage, history_page
from alpha_radar.event_simulator.schemas import (
    ControlSimulation,
    HorizonSettings,
    MoneyManagementSettings,
    NewSimulation,
    ProfitProtectionSettings,
    RecoverySettings,
    SaveHorizonSettings,
    SaveMoneyManagementSettings,
    SaveProfitProtectionSettings,
    SaveRecoverySettings,
    SessionSummary,
    SimulatorState,
)
from alpha_radar.event_simulator.service import (
    control_run,
    new_run,
    save_horizons,
    save_money_management,
)
from alpha_radar.event_simulator.views import state
from alpha_radar.shock_shadow import account as shock_account

router = APIRouter(prefix="/event-simulator", tags=["event-paper-simulator"])
bearer = HTTPBearer(auto_error=False)


def enabled() -> None:
    settings = get_settings()
    if not settings.event_simulator_enabled or not settings.event_signal_shadow_enabled:
        raise AppError(status_code=404, code="simulator_disabled", message="Simulator is disabled.")


async def operator(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    enabled()
    secret = get_settings().event_simulator_admin_token.get_secret_value()
    if (
        len(secret) >= 32
        and credentials
        and compare_digest(credentials.credentials.encode(), secret.encode())
    ):
        return
    if await sessions.valid(request.headers.get(sessions.SESSION_HEADER, "")):
        return
    raise AppError(
        status_code=401, code="simulator_admin_required", message="Operator access required."
    )


@router.get("", response_model=SimulatorState, dependencies=[Depends(enabled)])
async def read_simulation(
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    session_id: UUID | None = None,
    before: UUID | None = None,
    sessions_before: UUID | None = None,
    include_history: bool = True,
) -> SimulatorState:
    response.headers["Cache-Control"] = "no-store"
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    return await state(db, session_id, before, sessions_before, include_history=include_history)


@router.get("/history", response_model=HistoryPage, dependencies=[Depends(enabled)])
async def read_history(
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    session_id: UUID,
    page: Annotated[int, Query(ge=1)] = 1,
    category: HistoryFilter = "all",
) -> HistoryPage:
    response.headers["Cache-Control"] = "no-store"
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    await db.execute(text("SET LOCAL statement_timeout = '2500ms'"))
    return await history_page(db, session_id, page, category)


@router.post("", response_model=SessionSummary, status_code=201, dependencies=[Depends(operator)])
async def create_simulation(
    payload: NewSimulation,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> SessionSummary:
    return SessionSummary.model_validate(
        await new_run(db, payload.settings, payload.current_session_id, initialize_recovery=True)
    )


@router.patch("", response_model=SessionSummary, dependencies=[Depends(operator)])
async def change_simulation(
    payload: ControlSimulation,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> SessionSummary:
    return SessionSummary.model_validate(
        await control_run(
            db,
            payload.session_id,
            running=payload.action == "start",
            shadow=payload.action == "shadow",
        )
    )


@router.put("/recovery-settings", response_model=RecoverySettings, dependencies=[Depends(operator)])
async def put_recovery_settings(
    payload: SaveRecoverySettings,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> RecoverySettings:
    response.headers["Cache-Control"] = "private, no-store"
    return await recovery.save_settings(db, payload.session_id, payload.settings)


@router.put("/horizon-settings", response_model=HorizonSettings, dependencies=[Depends(operator)])
async def put_horizon_settings(
    payload: SaveHorizonSettings,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> HorizonSettings:
    response.headers["Cache-Control"] = "private, no-store"
    return await save_horizons(db, payload.session_id, payload.settings)


@router.put(
    "/money-management",
    response_model=MoneyManagementSettings,
    dependencies=[Depends(operator)],
)
async def put_money_management(
    payload: SaveMoneyManagementSettings,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> MoneyManagementSettings:
    response.headers["Cache-Control"] = "private, no-store"
    return await save_money_management(db, payload.session_id, payload.settings)


@router.put(
    "/profit-protection-settings",
    response_model=ProfitProtectionSettings,
    dependencies=[Depends(operator)],
)
async def put_profit_protection_settings(
    payload: SaveProfitProtectionSettings,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> ProfitProtectionSettings:
    response.headers["Cache-Control"] = "private, no-store"
    return await shock_account.save_settings(db, payload.session_id, payload.settings)

from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from secrets import compare_digest
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.db.session import get_db_session
from alpha_radar.errors import AppError, app_error_handler
from alpha_radar.event_semi_auto import operator_sessions
from alpha_radar.event_semi_auto.repository import Repository
from alpha_radar.event_semi_auto.schemas import (
    BetView,
    Confirm,
    Control,
    IntentAction,
    IntentView,
    Settle,
    State,
)
from alpha_radar.event_semi_auto.service import (
    confirm,
    control,
    decide,
    get_intent,
    problem,
    settle,
)
from alpha_radar.event_semi_auto.views import bet_view, intent_view, read_state

bearer = HTTPBearer(auto_error=False)


Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


def operator_secret() -> str:
    settings = get_settings()
    if not settings.event_semi_auto_available or not settings.event_signal_shadow_enabled:
        raise problem("semi_auto_unavailable", status=404)
    secret = settings.event_semi_auto_operator_token.get_secret_value()
    if len(secret) < 32:
        raise problem("operator_required", status=401)
    return secret


def matches_operator(secret: str, credentials: HTTPAuthorizationCredentials | None) -> bool:
    return bool(credentials and compare_digest(secret.encode(), credentials.credentials.encode()))


async def operator(request: Request, credentials: Credentials) -> None:
    secret = operator_secret()
    if request.headers.get("authorization") is not None:
        authorized = matches_operator(secret, credentials)
    else:
        authorized = await operator_sessions.valid(
            secret, request.headers.get(operator_sessions.SESSION_HEADER, "")
        )
    if not authorized:
        raise problem("operator_required", status=401)


class PrivateRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[object, object, Response]]:
        handler = super().get_route_handler()

        async def private(request: Request) -> Response:
            try:
                response = await handler(request)
            except RequestValidationError:
                response = await app_error_handler(request, problem("invalid_request", status=422))
            except AppError as error:
                response = await app_error_handler(request, error)
            response.headers["Cache-Control"] = "private, no-store"
            return response

        return private


router = APIRouter(
    prefix="/event-semi-auto",
    tags=["event-semi-auto"],
    route_class=PrivateRoute,
)
Database = Annotated[AsyncSession, Depends(get_db_session)]
operator_only = [Depends(operator)]


@router.post("/session", status_code=204)
async def log_in(request: Request, response: Response, credentials: Credentials) -> None:
    secret = operator_secret()
    if not matches_operator(secret, credentials):
        raise problem("operator_required", status=401)
    value = await operator_sessions.grant(
        secret, request.headers.get(operator_sessions.SESSION_HEADER, "")
    )
    response.set_cookie(
        operator_sessions.SESSION_COOKIE,
        value,
        max_age=operator_sessions.SESSION_TTL,
        path=operator_sessions.SESSION_PATH,
        secure=True,
        httponly=True,
        samesite="strict",
    )


@router.get("/session", status_code=204, dependencies=operator_only)
async def session_status() -> None:
    pass


@router.delete("/session", status_code=204)
async def log_out(request: Request, response: Response) -> None:
    await operator_sessions.revoke(
        operator_secret(), request.headers.get(operator_sessions.SESSION_HEADER, "")
    )
    response.delete_cookie(
        operator_sessions.SESSION_COOKIE,
        path=operator_sessions.SESSION_PATH,
        secure=True,
        httponly=True,
        samesite="strict",
    )


@router.get("", response_model=State, dependencies=operator_only)
async def read(
    db: Database,
    response: Response,
    intent_before: UUID | None = None,
    bet_before: UUID | None = None,
) -> State:
    response.headers["Cache-Control"] = "private, no-store"
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    return await read_state(Repository(db), datetime.now(UTC), intent_before, bet_before)


@router.patch("/settings", status_code=204, dependencies=operator_only)
async def update_settings(payload: Control, db: Database) -> None:
    await control(Repository(db), payload)


@router.post("/intents/{intent_id}/decision", response_model=IntentView, dependencies=operator_only)
async def decision(intent_id: UUID, payload: IntentAction, db: Database) -> IntentView:
    repo = Repository(db)
    return await intent_view(repo, await decide(repo, intent_id, payload), datetime.now(UTC))


@router.post("/intents/{intent_id}/confirm", response_model=BetView, dependencies=operator_only)
async def confirm_record(intent_id: UUID, payload: Confirm, db: Database) -> BetView:
    repo = Repository(db)
    bet = await confirm(repo, intent_id, payload)
    return bet_view(bet, await get_intent(repo, intent_id))


@router.post("/bets/{bet_id}/settle", response_model=BetView, dependencies=operator_only)
async def settle_record(bet_id: UUID, payload: Settle, db: Database) -> BetView:
    repo = Repository(db)
    bet = await settle(repo, bet_id, payload)
    return bet_view(bet, await get_intent(repo, bet.intent_id))

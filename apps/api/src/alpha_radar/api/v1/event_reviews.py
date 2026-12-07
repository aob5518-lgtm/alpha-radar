from datetime import UTC, date, datetime
from secrets import compare_digest
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.api.v1.event_simulator import enabled, operator
from alpha_radar.config import get_settings
from alpha_radar.db.session import get_db_session
from alpha_radar.errors import AppError
from alpha_radar.event_reviews.ai_reports import GenerateReview, PaperReviewView, generate, read
from alpha_radar.event_reviews.model_settings import StoredReviewModel, get_model, store_model
from alpha_radar.event_reviews.periods import Period
from alpha_radar.event_reviews.schemas import Review
from alpha_radar.event_reviews.service import review

router = APIRouter(prefix="/event-reviews", tags=["event-reviews"], dependencies=[Depends(enabled)])


def internal_only(request: Request) -> None:
    token = get_settings().paper_review_internal_token.get_secret_value()
    supplied = request.headers.get("authorization", "")
    if len(token) < 32 or not compare_digest(supplied.encode(), ("Bearer " + token).encode()):
        raise AppError("internal_only", "Internal authorization required.", 401)


@router.get(
    "/internal-model",
    response_model=StoredReviewModel | None,
    dependencies=[Depends(internal_only)],
)
async def read_model(
    response: Response, db: Annotated[AsyncSession, Depends(get_db_session)]
) -> StoredReviewModel | None:
    response.headers["Cache-Control"] = "private, no-store"
    model = await get_model(db)
    return StoredReviewModel.model_validate(model) if model else None


@router.put("/internal-model", status_code=204, dependencies=[Depends(internal_only)])
async def put_model(
    payload: StoredReviewModel, db: Annotated[AsyncSession, Depends(get_db_session)]
) -> Response:
    await store_model(db, payload)
    return Response(status_code=204, headers={"Cache-Control": "private, no-store"})


@router.get("", response_model=Review)
async def get_review(
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    session_id: UUID | None = None,
    period: Period = "daily",
    date: date | None = None,
    refresh: bool = False,
) -> Review:
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    await db.execute(text("SET LOCAL statement_timeout = '2500ms'"))
    report, cached = await review(db, session_id, period, date, refresh=refresh)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Review-Cache"] = "HIT" if cached else "MISS"
    return report


@router.get("/ai", response_model=PaperReviewView)
async def get_ai_review(
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    session_id: UUID,
    period: Period = "daily",
    date: date | None = None,
) -> PaperReviewView:
    now = datetime.now(UTC)
    if date is not None and not 2000 <= date.year <= 2100:
        raise AppError("review_invalid_date", "Review date is out of range.", 422)
    response.headers["Cache-Control"] = "no-store"
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    await db.execute(text("SET LOCAL statement_timeout = '2500ms'"))
    return await read(db, session_id, period, date, now)


@router.post("/ai", response_model=PaperReviewView, dependencies=[Depends(operator)])
async def generate_ai_review(
    payload: GenerateReview,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> PaperReviewView:
    if not 2000 <= payload.date.year <= 2100:
        raise AppError("review_invalid_date", "Review date is out of range.", 422)
    await generate(db, payload.session_id, payload.period, payload.date, payload.expected_attempt)
    return await get_ai_review(response, db, payload.session_id, payload.period, payload.date)

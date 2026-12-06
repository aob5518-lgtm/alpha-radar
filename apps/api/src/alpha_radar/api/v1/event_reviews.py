from datetime import UTC, date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.api.v1.event_simulator import enabled, operator
from alpha_radar.db.session import get_db_session
from alpha_radar.errors import AppError
from alpha_radar.event_reviews.ai_reports import GenerateReview, PaperReviewView, generate, read
from alpha_radar.event_reviews.periods import Period
from alpha_radar.event_reviews.schemas import Review
from alpha_radar.event_reviews.service import review

router = APIRouter(prefix="/event-reviews", tags=["event-reviews"], dependencies=[Depends(enabled)])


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

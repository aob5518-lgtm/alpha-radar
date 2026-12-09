"""Auditable, read-only analysis of a single paper ledger and closed local period."""

from collections import Counter
from datetime import UTC, date, datetime, timedelta
from datetime import date as Date
from decimal import Decimal
from typing import Literal
from uuid import UUID

import httpx
import structlog
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.errors import AppError
from alpha_radar.event_contracts.horizons import PAPER_HORIZONS
from alpha_radar.event_contracts.shadow_rules import ORDINARY_MIN, STRONG_MIN
from alpha_radar.event_reviews import ledger, recovery, repository
from alpha_radar.event_reviews.model_settings import get_model
from alpha_radar.event_reviews.models import PaperAIReview
from alpha_radar.event_reviews.periods import LOCAL, Period, Window, window
from alpha_radar.event_reviews.schemas import Group, Performance
from alpha_radar.event_reviews.service import performance
from alpha_radar.event_simulator.models import SimulationBet, SimulationSession
from alpha_radar.event_simulator.recovery_models import HORIZON_SHADOW, RecoveryBet
from alpha_radar.event_simulator.schemas import ShadowTotals

STALE = timedelta(minutes=5)
REGENERATE_COOLDOWN = timedelta(seconds=60)
REPORT_MODEL_VERSION = "paper-ai-review-v1"
logger = structlog.get_logger(__name__)


class ReviewSections(BaseModel):
    overall: str = Field(min_length=1, max_length=1000)
    comparisons: str = Field(min_length=1, max_length=1000)
    losses: str = Field(min_length=1, max_length=1000)
    risk_and_recovery: str = Field(min_length=1, max_length=1000)
    suggestions: str = Field(min_length=1, max_length=1000)


class ReviewUsage(BaseModel):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)


class GeneratedReview(BaseModel):
    sections: ReviewSections
    model: str
    usage: ReviewUsage | None = None


class BasicStats(BaseModel):
    performance: Performance
    groups: list[Group]
    manual_shadow: ShadowTotals
    automatic_shadow: ShadowTotals
    horizon_shadow: ShadowTotals = Field(default_factory=ShadowTotals)


class SavedReview(GeneratedReview):
    generated_at: datetime
    statistics_cutoff: datetime
    stats: BasicStats = Field(exclude=True)
    version: str = REPORT_MODEL_VERSION


class PaperReviewView(BaseModel):
    period: Period
    date: Date
    previous_date: Date
    next_date: Date
    end: datetime
    closed: bool
    configured: bool
    attempt: int
    state: Literal["absent", "running", "ready", "failed"]
    stats: BasicStats
    report: SavedReview | None


class GenerateReview(BaseModel):
    session_id: UUID
    period: Period
    date: Date
    expected_attempt: int = Field(ge=0)


def config_ready() -> bool:
    settings = get_settings()
    return bool(
        settings.ai_provider == "openai"
        and settings.ai_model
        and settings.openai_api_key
        and len(settings.paper_review_internal_token.get_secret_value()) >= 32
    )


async def model_ready(db: AsyncSession, *, automatic: bool = False) -> bool:
    model = await get_model(db)
    if model is None:
        return config_ready()
    return (
        model.configured
        and (model.automatic or not automatic)
        and len(get_settings().paper_review_internal_token.get_secret_value()) >= 32
    )


def scheduled_day(period: Period, now: datetime) -> date | None:
    local = now.astimezone(LOCAL)
    if period == "weekly" and local.weekday() != 0:
        return None
    if period == "monthly" and local.day != 1:
        return None
    return local.date() - timedelta(days=1)


def default_day(period: Period, now: datetime) -> date:
    local = now.astimezone(LOCAL)
    return window(period, local.date(), now).previous_date


def frozen_factors(row: SimulationBet) -> list[str]:
    return sorted(key for key in KNOWN_FACTORS if ledger.evidence_group(row, (key,)))


KNOWN_FACTORS = (
    "rsi_extreme",
    "bollinger_extreme",
    "vwap_extension",
    "atr_impulse",
    "rsi_divergence",
    "momentum_deceleration",
    "volume_exhaustion",
    "wick_rejection",
    "band_reentry",
    "failed_breakout",
    "reversal_body",
    "near_structure",
    "volume_climax",
    "trend_conflict",
    "acceleration",
)


def loss_context(rows: list[SimulationBet]) -> dict[str, object]:
    losses = [row for row in rows if row.status == "loss"]
    wins = [row for row in rows if row.status == "win"]
    loss_counts = Counter(key for row in losses for key in frozen_factors(row))
    win_counts = Counter(key for row in wins for key in frozen_factors(row))
    return {
        "loss_count": len(losses),
        "win_count": len(wins),
        "frozen_evidence_counts": {
            key: {"losses": loss_counts[key], "wins": win_counts[key]}
            for key in KNOWN_FACTORS
            if loss_counts[key] or win_counts[key]
        },
        "latest_loss_examples": [
            {
                "id": str(row.id),
                "settled_at": (row.settled_at.isoformat() if row.settled_at else None),
                "market": row.symbol,
                "horizon_minutes": row.horizon_minutes,
                "score": row.signal_score,
                "direction": row.direction,
                "frozen_evidence": frozen_factors(row),
            }
            for row in losses[-6:]
        ],
    }


async def stats_for(
    db: AsyncSession, run: SimulationSession, period: Period, bounds: Window
) -> tuple[BasicStats, list[SimulationBet]]:
    slice_ = await repository.ledger(db, run, bounds)
    rows = slice_.rows
    normal = [
        ("普通信号", [row for row in rows if ORDINARY_MIN <= row.signal_score < STRONG_MIN]),
        ("强信号", [row for row in rows if STRONG_MIN <= row.signal_score <= 100]),
        *[
            (symbol, [row for row in rows if row.symbol == symbol])
            for symbol in ("BTCUSDT", "ETHUSDT")
        ],
        *[
            (f"{horizon}分钟", [row for row in rows if row.horizon_minutes == horizon])
            for horizon in PAPER_HORIZONS
        ],
    ]
    shadows = await db.scalars(
        select(RecoveryBet).where(
            RecoveryBet.simulation_session_id == run.id,
            RecoveryBet.created_at >= bounds.start,
            RecoveryBet.created_at < bounds.cutoff,
        )
    )
    manual, automatic, horizon = ShadowTotals(), ShadowTotals(), ShadowTotals()
    for row in shadows:
        target = (
            horizon
            if row.version == HORIZON_SHADOW
            else (manual if row.episode_id is None else automatic)
        )
        if row.settled_at is None or row.settled_at >= bounds.cutoff:
            target.pending += 1
        else:
            target.wins += int(row.status == "win")
            target.losses += int(row.status == "loss")
            target.voids += int(row.status == "void")
            target.hypothetical_pnl += row.hypothetical_pnl or Decimal(0)
    return BasicStats(
        performance=performance(slice_, period),
        groups=[ledger.group(key, group, intervals=True) for key, group in normal],
        manual_shadow=manual,
        automatic_shadow=automatic,
        horizon_shadow=horizon,
    ), rows


def status_for(
    row: PaperAIReview | None, now: datetime
) -> Literal["absent", "running", "ready", "failed"]:
    if row is None:
        return "absent"
    if row.state == "running" and now - row.started_at >= STALE:
        return "failed"
    return row.state


async def read(
    db: AsyncSession, session_id: UUID, period: Period, day: date | None, now: datetime
) -> PaperReviewView:
    bounds = window(period, day or default_day(period, now), now)
    if bounds.start > now:
        raise AppError("review_future", "Review period has not started.", 422)
    run = await db.get(SimulationSession, session_id)
    if run is None:
        raise AppError("simulation_not_found", "Simulation was not found.", 404)
    saved = await db.get(PaperAIReview, (session_id, period, bounds.date))
    report = SavedReview.model_validate(saved.report) if saved and saved.report else None
    stats, _ = await stats_for(db, run, period, bounds) if report is None else (report.stats, [])
    return PaperReviewView(
        period=period,
        date=bounds.date,
        previous_date=bounds.previous_date,
        next_date=bounds.next_date,
        end=bounds.end,
        closed=now >= bounds.end,
        configured=await model_ready(db),
        attempt=saved.attempt if saved else 0,
        state=status_for(saved, now),
        stats=stats,
        report=report,
    )


async def claim(
    db: AsyncSession,
    session_id: UUID,
    period: Period,
    day: date,
    now: datetime,
    expected_attempt: int | None,
) -> int | None:
    values = {
        "session_id": session_id,
        "period": period,
        "period_start": day,
        "attempt": 1,
        "started_at": now,
        "state": "running",
    }
    if expected_attempt in (0, None):
        statement = (
            insert(PaperAIReview)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["session_id", "period", "period_start"])
            .returning(PaperAIReview.attempt)
        )
        attempt = await db.scalar(statement)
    else:
        row = await db.get(
            PaperAIReview,
            (session_id, period, day),
            with_for_update=True,
            populate_existing=True,
        )
        attempt = None
        if (
            row
            and row.attempt == expected_attempt
            and status_for(row, now) != "running"
            and now - row.started_at >= REGENERATE_COOLDOWN
        ):
            row.attempt += 1
            row.started_at = now
            row.state = "running"
            attempt = row.attempt
    # Commit the claim before making any external call. A crash cannot trigger a paid retry.
    await db.commit()
    return attempt


async def generate(
    db: AsyncSession,
    session_id: UUID,
    period: Period,
    day: date,
    expected_attempt: int | None,
) -> Literal["ready", "skipped", "failed"]:
    now = datetime.now(UTC)
    bounds = window(period, day, now)
    if now < bounds.end:
        raise AppError("review_not_closed", "Review period has not ended.", 409)
    if not await model_ready(db, automatic=expected_attempt is None):
        if expected_attempt is None:
            return "skipped"
        raise AppError("review_ai_disabled", "The analyst provider is not configured.", 503)
    run = await db.get(SimulationSession, session_id)
    if run is None:
        raise AppError("simulation_not_found", "Simulation was not found.", 404)
    attempt = await claim(db, session_id, period, bounds.date, now, expected_attempt)
    if attempt is None:
        return "skipped"
    result = None
    stats = None
    try:
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        await db.execute(text("SET LOCAL statement_timeout = '2500ms'"))
        stats, rows = await stats_for(db, run, period, bounds)
        risk = await recovery.summarize(db, run.id, bounds, bounds.cutoff)
        facts: dict[str, object] = {
            "period": period,
            "automatic": expected_attempt is None,
            "local_period_start": bounds.date.isoformat(),
            "local_period_end_exclusive": bounds.next_date.isoformat(),
            "cutoff_utc": bounds.cutoff.isoformat(),
            "settlement_sources": sorted({row.settlement_source for row in rows}),
            "ledger": stats.model_dump(mode="json"),
            "frozen_loss_context": loss_context(rows),
            "automatic_recovery": (
                risk.model_dump(mode="json", exclude={"shadow"}) if risk else None
            ),
        }
        await db.commit()
        result = await request_analysis(facts)
    except Exception as exc:
        # A failed or ambiguous provider call requires an explicit manual attempt.
        await db.rollback()
        await logger.awarning("paper_review_generation_error", error_type=type(exc).__name__)
    key = (session_id, period, bounds.date)
    saved = await db.get(PaperAIReview, key, with_for_update=True, populate_existing=True)
    if saved is None or saved.attempt != attempt:
        return "skipped"
    if result is not None and stats is not None:
        report = SavedReview(
            sections=result.sections,
            model=result.model,
            usage=result.usage,
            generated_at=datetime.now(UTC),
            statistics_cutoff=bounds.cutoff,
            stats=stats,
        )
        saved.report = {**report.model_dump(mode="json"), "stats": stats.model_dump(mode="json")}
        saved.state = "ready"
    else:
        saved.state = "failed"
    await db.commit()
    return "ready" if result is not None and stats is not None else "failed"


async def request_analysis(facts: dict[str, object]) -> GeneratedReview | None:
    settings = get_settings()
    secret = settings.paper_review_internal_token.get_secret_value()
    async with httpx.AsyncClient(timeout=34, trust_env=False) as client:
        response = await client.post(
            settings.paper_review_web_url.rstrip("/") + "/api/strategy-review/internal",
            headers={"Authorization": f"Bearer {secret}"},
            json=facts,
        )
        if response.status_code != 200:
            return None
        try:
            return GeneratedReview.model_validate_json(response.content)
        except ValidationError:
            return None

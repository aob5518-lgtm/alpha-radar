import hashlib
import json
from datetime import UTC, date, datetime
from uuid import UUID

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.errors import AppError
from alpha_radar.event_reviews import ledger, recovery, repository, studies
from alpha_radar.event_reviews.periods import LOCAL, Period, Window, comparable, window
from alpha_radar.event_reviews.schemas import Comparison, Review, Session
from alpha_radar.event_simulator.schemas import SimulationSettings


def fingerprint(report: Review) -> str:
    # Volatile clock fields alone do not invalidate an unchanged research snapshot.
    substantive = report.model_dump(
        mode="json",
        exclude={
            "cutoff": True,
            "signal_scope_until": True,
            "observed_through": True,
            "warnings": {"observed_through"},
            "current_date": True,
            "next_date": True,
            "fingerprint": True,
            "equity": True,
            "comparison": {"cutoff"},
            "recovery": {"blocked_seconds", "follow_up_observed_through"},
        },
    )
    return hashlib.sha256(
        json.dumps(substantive, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def performance(slice_: repository.LedgerSlice, period: Period) -> ledger.Performance:
    return ledger.summarize(
        slice_.rows,
        opening=slice_.opening,
        opened=slice_.opened,
        pending=slice_.pending,
        carried=slice_.carried,
        intervals=period != "daily",
    )


async def compute(
    db: AsyncSession,
    run: repository.SimulationSession,
    period: Period,
    bounds: Window,
    now: datetime,
) -> Review:
    current = now.astimezone(LOCAL).date()
    comparison = comparable(bounds, window(period, bounds.previous_date, now))
    slice_ = await repository.ledger(db, run, bounds)
    summary = performance(slice_, period)
    previous = None
    if comparison is not None and comparison.cutoff > run.started_at:
        prior = await repository.ledger(db, run, comparison)
        previous = Comparison(
            start=comparison.start,
            cutoff=comparison.cutoff,
            performance=performance(prior, period),
            same_elapsed=bounds.cutoff != bounds.end,
        )
    bets = await repository.cohort_bets(db, run, bounds)
    # Paused sessions still record skip decisions. An archived session cannot add new signals.
    archived_at = run.stopped_at if run.status == "archived" else None
    signal_scope_until = min(now, archived_at) if archived_at is not None else now
    candidates = await repository.strong_cohort(db, run, bounds, signal_scope_until)
    in_period = [row for row in candidates if bounds.start <= row.generated_at < bounds.cutoff]
    decisions = await repository.decisions(db, run, [row.id for row in in_period])
    first_recorded_at, facts = await repository.warnings(db, run, bounds, signal_scope_until)
    queued, deliveries = await repository.alerts(db, in_period)
    valid = summary.valid.samples
    report = Review(
        session=Session(
            id=run.id,
            started_at=run.started_at,
            stopped_at=run.stopped_at,
            strategy_version=run.strategy_version,
            signal_version=run.signal_version,
            settlement_version=run.settlement_version,
            settings=SimulationSettings.model_validate(run.settings_snapshot),
            sources=await repository.settlement_sources(db, run),
        ),
        period=period,
        date=bounds.date,
        start=bounds.start,
        end=bounds.end,
        cutoff=bounds.cutoff,
        signal_scope_until=signal_scope_until,
        observed_through=now,
        in_progress=bounds.cutoff != bounds.end,
        previous_date=bounds.previous_date,
        current_date=current,
        next_date=bounds.next_date if bounds.next_date <= current else None,
        performance=summary,
        comparison=previous,
        equity=ledger.equity(
            bounds, slice_.rows, slice_.opening, max(bounds.start, run.started_at)
        ),
        calendar=ledger.calendar(bounds, slice_.rows, slice_.opening, run.started_at),
        groups=ledger.groups(
            slice_.rows,
            {row.id for row in bets if row.settled_at is not None and row.settled_at < now},
            period != "daily",
            bets,
        ),
        signal_quality=studies.quality(in_period, bets, decisions, now),
        warnings=studies.warning_stats(
            bounds,
            signal_scope_until,
            run.created_at,
            first_recorded_at,
            facts,
            candidates,
            truncated_by_archive=archived_at is not None and archived_at <= now,
        ),
        alerts=studies.alert_stats(queued, deliveries),
        recovery=await recovery.summarize(db, run.id, bounds, now),
        sample_level=(
            "insufficient"
            if valid < 30
            else "initial"
            if valid < 100
            else "research"
            if valid < 300
            else "extended"
        ),
    )
    report.fingerprint = fingerprint(report)
    return report


async def review(
    db: AsyncSession,
    session_id: UUID | None,
    period: Period,
    anchor: date | None,
    *,
    at: datetime | None = None,
    refresh: bool = False,
) -> tuple[Review, bool]:
    now = at or datetime.now(UTC)
    today = now.astimezone(LOCAL).date()
    day = anchor or today
    if day > today or day.year < 2000:
        raise AppError(status_code=422, code="invalid_review_date", message="Invalid review date.")
    bounds = window(period, day, now)
    run = await repository.session_for(db, session_id)
    if run is None:
        raise AppError(
            status_code=404, code="simulation_not_found", message="Simulation was not found."
        )
    key = (
        f"alpha-radar:review:stats:v3:{run.id}:{period}:{bounds.date}:{int(now.timestamp()) // 10}"
    )
    if at is not None:
        return await compute(db, run, period, bounds, now), False
    async with Redis.from_url(  # pyright: ignore[reportUnknownMemberType]
        get_settings().redis_url,
        socket_timeout=0.25,
        socket_connect_timeout=0.25,
    ) as cache:
        if not refresh:
            try:
                raw = await cache.get(key)
                if isinstance(raw, bytes):
                    return Review.model_validate_json(raw), True
            except (RedisError, ValidationError):
                pass
        report = await compute(db, run, period, bounds, now)
        try:
            await cache.set(key, report.model_dump_json(), ex=10)
        except RedisError:
            pass
    return report, False

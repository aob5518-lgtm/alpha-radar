"""Read-only projection of an existing closed-candle assessment."""

from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid5

from pydantic import BaseModel

from alpha_radar.event_contracts.horizons import PaperHorizon, freshness
from alpha_radar.event_contracts.shadow_rules import (
    EPISODE_LOOKBACK,
    FRESHNESS,
    HORIZONS,
    OBSERVATION_MIN,
    ORDINARY_MIN,
    RSI_HIGH,
    RSI_LOW,
    RULES,
    STRONG_MIN,
    Direction,
)
from alpha_radar.event_contracts.shadow_schemas import ShadowAssessment, ShadowResponse
from alpha_radar.event_contracts.strategy import Horizon, utc

AssessmentDisplayState = Literal["WAITING", "DEVELOPING", "WATCH", "BLOCKED"]
NAMESPACE = UUID("aa1d2ad7-0c98-4052-9484-87fd270ca1a9")
DEVIATION = ("bollinger_extreme", "vwap_extension", "atr_impulse")
PREPARATION_REASONS = {"no_rejection", "observation_only"}
BLOCKERS = {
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
}


class Warning(BaseModel):
    id: UUID
    market_instrument_id: UUID
    symbol: str
    horizon_minutes: Horizon
    direction: Direction
    score: int
    reason: str
    episode_at: datetime
    as_of: datetime
    expires_at: datetime
    dedup_until: datetime


class ConfirmedSignal(BaseModel):
    signal_id: UUID
    symbol: str
    horizon_minutes: PaperHorizon
    direction: Direction
    score: int
    confirmed_at: datetime
    expires_at: datetime


class MonitorSignal(BaseModel):
    symbol: str
    horizon_minutes: PaperHorizon
    assessment: ShadowAssessment
    state: AssessmentDisplayState = "WAITING"
    reason: str
    potential_direction: Direction | None = None
    score_expires_at: datetime | None = None
    state_expires_at: datetime | None = None
    ordinary: bool = False
    warning: Warning | None = None
    confirmed: ConfirmedSignal | None = None


def potential_direction(assessment: ShadowAssessment) -> Direction | None:
    if assessment.direction is not None:
        return assessment.direction
    rsi = assessment.features.get("extreme_rsi")
    if not assessment.evidence.get("rsi_extreme") or rsi is None or not 0 <= rsi <= 100:
        return None
    if rsi >= RSI_HIGH:
        return "lower"
    if rsi <= RSI_LOW:
        return "higher"
    return None


def episode_end(horizon: Horizon, episode: datetime) -> datetime:
    # Latest possible close with this reset still in the frozen evaluator's window.
    return (
        episode + timedelta(minutes=RULES[horizon].trigger_minutes * EPISODE_LOOKBACK) + FRESHNESS
    )


def unavailable(symbol: str, horizon: PaperHorizon, assessment: ShadowAssessment) -> MonitorSignal:
    return MonitorSignal(
        symbol=symbol,
        horizon_minutes=horizon,
        assessment=assessment,
        reason=assessment.reason,
        state="BLOCKED" if assessment.reason in BLOCKERS else "WAITING",
    )


def project(
    symbol: str, sample: ShadowResponse, now: datetime, *, seen_episode: bool = False
) -> MonitorSignal:
    assessment = sample.assessment
    horizon = sample.horizon_minutes
    if horizon not in HORIZONS:
        raise ValueError("Early warning only accepts Event Signal V1 horizons")
    cutoff = utc(assessment.as_of) if assessment.as_of else None
    deadline = (
        min(cutoff + FRESHNESS, utc(sample.valid_until))
        if cutoff is not None and sample.valid_until is not None
        else None
    )
    if cutoff is not None and (deadline is None or cutoff > now or deadline <= now):
        return unavailable(
            symbol, horizon, ShadowAssessment(reason="stale_data", as_of=assessment.as_of)
        )
    view = unavailable(symbol, horizon, assessment)
    direction = potential_direction(assessment)
    view.potential_direction = direction
    view.score_expires_at = deadline
    view.state_expires_at = deadline
    view.ordinary = assessment.state in ("HIGHER", "LOWER")
    score = assessment.score
    evidence = assessment.evidence
    episode = utc(assessment.episode_at) if assessment.episode_at else None
    has_extreme = evidence.get("rsi_extreme") is True and any(
        evidence.get(key) is True for key in DEVIATION
    )
    if view.state == "BLOCKED":
        return view
    if evidence.get("trend_conflict") or evidence.get("acceleration"):
        view.state = "BLOCKED"
        view.reason = "trend_conflict" if evidence.get("trend_conflict") else "acceleration"
        return view
    if score is None or score < OBSERVATION_MIN or not has_extreme or not cutoff or not deadline:
        return view
    if episode is None or episode >= cutoff or episode_end(horizon, episode) <= now:
        view.state, view.reason = "BLOCKED", "episode_unanchored"
        return view
    if direction is None:
        view.state, view.reason = "BLOCKED", "direction_unknown"
        return view
    # A frozen ordinary row can be shown as an ordinary signal at its own close.
    # Subsequent assessments of the same consumed episode cannot issue warnings.
    if seen_episode and not (view.ordinary and sample.signal is not None):
        view.state, view.reason = "BLOCKED", "episode_already_seen"
        return view
    if assessment.reason not in PREPARATION_REASONS and assessment.reason != "signal_recorded":
        return view
    view.state = "WATCH" if score >= ORDINARY_MIN else "DEVELOPING"
    if assessment.reason == "signal_recorded":
        view.reason = "ordinary_signal" if view.ordinary else "awaiting_official_alert"
        return view
    # An absent hard-gate flag is unknown, not proof the gate passed.
    if (
        sample.reference_instrument_id is None
        or evidence.get("trend_conflict") is not False
        or evidence.get("acceleration") is not False
    ):
        view.state, view.reason = "BLOCKED", "evidence_unavailable"
        return view
    view.warning = Warning(
        id=uuid5(
            NAMESPACE, f"{sample.market_instrument_id}:{horizon}:{direction}:{episode.isoformat()}"
        ),
        market_instrument_id=sample.market_instrument_id,
        symbol=symbol,
        horizon_minutes=horizon,
        direction=direction,
        score=score,
        reason=view.reason,
        episode_at=episode,
        as_of=cutoff,
        expires_at=deadline,
        dedup_until=episode_end(horizon, episode),
    )
    return view


def project_paper(symbol: str, sample: ShadowResponse, now: datetime) -> MonitorSignal:
    assessment = sample.assessment
    horizon = sample.horizon_minutes
    view = unavailable(symbol, horizon, assessment)
    if assessment.as_of is None:
        return view
    cutoff = utc(assessment.as_of)
    deadline = min(
        cutoff + freshness(horizon),
        utc(sample.valid_until) if sample.valid_until is not None else cutoff,
    )
    if not cutoff <= now < deadline:
        return unavailable(
            symbol, horizon, ShadowAssessment(reason="stale_data", as_of=assessment.as_of)
        )
    view.potential_direction = potential_direction(assessment)
    view.score_expires_at = deadline
    view.state_expires_at = deadline
    signal = sample.signal
    if (
        signal is None
        or view.state == "BLOCKED"
        or assessment.reason != "signal_recorded"
        or sample.reference_instrument_id is None
        or signal.result != "pending"
        or not cutoff == utc(signal.confirmed_at) <= utc(signal.generated_at) <= now
        or utc(signal.expires_at) != cutoff + timedelta(minutes=horizon)
        or signal.reference_price <= 0
        or assessment.score != signal.score
        or assessment.direction != signal.direction
    ):
        return view
    direction = signal.direction.upper()
    ordinary = ORDINARY_MIN <= signal.score < STRONG_MIN
    state = direction if ordinary else f"STRONG_{direction}"
    if signal.score < ORDINARY_MIN or assessment.state != state:
        return view
    view.ordinary = ordinary
    view.confirmed = ConfirmedSignal(
        signal_id=signal.id,
        symbol=symbol,
        horizon_minutes=horizon,
        direction=signal.direction,
        score=signal.score,
        confirmed_at=cutoff,
        expires_at=deadline,
    )
    return view

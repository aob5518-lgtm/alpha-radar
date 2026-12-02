from collections import Counter
from datetime import datetime
from decimal import Decimal
from statistics import median
from uuid import UUID

from alpha_radar.event_alerts.early_warning import episode_end
from alpha_radar.event_alerts.models import SignalAlert, SignalDelivery
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_rules import VERSION
from alpha_radar.event_reviews.ledger import PRECISION, ratio
from alpha_radar.event_reviews.models import WarningFact
from alpha_radar.event_reviews.periods import Window
from alpha_radar.event_reviews.schemas import Alerts, Latency, SignalQuality, Warnings
from alpha_radar.event_simulator.models import SimulationBet, SimulationDecision


def is_strong(signal: EventShadowSignal) -> bool:
    return (
        signal.direction in ("higher", "lower")
        and signal.assessment.get("state") == f"STRONG_{signal.direction.upper()}"
    )


def quality(
    signals: list[EventShadowSignal],
    bets: list[SimulationBet],
    decisions: list[SimulationDecision],
    observed: datetime,
) -> SignalQuality:
    ids = {row.id for row in signals}
    outcomes = Counter(
        row.result if row.settled_at is not None and row.settled_at < observed else "pending"
        for row in signals
    )
    paper = [row for row in bets if row.event_signal_id in ids and row.bet_created_at < observed]
    accepted_ids = {row.event_signal_id for row in paper}
    skips = Counter(
        row.reason
        for row in decisions
        if row.event_signal_id in ids
        and row.event_signal_id not in accepted_ids
        and row.decided_at < observed
        and row.reason != "opened"
    )
    accepted, skipped = len(accepted_ids), sum(skips.values())
    paper_outcomes = Counter(
        row.status for row in paper if row.settled_at is not None and row.settled_at < observed
    )
    resolved = outcomes["win"] + outcomes["loss"]
    return SignalQuality(
        total=len(signals),
        resolved=resolved,
        wins=outcomes["win"],
        losses=outcomes["loss"],
        pending=outcomes["pending"],
        missing=outcomes["missing"],
        win_rate=ratio(outcomes["win"], resolved),
        accepted=accepted,
        skipped=skipped,
        unknown=len(signals) - accepted - skipped,
        acceptance=ratio(accepted, accepted + skipped),
        paper_wins=paper_outcomes["win"],
        paper_losses=paper_outcomes["loss"],
        paper_win_rate=ratio(paper_outcomes["win"], paper_outcomes["win"] + paper_outcomes["loss"]),
        skip_reasons=dict(sorted(skips.items())),
    )


def seconds(later: datetime, earlier: datetime) -> Decimal:
    delta = later - earlier
    return Decimal(delta.days * 86400 + delta.seconds) + Decimal(delta.microseconds) / 1_000_000


def latency(values: list[Decimal]) -> Latency:
    ordered = sorted(value for value in values if value >= 0)
    size = len(ordered)
    return Latency(
        samples=size,
        median_seconds=median(ordered) if size else None,
        p90_seconds=ordered[(size * 9 + 9) // 10 - 1] if size >= 10 else None,
        max_seconds=ordered[-1] if size else None,
    )


def alert_stats(
    items: list[tuple[SignalAlert, EventShadowSignal]],
    deliveries: list[SignalDelivery],
) -> Alerts:
    by_id = {alert.signal_id: alert for alert, _ in items}
    counts = Counter(row.status for row in deliveries)
    return Alerts(
        queued=len(items),
        attempts=sum(row.attempt_count for row in deliveries),
        accepted=counts["accepted"],
        failed=counts["failed"],
        expired=counts["expired"],
        without_delivery_rows=len(by_id.keys() - {row.signal_id for row in deliveries}),
        to_queue=latency(
            [seconds(alert.queued_at, signal.generated_at) for alert, signal in items]
        ),
        to_provider=latency(
            [
                seconds(row.accepted_at, by_id[row.signal_id].queued_at)
                for row in deliveries
                if row.accepted_at is not None and row.status == "accepted"
            ]
        ),
    )


def identity(
    row: WarningFact | EventShadowSignal,
) -> tuple[UUID, int, str, datetime, str]:
    version = row.version if isinstance(row, EventShadowSignal) else row.strategy_version
    return row.market_instrument_id, row.horizon_minutes, row.direction, row.episode_at, version


def episode_deadline(fact: WarningFact) -> datetime:
    # Only this version has a compatible, documented episode protocol.
    if fact.strategy_version != VERSION:
        return fact.expires_at
    return episode_end(10 if fact.horizon_minutes == 10 else 30, fact.episode_at)


def warning_stats(
    period: Window,
    observed: datetime,
    active_from: datetime,
    first_recorded_at: datetime | None,
    facts: list[WarningFact],
    strong: list[EventShadowSignal],
    *,
    truncated_by_archive: bool = False,
) -> Warnings:
    cutoff = min(period.cutoff, observed)
    if (
        first_recorded_at is None
        or first_recorded_at >= cutoff
        or cutoff <= max(active_from, period.start)
    ):
        return Warnings(
            first_recorded_at=None,
            observed_through=observed,
            count=None,
            converted=None,
            unconverted=None,
            observing=None,
            truncated=None,
            strong_without_recorded_warning=None,
            conversion_rate=None,
            recorded_strong_coverage=None,
            mean_lead_seconds=None,
            lead=latency([]),
            lead_buckets=None,
        )
    key_to_fact = {identity(row): row for row in facts if row.first_observed_at < cutoff}
    key_to_signal = {identity(row): row for row in strong if row.generated_at < observed}

    def prior_warning(signal: EventShadowSignal) -> WarningFact | None:
        fact = key_to_fact.get(identity(signal))
        return (
            fact
            if fact and fact.first_observed_at < signal.generated_at <= episode_deadline(fact)
            else None
        )

    selected = [row for row in key_to_fact.values() if period.start <= row.first_observed_at]
    strong_selected = [
        row
        for row in strong
        if period.start <= row.generated_at < cutoff
        and row.episode_at >= max(first_recorded_at, active_from)
    ]
    leads: list[Decimal] = []
    matured = matured_converted = unresolved = converted = observing = truncated = 0
    for fact in selected:
        signal = key_to_signal.get(identity(fact))
        matched = signal is not None and prior_warning(signal) is not None
        if matched and signal is not None:
            converted += 1
            leads.append(seconds(signal.generated_at, fact.first_observed_at))
        if episode_deadline(fact) <= observed:
            matured += 1
            matured_converted += int(matched)
            unresolved += int(not matched)
        elif not matched:
            if truncated_by_archive:
                truncated += 1
            else:
                observing += 1
    without = sum(prior_warning(row) is None for row in strong_selected)
    lead_buckets = {"<1m": 0, "1–<3m": 0, "3–<5m": 0, ">=5m": 0}
    for lead in leads:
        lead_buckets[
            "<1m" if lead < 60 else "1–<3m" if lead < 180 else "3–<5m" if lead < 300 else ">=5m"
        ] += 1
    return Warnings(
        first_recorded_at=first_recorded_at,
        observed_through=observed,
        count=len(selected),
        converted=converted,
        unconverted=unresolved,
        observing=observing,
        truncated=truncated,
        strong_without_recorded_warning=without if strong_selected else None,
        conversion_rate=ratio(matured_converted, matured),
        recorded_strong_coverage=ratio(len(strong_selected) - without, len(strong_selected)),
        mean_lead_seconds=(sum(leads, Decimal(0)) / len(leads)).quantize(PRECISION)
        if leads
        else None,
        lead=latency(leads),
        lead_buckets=lead_buckets,
    )

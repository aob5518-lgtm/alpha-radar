"""Replay the existing evaluator over a bounded, read-only SQL export."""

import argparse
import gzip
import hashlib
import json
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import median
from uuid import NAMESPACE_OID, uuid5

from alpha_radar.event_alerts.early_warning import episode_end, project
from alpha_radar.event_contracts.shadow_repository import macro_bounds
from alpha_radar.event_contracts.shadow_rules import (
    FRESHNESS,
    HORIZONS,
    MACRO_WINDOW,
    RULES,
    SYMBOLS,
    WINDOW,
)
from alpha_radar.event_contracts.shadow_schemas import ShadowAssessment, ShadowResponse
from alpha_radar.event_contracts.shadow_strategy import Candle, Series, evaluate
from alpha_radar.events.models import Event


def instant(value):
    return datetime.fromisoformat(value).astimezone(UTC)


def load(path):
    candles = defaultdict(list)
    quotes = defaultdict(list)
    reference = defaultdict(set)
    macro = []
    digest = hashlib.sha256()
    with gzip.open(path, "rt", encoding="utf-8") as source:
        for line in source:
            digest.update(line.encode())
            kind, *values = json.loads(line)
            if kind == "candle":
                (
                    symbol,
                    provider,
                    interval,
                    opened,
                    closed,
                    op,
                    high,
                    low,
                    close,
                    volume,
                    _,
                ) = values
                if provider == "binance_index":
                    reference[symbol].add(instant(closed))
                else:
                    candles[symbol, interval].append(
                        Candle(
                            instant(opened),
                            instant(closed),
                            op,
                            high,
                            low,
                            close,
                            volume,
                        )
                    )
            elif kind == "quote":
                symbol, observed, provider_at, ingested = values
                quotes[symbol].append(
                    (
                        instant(observed),
                        instant(provider_at) if provider_at else None,
                        instant(ingested),
                    )
                )
            elif kind == "macro":
                created, detected, updated, scheduled, released, scheduled_date = values
                macro.append(
                    (
                        max(instant(created), instant(detected), instant(updated)),
                        Event(
                            scheduled_at=instant(scheduled) if scheduled else None,
                            actual_release_at=instant(released) if released else None,
                            scheduled_date=date.fromisoformat(scheduled_date)
                            if scheduled_date
                            else None,
                        ),
                    )
                )
    return candles, quotes, reference, macro, digest.hexdigest()


def summarize(warnings, strong, horizon, end):
    lead = []
    unmatched = pending = direct = 0
    for episode, observed in warnings.items():
        confirmed = strong.get(episode)
        if confirmed and confirmed > observed:
            lead.append(int((confirmed - observed).total_seconds()))
        elif episode_end(horizon, episode[1]) <= end:
            unmatched += 1
        else:
            pending += 1
    for episode, confirmed in strong.items():
        if episode not in warnings or warnings[episode] >= confirmed:
            direct += 1
    return {
        "warnings": len(warnings),
        "later_strong": len(lead),
        "no_strong_after_episode_window": unmatched,
        "right_censored": pending,
        "strong_without_prior_warning": direct,
        "median_lead_seconds": median(lead) if lead else None,
        "lead_seconds": dict(sorted(Counter(lead).items())),
    }


def replay(symbol, horizon, candles, quotes, reference, macro, start, end):
    instrument_id = uuid5(NAMESPACE_OID, f"bybit:perpetual:{symbol}")
    rules = RULES[horizon]
    trigger = candles[symbol, rules.trigger.value]
    context = candles[symbol, rules.context.value]
    context_closes = [bar.closed for bar in context]
    observed_quotes = [row[0] for row in quotes[symbol]]
    frozen = set()
    warnings = {}
    strong = {}
    reasons = Counter()
    for index, bar in enumerate(trigger):
        now = bar.closed + timedelta(seconds=30)
        if not start <= now <= end:
            continue
        context_end = bisect_right(context_closes, bar.closed)
        quote_index = bisect_right(observed_quotes, now) - 1
        quote_ok = False
        while quote_index >= 0 and now - observed_quotes[quote_index] <= FRESHNESS:
            observed, provider_at, ingested = quotes[symbol][quote_index]
            if ingested <= now:
                quote_ok = provider_at is None or now - FRESHNESS <= provider_at <= now
                break
            quote_index -= 1
        macro_blocked = any(
            known <= now
            and (bounds := macro_bounds(event, now)) is not None
            and bounds[0] <= bar.closed + MACRO_WINDOW
            and bounds[1] >= bar.closed - MACRO_WINDOW
            for known, event in macro
        )
        assessment = ShadowAssessment.model_validate(
            evaluate(
                Series(
                    instrument_id,
                    rules.trigger,
                    trigger[max(0, index + 1 - WINDOW) : index + 1],
                ),
                Series(
                    instrument_id,
                    rules.context,
                    context[max(0, context_end - WINDOW) : context_end],
                ),
                horizon,
                instrument_id=instrument_id,
                now=now,
                macro_blocked=macro_blocked,
                reference_available=bar.closed in reference[symbol],
                snapshot_available=quote_ok,
            )
        )
        reasons[assessment.reason] += 1
        if assessment.episode_at is None:
            continue
        snapshot = ShadowResponse(
            asset_id=instrument_id,
            market_instrument_id=instrument_id,
            reference_instrument_id=uuid5(NAMESPACE_OID, f"binance_index:{symbol}"),
            symbol=symbol[:-4],
            horizon_minutes=horizon,
            assessment=assessment,
            valid_until=bar.closed + FRESHNESS,
        )
        view = project(symbol, snapshot, now)
        direction = assessment.direction or view.potential_direction
        episode = direction, assessment.episode_at
        if direction is None or episode in frozen:
            continue
        if assessment.state != "WAIT":
            frozen.add(episode)
            if assessment.episode_at >= start and assessment.state.startswith(
                "STRONG_"
            ):
                strong[episode] = now
        elif view.warning and assessment.episode_at >= start:
            warnings.setdefault(episode, now)
    return {
        "symbol": symbol,
        "horizon_minutes": horizon,
        "assessment_reasons": dict(reasons),
        **summarize(warnings, strong, horizon, end),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--start", type=instant, required=True)
    parser.add_argument("--end", type=instant, required=True)
    args = parser.parse_args()
    if args.start >= args.end:
        parser.error("start must precede end")
    candles, quotes, reference, macro, digest = load(args.input)
    if any(not reference[symbol] or not quotes[symbol] for symbol in SYMBOLS):
        parser.error("missing historical quote or reference coverage")
    print(
        json.dumps(
            {
                "start": args.start.isoformat(),
                "end": args.end.isoformat(),
                "input_sha256": digest,
                "macro_records": len(macro),
                "evaluation_delay_seconds": 30,
                "reports": [
                    replay(
                        symbol,
                        horizon,
                        candles,
                        quotes,
                        reference,
                        macro,
                        args.start,
                        args.end,
                    )
                    for symbol in SYMBOLS
                    for horizon in HORIZONS
                ],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()

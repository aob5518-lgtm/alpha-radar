"""Compare sanitized platform records to independently timestamped index observations."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, TypeAdapter, field_validator

from alpha_radar.event_trend.pricing import ExactObservation, Result, exact_price, result, targets

Symbol = Literal["BTCUSDT", "ETHUSDT"]
ExactMoney = Annotated[Decimal, Field(allow_inf_nan=False, ge=0)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator(
        "entry_index",
        "settlement_index",
        "price",
        "stake",
        "total_payout",
        "contract_payout_multiplier",
        check_fields=False,
        mode="before",
    )
    @classmethod
    def decimal_string(cls, value: object) -> object:
        if not isinstance(value, str):
            raise ValueError("Supply decimal values as strings to preserve source precision")
        return value


class PlatformOrder(Record):
    symbol: Symbol
    direction: Literal["higher", "lower"]
    horizon: Literal[10, 30, 60, 1440]
    requested_at: PositiveInt | None = None
    opened_at: PositiveInt
    settled_at: PositiveInt
    entry_index: ExactMoney
    settlement_index: ExactMoney
    stake: ExactMoney
    total_payout: ExactMoney
    contract_payout_multiplier: ExactMoney | None = None
    outcome: Literal["win", "loss", "tie"]


class Observation(Record):
    symbol: Symbol
    index_at: PositiveInt
    observed_at: PositiveInt
    price: ExactMoney
    source: Literal["binance-usdm-index"]


class Comparison(TypedDict):
    orders: int
    distinct_opportunities: int
    matched: int
    unmatched: int
    platform_inconsistent: int
    orders_with_internal_issues: int
    outcome_agreement: float | None
    measurements: list[dict[str, object]]


def order_issues(order: PlatformOrder) -> tuple[list[str], Result | None]:
    issues: list[str] = []
    expected = None
    if min(order.entry_index, order.settlement_index) <= 0:
        issues.append("nonpositive_platform_price")
    else:
        expected = result(order.direction, order.entry_index, order.settlement_index)
        if expected != order.outcome:
            issues.append("reported_outcome_differs_from_price_direction")
    if order.opened_at >= order.settled_at:
        issues.append("settlement_not_after_entry")
    if order.requested_at is not None and order.requested_at > order.opened_at:
        issues.append("request_after_entry")
    if order.stake <= 0:
        issues.append("nonpositive_stake")
    if order.outcome == "win" and order.total_payout <= order.stake:
        issues.append("win_without_positive_return")
    elif order.outcome == "loss" and order.total_payout != 0:
        issues.append("loss_with_nonzero_return")
    elif order.outcome == "tie" and order.total_payout != order.stake:
        issues.append("tie_without_full_refund")
    quote = order.contract_payout_multiplier
    if quote is not None:
        if quote <= 1:
            issues.append("invalid_contract_payout_multiplier")
        elif order.outcome == "win" and order.total_payout != order.stake * quote:
            issues.append("win_return_differs_from_contract_quote")
    return issues, expected


def compare(orders: list[PlatformOrder], observations: list[Observation]) -> Comparison:
    quotes: dict[tuple[Symbol, int], ExactObservation] = {}
    for obs in observations:
        key = (obs.symbol, obs.index_at)
        if key in quotes:
            raise ValueError("Duplicate index observation identity")
        if obs.price <= 0 or obs.observed_at < obs.index_at:
            raise ValueError("Invalid price or index observation time")
        quotes[key] = ExactObservation(
            obs.symbol, obs.index_at, obs.observed_at, obs.price, obs.source
        )
    metrics: list[dict[str, object]] = []
    groups: dict[tuple[Symbol, str, int, Decimal, int], list[int]] = {}
    states: list[str] = []
    for order in orders:
        issues, expected = order_issues(order)
        key = (order.symbol, order.direction, order.opened_at, order.entry_index, order.settled_at)
        opened = quotes.get((order.symbol, order.opened_at))
        settled = quotes.get((order.symbol, order.settled_at))
        a = (
            exact_price(opened, order.symbol, order.opened_at, opened.observed_at)
            if opened
            else None
        )
        b = (
            exact_price(settled, order.symbol, order.settled_at, settled.observed_at)
            if settled
            else None
        )
        measured = result(order.direction, a, b) if a is not None and b is not None else None
        classification = measured == order.outcome if measured is not None else None
        state = "unmatched" if classification is None else "agree" if classification else "disagree"
        groups.setdefault(key, []).append(len(metrics))
        states.append(state)
        entry_error = abs(a - order.entry_index) if a is not None else None
        settle_error = abs(b - order.settlement_index) if b is not None else None
        assumed = (
            targets(order.requested_at, order.horizon) if order.requested_at is not None else None
        )
        metrics.append(
            {
                "symbol": order.symbol,
                "horizon": order.horizon,
                "direction": order.direction,
                "opened_at": order.opened_at,
                "settled_at": order.settled_at,
                "platform_price_change": order.settlement_index - order.entry_index,
                "entry_absolute_error": entry_error,
                "settlement_absolute_error": settle_error,
                "entry_relative_error": entry_error / order.entry_index
                if entry_error is not None and order.entry_index > 0
                else None,
                "settlement_relative_error": settle_error / order.settlement_index
                if settle_error is not None and order.settlement_index > 0
                else None,
                "entry_time_minus_assumed_ms": order.opened_at - assumed[0] if assumed else None,
                "expiry_time_minus_assumed_ms": order.settled_at - assumed[1] if assumed else None,
                "platform_duration_minus_nominal_ms": order.settled_at
                - order.opened_at
                - order.horizon * 60_000,
                "platform_result": order.outcome,
                "result_from_platform_prices": expected,
                "platform_order_issues": issues,
                "public_index_result": measured,
                "platform_net": order.total_payout - order.stake,
                "actual_return_multiplier": (
                    order.total_payout / order.stake if order.stake > 0 else None
                ),
                "contract_payout_multiplier": order.contract_payout_multiplier,
            }
        )
    counts: Counter[str] = Counter()
    for indexes in groups.values():
        conflicting = (
            len(
                {
                    (orders[i].settlement_index, orders[i].outcome, orders[i].horizon)
                    for i in indexes
                }
            )
            > 1
        )
        inconsistent = conflicting or any(metrics[i]["platform_order_issues"] for i in indexes)
        state = "platform_inconsistent" if inconsistent else states[indexes[0]]
        counts[state] += 1
        for i in indexes:
            metrics[i]["split_order_conflict"] = conflicting
            metrics[i]["opportunity_match_status"] = state
    matched = counts["agree"] + counts["disagree"]
    return {
        "orders": len(orders),
        "distinct_opportunities": len(groups),
        "matched": matched,
        "unmatched": counts["unmatched"],
        "platform_inconsistent": counts["platform_inconsistent"],
        "orders_with_internal_issues": sum(bool(row["platform_order_issues"]) for row in metrics),
        "outcome_agreement": counts["agree"] / matched if matched else None,
        "measurements": metrics,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sanitized offline event-contract comparison")
    parser.add_argument("orders", type=Path)
    parser.add_argument("observations", type=Path)
    args = parser.parse_args()
    order_rows = TypeAdapter(list[PlatformOrder]).validate_json(args.orders.read_bytes())
    observation_rows = TypeAdapter(list[Observation]).validate_json(args.observations.read_bytes())
    print(json.dumps(compare(order_rows, observation_rows), default=str, indent=2))

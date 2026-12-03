from collections import Counter, deque
from dataclasses import replace
from decimal import Decimal
from typing import cast

import pytest

from alpha_radar.event_precision.config import MINUTE
from alpha_radar.event_precision.metrics import ResultRow
from alpha_radar.event_precision.replay import settle
from alpha_radar.event_precision.study import Features
from alpha_radar.event_precision_v2.replay import (
    SPEC,
    Cue,
    conditional,
    models,
    rejection_pattern,
    source_groups,
)
from alpha_radar.event_precision_v2.risk import (
    Environment,
    Mode,
    random_controls,
    shadow_recovers,
    simulate,
    stratum,
)
from alpha_radar.event_trend.data import Candle
from alpha_radar.event_trend.pricing import Label, Result


def candle(index: int, high: int, low: int, start: int, close: int) -> Candle:
    return Candle(
        index * 5 * MINUTE,
        (index + 1) * 5 * MINUTE,
        Decimal(start),
        Decimal(high),
        Decimal(low),
        Decimal(close),
        Decimal(10),
    )


@pytest.mark.parametrize(
    ("side", "bar"),
    [(1, candle(20, 110, 95, 100, 100)), (-1, candle(20, 105, 90, 100, 100))],
)
def test_rejection_is_mirrored_and_reads_only_the_contiguous_prior_boundary(
    side: int, bar: Candle
) -> None:
    prior = tuple(candle(i, 105, 95, 100, 100) for i in range(20))
    assert rejection_pattern(bar, prior, side) == (True, True)
    assert rejection_pattern(bar, prior, -side) == (False, False)
    assert rejection_pattern(bar, (*prior[:19], bar), side) == (False, False)
    assert rejection_pattern(bar, (*prior[:18], prior[17], prior[19]), side) == (False, False)


def test_touch_outside_exact_edge_and_weak_wick_are_distinct() -> None:
    prior = tuple(candle(i, 105, 95, 100, 100) for i in range(20))
    assert rejection_pattern(candle(20, 105, 98, 102, 100), prior, 1) == (False, False)
    assert rejection_pattern(candle(20, 110, 98, 100, 106), prior, 1) == (False, False)
    assert rejection_pattern(candle(20, 110, 98, 100, 105), prior, 1) == (False, False)
    assert rejection_pattern(candle(20, 106, 98, 104, 102), prior, 1) == (True, False)
    assert models({"V3": (), "V3_CONTEXT": ("conflict",)}, True, True) == ("V3", "R1", "R3")
    assert models({"V3": ("no_data",), "V3_CONTEXT": ("no_data",)}, True, True) == ()


def outcome(name: str, request: int, known: int, value: Result) -> ResultRow:
    return ResultRow(
        name,
        request,
        request + 2,
        "BTCUSDT",
        30,
        "higher",
        Label(request + 1, known - 1, known, Decimal(100), Decimal(101), value),
    )


def test_shadow_uses_only_known_results_and_observes_strict_recovery_time() -> None:
    rows = [
        outcome("normal1", 10, 20, "loss"),
        outcome("normal2", 21, 40, "loss"),
        outcome("pending", 35, 55, "win"),
        outcome("same-time-block", 40, 60, "win"),
        outcome("shadow1", 41, 70, "win"),
        outcome("same-time-recover", 70, 90, "win"),
        outcome("normal3", 72, 100, "loss"),
    ]
    run = simulate(rows, [], "B", 200)
    assert [item.identity for item in run.normal] == ["normal1", "normal2", "normal3"]
    assert [item.identity for item in run.shadow] == ["shadow1"]
    assert [item.identity for item in run.skipped] == [
        "pending",
        "same-time-block",
        "same-time-recover",
    ]
    assert run.episodes == [
        {"blocked_at": 40, "side": "higher", "recovered_at": 70, "reason": "shadow_qualified"}
    ]
    assert run.blocked_ms == 30
    assert run.longest_losses == 3
    assert run.balance == Decimal("9702.99")
    assert [[row.identity for row in group] for group in run.followups] == [["normal3"]]


@pytest.mark.parametrize(
    ("mode", "results", "expected"),
    [
        ("B", ["win"], True),
        ("C", ["win"], False),
        ("C", ["win", "loss", "win"], False),
        ("C", ["loss", "win", "win"], True),
        ("D", ["win", "win"], False),
        ("D", ["win", "loss", "win"], True),
        ("D", ["loss", "win", "loss"], False),
    ],
)
def test_recovery_modes(mode: Mode, results: list[Result], expected: bool) -> None:
    assert shadow_recovers(mode, deque(results, maxlen=3)) == expected


def test_environment_recovery_requires_new_context_and_correct_direction() -> None:
    rows = [
        outcome("normal1", 10, 20, "loss"),
        outcome("normal2", 30, 40, "loss"),
        outcome("skip", 45, 70, "win"),
        outcome("same_time", 50, 65, "win"),
        outcome("accept", 51, 80, "win"),
    ]
    context = [Environment(40, "higher"), Environment(42, "lower"), Environment(50, "higher")]
    run = simulate(rows, context, "E", 200)
    assert not run.shadow
    assert run.blocked_ms == 10
    assert [item.identity for item in run.normal] == ["normal1", "normal2", "accept"]
    assert run.episodes[0]["reason"] == "new_15m_context"


def test_random_controls_match_counts_time_strata_and_no_pending_overlap() -> None:
    rows = [
        outcome(
            str(i),
            30 * i * MINUTE,
            (30 * i + (35 if i % 4 == 0 else 20)) * MINUTE,
            "win" if i > 3 else "loss",
        )
        for i in range(16)
    ]
    cutoff = 600 * MINUTE
    target = simulate(rows, [], "B", cutoff)
    draws, attempts = random_controls(rows, target, cutoff, draws=20)
    assert draws and len(draws) <= attempts
    assert (draws, attempts) == random_controls(rows, target, cutoff, draws=20)
    lookup = {row.identity: row for row in rows}
    for draw in draws:
        ids = cast(list[str], draw["ids"])
        selected = [lookup[item] for item in ids]
        assert Counter(map(stratum, selected)) == Counter(map(stratum, target.normal))
        ordered = sorted(selected, key=lambda row: row.request)
        assert all(a.label.known <= b.request for a, b in zip(ordered, ordered[1:], strict=False))


def test_wait_uses_original_expiry_and_split_purges_censored_results() -> None:
    immediate, _ = settle("id", 5 * MINUTE, SPEC, "BTCUSDT", "higher", {}, 90 * MINUTE)
    delayed, _ = settle(
        "id", 10 * MINUTE, SPEC, "BTCUSDT", "higher", {}, 90 * MINUTE, reference_at=5 * MINUTE
    )
    assert immediate is not None and delayed is not None
    assert immediate.request < immediate.reference_expires < delayed.request
    assert delayed.label.opened - immediate.label.opened == 5 * MINUTE
    assert delayed.label.known - immediate.label.known == 5 * MINUTE
    assert settle("id", 5 * MINUTE, SPEC, "BTCUSDT", "higher", {}, immediate.label.known) == (
        None,
        "result_censored",
    )
    with pytest.raises(ValueError, match="availability"):
        simulate([immediate], [], "A", immediate.label.known)


def test_conditionals_use_only_earlier_resolved_opportunities_and_shared_proxy() -> None:
    features = Features(
        (), (), 0, 0.5, "touch", True, True, False, True, False, False, False, False
    )
    make = [
        Cue("klines", row.request, features, ("V3",), row, None, None)
        for row in (
            outcome("first", 10, 40, "loss"),
            outcome("second", 20, 60, "win"),
            outcome("third", 41, 80, "win"),
        )
    ]
    conditions = conditional(make)
    no_prior, after_loss = conditions["no_known_result"], conditions["after_loss"]
    assert isinstance(no_prior, dict) and no_prior["accepted"] == 2
    assert isinstance(after_loss, dict) and after_loss["accepted"] == 1
    shared = source_groups([*make, replace(make[0], source="indexPriceKlines")], "V3")
    common = shared["common"]
    assert isinstance(common, dict) and common["loss"] == 1
    mismatch = replace(make[0], source="indexPriceKlines", row=make[1].row)
    with pytest.raises(ValueError, match="identical proxy"):
        source_groups([*make, mismatch], "V3")

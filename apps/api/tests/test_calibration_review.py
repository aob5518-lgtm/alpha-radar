from __future__ import annotations

import asyncio
import copy
import json
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from alpha_radar.event_adaptive.replay import Opportunity
from alpha_radar.event_precision_v3.analysis import holm
from alpha_radar.event_signal_calibration import observe
from alpha_radar.event_signal_calibration.analysis import statistics_spec, uncertainty
from alpha_radar.event_signal_calibration.config import DAY, iso
from alpha_radar.event_signal_calibration.data import FrozenSignal, digest, write_json
from alpha_radar.event_signal_calibration.export import execute, verify
from alpha_radar.event_signal_calibration.models import Model
from alpha_radar.event_signal_calibration.review import consistent_cutoff_proposal
from alpha_radar.event_signal_calibration.study import select, threshold
from test_event_signal_calibration import opportunity


@pytest.mark.parametrize("wins", [4, 5, 8])
def test_economic_bootstrap_full_family_can_detect_strong_advantage(wins: int) -> None:
    rows: list[Opportunity] = []
    for week in range(16):
        for index in range(9):
            row = opportunity(index, (week * 7 + 4) * DAY)
            rows.append(
                replace(row, label=replace(row.label, result="win" if index < wins else "loss"))
            )
    result = uncertainty(rows)
    p = result["economic_p"]
    assert isinstance(p, float)
    family = {f"candidate-{i}": p if i == 0 else None for i in range(112)}
    adjusted = holm(family)
    assert len(adjusted) == 112
    corrected = adjusted["candidate-0"]
    assert corrected is not None
    assert (corrected < 0.05) is (wins == 8)
    assert result == uncertainty(rows)


def test_bootstrap_resolution_and_sparse_blocks() -> None:
    spec = statistics_spec()
    assert 112 / 2001 > 0.05
    assert spec["draws"] == 20_000
    assert spec["minimum_first_holm_p"] == 112 / 20001 < 0.05
    assert uncertainty([opportunity(1)])["economic_p"] is None


def snapshot() -> dict[str, Any]:
    assessment = {
        "state": "HIGHER",
        "score": 98,
        "direction": "higher",
        "as_of": "2031-01-01T00:00:00+00:00",
        "evidence": {"wick_rejection": True},
        "features": {"current_rsi": 22},
        "regime": "reversal",
    }
    row = {
        "id": str(uuid4()),
        "symbol": "BTCUSDT",
        "horizon_minutes": 30,
        "version": "event-signal-v1",
        "direction": "higher",
        "score": 98,
        "confirmed_at": assessment["as_of"],
        "generated_at": "2031-01-01T00:00:05+00:00",
        "assessment": assessment,
    }
    return {
        "format": "calibration-production-export.1",
        "transaction_read_only": "on",
        "isolation": "repeatable read",
        "start": "2031-01-01T00:00:00+00:00",
        "end": "2031-01-02T00:00:00+00:00",
        "snapshot_at": "2031-01-03T00:00:00+00:00",
        "scope_count": 1,
        "scope_unique_ids": 1,
        "table_count": 1,
        "table_oldest_generated_at": row["generated_at"],
        "table_newest_generated_at": row["generated_at"],
        "database_revision": "fixture",
        "available_timestamp_column_exists": False,
        "rows": [row],
        "census": [
            {
                "day_utc": "2031-01-01",
                "symbol": "BTCUSDT",
                "horizon_minutes": 30,
                "version": "event-signal-v1",
                "state": "HIGHER",
                "count": 1,
            }
        ],
    }


def test_export_preserves_ordinary_identity_and_unknown_available() -> None:
    rows, manifest = verify(snapshot())
    signal = FrozenSignal.model_validate(rows[0])
    assert signal.score == 98 and signal.state == "HIGHER"
    assert signal.reason() == "availability_unknown" and signal.available is None
    assert signal.request_basis == "generation_time_proxy"
    assert manifest["missing_boolean_counts"] and manifest["missing_continuous_counts"]
    assert manifest["full_market_opportunity_population_proven"] is False


@pytest.mark.parametrize(
    ("available", "available_basis", "request_time", "request_basis", "reason"),
    [
        (None, "unknown", 5000, "recorded", "availability_unknown"),
        (5000, "unknown", 5000, "recorded", "availability_unknown"),
        (5000, "recorded", 5000, "generation_time_proxy", "request_time_proxy"),
        (5000, "recorded", None, "unknown", "request_unknown"),
        (5000, "recorded", 5000, "unknown", "request_unknown"),
        (5000, "recorded", 5000, "recorded", "eligible"),
        (5000, "recorded", 90000, "recorded", "unavailable_or_expired"),
        (5001, "recorded", 5000, "recorded", "unavailable_or_expired"),
    ],
)
def test_strict_signal_time_provenance(
    available: int | None,
    available_basis: str,
    request_time: int | None,
    request_basis: str,
    reason: str,
) -> None:
    normalized, _ = verify(snapshot())
    normalized[0].update(
        confirmed=0,
        available=available,
        available_basis=available_basis,
        request=request_time,
        request_basis=request_basis,
        valid_until=90000,
    )
    signal = FrozenSignal.model_validate(normalized[0])
    assert signal.reason() == reason
    assert signal.request == request_time and signal.available == available
    if request_time is None:
        with pytest.raises(ValueError, match="without a request"):
            signal.candidate()


def test_unmarked_legacy_times_are_not_strict_prospective_evidence() -> None:
    normalized, _ = verify(snapshot())
    record = normalized[0]
    record.update(confirmed=0, available=5000, request=5000, valid_until=90000)
    record.pop("available_basis")
    record.pop("request_basis")
    signal = FrozenSignal.model_validate(record)
    assert signal.reason() == "availability_unknown"
    assert signal.request_basis == signal.available_basis == "unknown"


def test_public_mark_price_stream_uses_official_market_route() -> None:
    route = urlsplit(observe.STREAM)
    assert (route.scheme, route.netloc, route.path) == (
        "wss",
        "fstream.binance.com",
        "/market/stream",
    )
    assert parse_qs(route.query) == {"streams": ["btcusdt@markPrice@1s/ethusdt@markPrice@1s"]}


@pytest.mark.parametrize("change", ["count", "duplicate", "census", "time", "readwrite"])
def test_export_rejects_corrupted_snapshot(change: str) -> None:
    data = snapshot()
    if change == "count":
        data["scope_count"] = 2
    elif change == "duplicate":
        data["rows"].append(copy.deepcopy(data["rows"][0]))
    elif change == "census":
        data["census"][0]["count"] = 2
    elif change == "time":
        data["rows"][0]["generated_at"] = data["end"]
    else:
        data["transaction_read_only"] = "off"
    with pytest.raises(ValueError):
        verify(data)


def test_export_prior_snapshot_detects_changed_frozen_evidence(tmp_path: Path) -> None:
    original = snapshot()
    prior, current = tmp_path / "prior.json", tmp_path / "current.json"
    write_json(prior, original)
    original["rows"][0]["assessment"]["features"]["current_rsi"] = 25
    write_json(current, original)
    execute(current, digest(current), tmp_path / "export", prior)
    report = json.loads((tmp_path / "export/manifest.json").read_text())
    assert report["previous_comparison"]["changed_frozen_ids"] == [original["rows"][0]["id"]]
    assert digest(tmp_path / "export/source.json") == digest(current)


@pytest.mark.parametrize("opposite", [False, True])
def test_threshold_order_changes_overlap_and_conflict_counts(opposite: bool) -> None:
    source = opportunity(1)
    earlier = replace(
        source,
        candidate=replace(
            source.candidate,
            identity="a",
            score=95,
            evidence={"failed_breakout": False, "momentum_deceleration": True},
        ),
    )
    later = replace(
        source,
        candidate=replace(
            source.candidate,
            identity="b",
            score=85,
            request=source.candidate.request + 1,
            side="lower" if opposite else "higher",
            evidence={"failed_breakout": True, "momentum_deceleration": True},
        ),
    )
    other = replace(later, candidate=replace(later.candidate, identity="c", symbol="ETHUSDT"))
    model = Model(name="C1a", global_rate=0.5)
    rows = [earlier, later, other]
    cut = threshold(rows, model, 1, 1)
    assert cut == 0.85  # unique first hides b; eligibility first recovers it.
    assert len(select(rows, model, cut)[0]) == 2
    proposed = consistent_cutoff_proposal(rows, model, 1, 1)
    assert proposed > 1 and select(rows, model, proposed)[0] == []
    flipped = [replace(row, label=replace(row.label, result="loss")) for row in rows]
    assert consistent_cutoff_proposal(flipped, model, 1, 1) == proposed
    assert threshold(flipped, model, 1, 1) == cut


def test_same_score_conflict_ties_use_stable_order_not_input_order() -> None:
    row = opportunity(1)
    first = replace(row, candidate=replace(row.candidate, identity="a", score=85))
    second = replace(row, candidate=replace(row.candidate, identity="b", score=85, side="lower"))
    model = Model(name="C0", global_rate=0.5)
    assert select([first, second], model, 0.85) == select([second, first], model, 0.85)
    assert len(select([first, second], model, 0.85)[0]) == 1


def test_probability_filter_before_dedup_recovers_later_candidate() -> None:
    row = opportunity(1)
    early = replace(row, candidate=replace(row.candidate, identity="a", score=75))
    later = replace(
        row,
        candidate=replace(row.candidate, identity="b", score=95, request=row.candidate.request + 1),
    )
    model = Model(name="C0", global_rate=0.5)
    assert threshold([early, later], model, 1, 1) == 0.75
    assert select([early, later], model, 0.85)[0] == [later]


def test_observer_success_and_no_historical_target_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: Counter[str] = Counter()

    async def probe(_: object) -> dict[str, object]:
        return {"serverTime": int(time.time() * 1000), "rtt_ms": 1}

    class Socket:
        async def recv(self) -> str:
            await asyncio.sleep(0.02)
            calls["messages"] += 1
            return json.dumps(
                {
                    "data": {
                        "e": "markPriceUpdate",
                        "s": "BTCUSDT" if calls["messages"] % 2 else "ETHUSDT",
                        "E": int(time.time() * 1000),
                        "i": "100",
                        "p": "102",
                    }
                }
            )

    class Connection:
        async def __aenter__(self) -> Socket:
            calls["connections"] += 1
            return Socket()

        async def __aexit__(self, *_: object) -> None:
            calls["closed"] += 1

    def connection(uri: str, **_: object) -> Connection:
        assert uri == observe.STREAM and "/market/stream?" in uri
        return Connection()

    monkeypatch.setattr(observe, "clock_probe", probe)
    monkeypatch.setattr(observe, "connect", connection)
    signals = tmp_path / "signals.json"
    normalized, _ = verify(snapshot())
    normalized[0].update(confirmed=0, request=5000, valid_until=90000)
    write_json(signals, normalized)
    result = asyncio.run(observe.run(tmp_path / "run", 1, 65536, signals, digest(signals)))
    assert result["connections"] == 1 and calls["closed"] == 1 and calls["messages"] > 0
    assert result["observation_status"] == "received_both_symbols"
    assert result["matched_observation_targets"] == 0
    assert result["targets_before_observation"] == 4
    assert result["static_snapshot_only"] is True
    assert result["new_signals_after_start_captured"] is False
    assert result["connection_timings"] and result["resources"]
    assert result["stream_endpoint"] == observe.STREAM
    first = cast(dict[str, dict[str, float | int]], result["first_message_timings_by_symbol"])
    assert set(first) == {"BTCUSDT", "ETHUSDT"}
    for point in first.values():
        assert 0 <= point["since_connected_seconds"] <= point["since_connect_attempt_seconds"]
        assert point["since_connect_attempt_seconds"] <= point["since_observation_start_seconds"]
        assert point["received_utc_ns"] > 0 and point["monotonic_ns"] > 0


def test_observer_access_failure_stops_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0

    async def denied(_: object) -> dict[str, object]:
        nonlocal attempts
        attempts += 1
        raise OSError("synthetic access restriction")

    monkeypatch.setattr(observe, "clock_probe", denied)
    result = asyncio.run(observe.run(tmp_path / "failure", 1, 65536))
    assert attempts == 1 and result["connections"] == 0 and result["errors"]
    assert result["first_message_timings_by_symbol"] == {}
    assert str(result["started_utc"]) <= iso(int(time.time() * 1000))

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from decimal import Decimal
from math import isclose
from pathlib import Path
from typing import cast
from zipfile import ZipFile

import httpx
import pytest

from alpha_radar.event_adaptive.replay import Candidate, Opportunity
from alpha_radar.event_signal_calibration.analysis import probability_quality
from alpha_radar.event_signal_calibration.config import (
    COHORTS,
    DAY,
    MODELS,
    PURGE,
    TARGETS,
    VERSION,
    instant,
)
from alpha_radar.event_signal_calibration.data import (
    FrozenSignal,
    digest,
    load_index,
    pair_row,
    proxy,
    signal_export,
    unique,
    write_json,
)
from alpha_radar.event_signal_calibration.models import (
    Model,
    calibrate,
    fit,
    raw_features,
    tree,
)
from alpha_radar.event_signal_calibration.observe import Store, Tracker, clock_probe
from alpha_radar.event_signal_calibration.study import evaluation, interval_rows, select, threshold
from alpha_radar.event_signal_calibration.validate import Bundle, check_window, execute
from alpha_radar.event_trend.data import Candle
from alpha_radar.event_trend.pricing import Label


def opportunity(i: int, start: int = 0) -> Opportunity:
    at = start + i * 60_000
    won = i % 4 != 0
    c = Candidate(
        f"signal-{i}",
        "signal",
        "BTCUSDT" if i % 2 else "ETHUSDT",
        30 if i % 3 else 10,
        "higher",
        at,
        at,
        at + 90_000,
        "fixture",
        85 if i % 3 else 78,
        "reversal",
        {
            "strong": bool(i % 3),
            "wick_rejection": won,
            "acceleration": False,
            "failed_breakout": bool(i % 2),
            "momentum_deceleration": True,
        },
        {"current_rsi": float(i % 20)},
    )
    return Opportunity(
        c,
        Label(
            at,
            at + 60_000,
            at + 120_000,
            Decimal(100),
            Decimal(101 if won else 99),
            "win" if won else "loss",
        ),
    )


def test_same_signal_pairing_keeps_identity_and_marks_expired_delay() -> None:
    source = opportunity(0)
    prices = {
        i * 60_000: Candle(
            i * 60_000,
            (i + 1) * 60_000,
            Decimal(100 + i),
            Decimal(100 + i),
            Decimal(100 + i),
            Decimal(100 + i),
            None,
        )
        for i in range(20)
    }
    new = proxy(source, prices, DAY)
    pair = pair_row(source, new, DAY)
    assert pair["identity"] == source.candidate.identity
    assert pair["transition"] == "loss_to_win"
    assert pair["opening_delay_ms"] == 60_000
    assert pair["proxy_within_reference"] is True
    delayed = pair_row(source, proxy(source, prices, DAY, 1), DAY)
    assert delayed["proxy_within_reference"] is False
    assert delayed["opening_delay_ms"] == 120_000
    censored = pair_row(source, new, new.label.known)
    assert censored["transition"] == "not_directionally_pairable"
    assert censored["proxy_resolution"] == "right_censored"


def test_purge_and_future_labels_do_not_enter_training() -> None:
    source = [opportunity(i) for i in range(200)]
    end = source[-1].candidate.request
    fitted = interval_rows(source, 0, end, fitting=True)
    assert all(o.candidate.request < end - PURGE and o.label.known < end for o in fitted)
    late = replace(source[1], label=replace(source[1].label, known=end))
    assert late not in interval_rows([late], 0, end, fitting=True)
    changed = [
        replace(
            o,
            label=replace(o.label, result="loss"),
            candidate=replace(o.candidate, features={"current_rsi": 10**9}),
        )
        if o.candidate.request >= end - PURGE
        else o
        for o in source
    ]
    assert (
        fit("C2", fitted).model_dump()
        == fit("C2", interval_rows(changed, 0, end, fitting=True)).model_dump()
    )


def test_models_are_explainable_deterministic_and_roundtrip() -> None:
    rows = [opportunity(i) for i in range(200)]
    model = fit("C2", rows)
    assert model.coefficients["wick_rejection"] > 0
    assert model.normalizer is not None
    copied = Model.model_validate_json(model.model_dump_json())
    assert copied.predict(rows[3].candidate) == model.predict(rows[3].candidate)
    assert len(raw_features(rows[0].candidate)) == len(model.normalizer.medians)
    calibrate(model, rows[:20])
    assert model.calibration is None and model.calibration_n == 20
    calibrate(model, rows)
    assert model.calibration is not None
    quality = probability_quality(
        [model.predict(o.candidate) for o in rows], [int(o.label.result == "win") for o in rows]
    )
    assert quality["n"] == 200


def test_tree_depth_leaf_support_and_deterministic_split() -> None:
    node = tree([[float(i)] for i in range(200)], [float(i >= 100) for i in range(200)])
    assert node.feature == 0 and node.threshold == 99.5
    assert node.left and node.right
    assert node.left.n >= 50 and node.right.n >= 50
    assert node.left.left is None and node.right.right is None
    assert node.predict([0]) < node.predict([199])


def test_threshold_uses_predictions_only_and_never_splits_ties() -> None:
    rows = [opportunity(i * 2) for i in range(80)]
    model = fit("C0", rows)
    value = threshold(rows, model, 4, 7)
    flipped = [replace(o, label=replace(o.label, result="loss")) for o in rows]
    assert value == threshold(flipped, model, 4, 7)
    assert len(select(rows, model, value)[0]) <= 28
    constant = fit("B0", rows)
    assert threshold(rows, constant, 4, 7) > 1
    assert select(rows, constant, threshold(rows, constant, 4, 7))[0] == []


def test_high_score_ordinary_identity_and_input_causality() -> None:
    c = replace(opportunity(1).candidate, evidence={"strong": False}, score=98)
    row = FrozenSignal.model_validate(
        {**signal_export(c), "available_basis": "recorded", "request_basis": "recorded"}
    )
    assert row.state == "HIGHER" and row.candidate().evidence["strong"] is False
    assert row.reason() == "eligible"
    assert row.request is not None
    assert (
        row.model_copy(update={"available": row.request + 1}).reason() == "unavailable_or_expired"
    )
    assert row.model_copy(update={"features": {"future_mfe": 2}}).reason() == "unregistered_feature"
    assert (
        row.model_copy(update={"valid_until": row.confirmed + 120_000}).reason()
        == "reference_period_mismatch"
    )
    assert (
        row.model_copy(update={"score": 80, "state": "STRONG_HIGHER"}).reason()
        == "inconsistent_original_strong_label"
    )
    duplicate = replace(
        opportunity(0), candidate=replace(c, identity="duplicate", request=c.request + 1)
    )
    selected, reasons = unique([Opportunity(c, opportunity(1).label), duplicate])
    assert len(selected) == 1 and reasons["duplicate"] == "duplicate"


def test_brier_logloss_match_reference_and_empty_is_not_success() -> None:
    quality = probability_quality([0.5, 0.5], [0, 1])
    assert quality["brier"] == 0.25
    assert isinstance(quality["log_loss"], float)
    assert isclose(quality["log_loss"], 0.6931471805599453)
    assert probability_quality([], [])["brier"] is None


def test_evaluation_keeps_empty_months_and_settles_cross_boundary_positions() -> None:
    start = instant("2031-01-31T12:00:00+00:00")
    boundary = instant("2031-02-01T00:00:00+00:00")
    end = boundary + DAY
    row = opportunity(0, boundary - 60_000)
    row = replace(row, candidate=replace(row.candidate, strategy="core"))
    assert row.observed_by(boundary).label.result == "unverified"
    paths: dict[str, object] = {}
    report = evaluation([row], [], start, end, paths)
    months = cast(dict[str, object], report["months"])
    assert set(months) == {"2031-01", "2031-02"}
    funds = report["funds"]
    assert isinstance(funds, dict)
    assert funds["off/original"]["settled"] == {"loss": 1}
    assert funds["off/original"]["pending"] == 0


def test_observer_gap_duplicate_out_of_order_and_field_identity() -> None:
    tracker = Tracker()

    def message(at: int) -> str:
        return json.dumps(
            {"data": {"e": "markPriceUpdate", "s": "BTCUSDT", "E": at, "i": "100", "p": "102"}}
        )

    first = tracker.accept(message(1000), 1_100_000_000, 10)
    assert first["i"] == "100" and first["p"] == "102"
    assert tracker.accept(message(1000), 1_200_000_000, 20)["duplicate"]
    assert tracker.accept(message(4000), 4_100_000_000, 30)["estimated_missing_seconds"] == 2
    assert tracker.accept(message(3000), 4_200_000_000, 40)["out_of_order"]
    assert tracker.counts["duplicates"] == 1


def test_bounded_observation_storage_preserves_unowned_files(tmp_path: Path) -> None:
    unrelated = tmp_path / "preserved"
    unrelated.write_text("keep")
    root = tmp_path / "run"
    store = Store(root, 65536, 1024)
    for i in range(300):
        store.append({"i": i, "data": "x" * 700})
    assert store.total <= store.budget - store.key_limit and store.deleted_files > 0
    assert unrelated.read_text() == "keep"
    with pytest.raises(FileExistsError):
        Store(root, 65536)
    with pytest.raises(BufferError):
        store.append({"large": "x" * store.key_limit}, key=True)


def test_clock_probe_reports_rtt_and_separate_server_time() -> None:
    async def execute_probe() -> dict[str, object]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"serverTime": 123456})
            )
        ) as client:
            return await clock_probe(client)

    result = asyncio.run(execute_probe())
    assert result["serverTime"] == 123456
    assert "rtt_ms" in result and "offset_midpoint_ms" in result


def archives(root: Path, day: str, start: int) -> None:
    for symbol in ("BTCUSDT", "ETHUSDT"):
        path = root / "daily" / "indexPriceKlines" / symbol / "1m" / f"{symbol}-1m-{day}.zip"
        path.parent.mkdir(parents=True)
        lines: list[str] = []
        for i in range(1440):
            at, price = start + i * 60_000, 100 + i % 17
            lines.append(f"{at},{price},{price},{price},{price},0,{at + 59999},0,0,0,0,0")
        with ZipFile(path, "w") as z:
            z.writestr(path.with_suffix(".csv").name, "\n".join(lines))
        path.with_suffix(".zip.CHECKSUM").write_text(f"{digest(path)}  {path.name}\n")


@pytest.mark.parametrize(
    "timing",
    ["recorded", "unknown_available", "proxy_request", "unknown_request", "omitted_provenance"],
)
def test_future_entry_handles_new_dates_ids_and_rejects_early_read(
    tmp_path: Path, timing: str
) -> None:
    start = instant("2031-02-02T00:00:00+00:00")
    end = start + DAY
    trained = [opportunity(i) for i in range(120)]
    models = {name: fit(name, trained) for name in MODELS}
    keys = {
        f"{model}/{target}/{scope}": 0.0
        for model in MODELS
        for target in TARGETS
        for scope in COHORTS
    }
    bundle = Bundle(
        version=VERSION,
        rules_commit="fixture",
        frozen_at=start - DAY,
        registered_start=start,
        registered_end=end,
        model_freeze_before_window=True,
        training_snapshot="fixture",
        models=models,
        thresholds=keys,
        family_size=112,
        source_signal_sha256="fixture",
    )
    assert check_window(bundle, start, end, end) == "registered_prospective"
    with pytest.raises(ValueError, match="only after"):
        check_window(bundle, start, end, end - 1)
    model_path, signal_path = tmp_path / "models.json", tmp_path / "signals.json"
    write_json(model_path, bundle.model_dump())
    with pytest.raises(ValueError, match="only after"):
        execute(
            model_path,
            digest(model_path),
            signal_path,
            "not_read",
            tmp_path / "absent",
            start,
            end,
            tmp_path / "too_early",
            now=end - 1,
        )
    samples = [opportunity(i * 60, start) for i in range(24)]
    signal_rows = [signal_export(o.candidate) for o in samples]
    for row in signal_rows:
        if timing != "omitted_provenance":
            row.update(available_basis="recorded", request_basis="recorded")
        if timing == "unknown_available":
            row.update(available=None, available_basis="unknown")
        elif timing == "proxy_request":
            row.update(request_basis="generation_time_proxy")
        elif timing == "unknown_request":
            row.update(request=None, request_basis="unknown")
    write_json(signal_path, signal_rows)
    root = tmp_path / "archives"
    archives(root, "2031-02-02", start)
    execute(
        model_path,
        digest(model_path),
        signal_path,
        digest(signal_path),
        root,
        start,
        end,
        tmp_path / "result",
        now=end,
    )
    report = json.loads((tmp_path / "result" / "report.json").read_bytes())
    assert len(report["candidates"]) == 112 and report["automatic_pass"] is False
    assert report["core_coverage_incomplete"] is True
    assert report["incomplete_cohorts"] == (
        list(COHORTS) if timing != "recorded" else ["combined_core"]
    )
    assert set(report["quality"]) == set(MODELS)
    assert report["quality"]["B0"]["raw"]["n"] == (24 if timing == "recorded" else 0)
    assert report["signal_timing_incomplete"] is (timing != "recorded")
    expected_reason = {
        "recorded": "eligible",
        "unknown_available": "availability_unknown",
        "proxy_request": "request_time_proxy",
        "unknown_request": "request_unknown",
        "omitted_provenance": "availability_unknown",
    }[timing]
    assert report["signal_rejection_counts"] == {expected_reason: 24}
    assert report["signal_generation_time_proxies"] == (24 if timing == "proxy_request" else 0)
    assert report["signal_request_unknown"] == (
        24 if timing in ("unknown_request", "omitted_provenance") else 0
    )
    assert report["signal_population_completeness_proven"] is False
    raw = json.loads((tmp_path / "result" / "raw-candidates.json").read_bytes())
    assert len(raw) == 24
    if timing != "recorded":
        assert all("predictions" not in row and "label" not in row for row in raw)
    checksum = next(root.rglob("*.CHECKSUM"))
    checksum.write_text("0" * 64 + "  invalid.zip")
    with pytest.raises(ValueError, match="checksum"):
        load_index(root, start, end)
    assert hashlib.sha256(model_path.read_bytes()).hexdigest() == digest(model_path)

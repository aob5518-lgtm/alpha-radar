from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncConnection
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from alpha_radar.event_evidence_observer import cli
from alpha_radar.event_evidence_observer.adapter import convert, export
from alpha_radar.event_evidence_observer.cli import RetryBudget, resource_gate
from alpha_radar.event_evidence_observer.observer import Observer
from alpha_radar.event_evidence_observer.prices import Prices
from alpha_radar.event_evidence_observer.protocol import (
    COLUMNS,
    MIB,
    NS,
    VERSION,
    WS_URL,
    Clock,
    Stamp,
    encoded,
    qualification,
    sha,
    source_key,
    timestamp,
    utc,
)
from alpha_radar.event_evidence_observer.source import (
    PAGE_SQL,
    SELECT_COLUMNS,
    Source,
    require_permissions,
    window_parameters,
)
from alpha_radar.event_evidence_observer.storage import StorageFull, Store
from alpha_radar.event_signal_calibration.config import CONTINUOUS, EVIDENCE

START = timestamp("2031-01-01T00:00:00+00:00")


class SyntheticClock(Clock):
    def __init__(self, at: int = START) -> None:
        super().__init__()
        self.at = at
        self.mono = 100 * NS

    def read(self) -> Stamp:
        stamp = Stamp(self.at, self.mono, self.session)
        self.check(stamp)
        return stamp

    def advance(self, duration: int) -> None:
        self.at += duration
        self.mono += duration


def signal(number: int = 1, confirmed: int = START, generated: int | None = None) -> dict[str, Any]:
    return {
        "id": str(UUID(int=number)),
        "asset_id": str(UUID(int=100)),
        "market_instrument_id": str(UUID(int=101)),
        "reference_instrument_id": str(UUID(int=102)),
        "symbol": "BTCUSDT",
        "horizon_minutes": 30,
        "version": "event-signal-v1",
        "settlement_version": "event-shadow-v1",
        "direction": "higher",
        "score": 85,
        "episode_at": utc(confirmed),
        "confirmed_at": utc(confirmed),
        "generated_at": utc(confirmed if generated is None else generated),
        "expires_at": utc(confirmed + 30 * 60 * NS),
        "reference_price": 100,
        "reference_source": "synthetic_only",
        "assessment": {
            "as_of": utc(confirmed),
            "state": "STRONG_HIGHER",
            "direction": "higher",
            "score": 85,
            "regime": "reversal",
            "evidence": dict.fromkeys(EVIDENCE, False),
            "features": {**dict.fromkeys(CONTINUOUS, 0.0), "bybit_snapshot_price": 100.0},
        },
    }


def ingest(observer: Observer, row: dict[str, Any]) -> dict[str, Any] | None:
    stamp = observer.clock.read().record()
    return observer.ingest(row, stamp, stamp)


def message(event: int, *, symbol: str = "BTCUSDT", index: str = "101", mark: str = "102") -> str:
    return json.dumps(
        {
            "stream": symbol.lower() + "@markPrice@1s",
            "data": {
                "e": "markPriceUpdate",
                "s": symbol,
                "E": event // 1_000_000,
                "i": index,
                "p": mark,
            },
        }
    )


def limits() -> dict[str, int]:
    return {
        "signals": 64 * 1024,
        "raw": 16 * 1024,
        "key": 64 * 1024,
        "audit": 64 * 1024,
        "tmp": 32 * 1024,
        "total": MIB,
    }


@pytest.mark.parametrize("status", [403, 418, 429, 451])
@pytest.mark.parametrize("transport", ["rest_time", "websocket"])
def test_access_restriction_stops_both_transports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, transport: str
) -> None:
    calls: list[str] = []

    def rest(request: httpx.Request) -> httpx.Response:
        calls.append("rest_time")
        return httpx.Response(status, request=request)

    class Connection:
        async def __aenter__(self) -> Any:
            raise InvalidStatus(Response(status, "restricted", Headers()))

        async def __aexit__(self, *_: Any) -> None:
            return None

    def connect(*args: Any, **kwargs: Any) -> Connection:
        calls.append("websocket")
        return Connection()

    monkeypatch.setattr(cli, "connect", connect)
    store = Store(tmp_path)
    clock = SyntheticClock()
    prices = Prices(store, clock)

    async def exercise() -> None:
        access = cli.PublicAccess()
        stop = asyncio.get_running_loop().time() + 10
        async with httpx.AsyncClient(transport=httpx.MockTransport(rest)) as client:
            if transport == "rest_time":
                with pytest.raises(cli.PublicAccessStopped) as error:
                    await cli.probe(client, store, clock, access)
            else:
                with pytest.raises(cli.PublicAccessStopped) as error:
                    await cli.websocket(prices, stop, access)
            assert (error.value.transport, error.value.status) == (transport, status)
            with pytest.raises(cli.PublicAccessStopped):
                await cli.probe(client, store, clock, access)
            with pytest.raises(cli.PublicAccessStopped):
                await cli.websocket(prices, stop, access)

    try:
        asyncio.run(exercise())
        assert calls == [transport]
    finally:
        store.close()


@pytest.mark.parametrize(
    ("symbols", "scans", "failed", "probes", "reason", "seconds", "price", "passed"),
    [
        (2, 2, 0, 1, "normal_bounded_stop", 3, "both_symbols_covered", True),
        (1, 2, 0, 1, "normal_bounded_stop", 3, "partial_coverage", False),
        (0, 2, 0, 1, "normal_bounded_stop", 3, "no_messages", False),
        (2, 0, 0, 1, "normal_bounded_stop", 3, "both_symbols_covered", False),
        (2, 2, 1, 1, "normal_bounded_stop", 3, "both_symbols_covered", False),
        (2, 2, 0, 0, "normal_bounded_stop", 3, "both_symbols_covered", False),
        (2, 2, 0, 1, "early_error", 2, "both_symbols_covered", False),
        (2, 2, 0, 1, "normal_bounded_stop", 2, "both_symbols_covered", False),
    ],
)
def test_run_report_keeps_completion_and_coverage_independent(
    tmp_path: Path,
    symbols: int,
    scans: int,
    failed: int,
    probes: int,
    reason: str,
    seconds: int,
    price: str,
    passed: bool,
) -> None:
    clock = SyntheticClock()
    store = Store(tmp_path)
    try:
        prices = Prices(store, clock)
        run = cli.Run(3, scan_failures=failed, opening_probes=1, closing_probes=probes)
        run.started = clock.read()
        for offset in range(1, seconds + 1):
            clock.advance(NS)
            if offset <= scans:
                run.complete_scan(clock.read())
            for symbol in ("BTCUSDT", "ETHUSDT")[:symbols]:
                prices.consume(message(START + offset * NS, symbol=symbol), "test")
        run.ended = clock.read()
        report = run.report(clock, prices, reason, None)
        assert report["termination"] == reason
        assert report["price_status"] == price
        assert report["database_status"] == (
            "failed" if failed else "scanned" if scans else "no_scan"
        )
        assert report["actual_duration_ns"] == seconds * NS
        assert report["newly_observed_source_ids"] == report["research_requests"] == 0
        assert report["run_checks_passed"] == passed
    finally:
        store.close()


def test_duplicate_only_symbol_does_not_count_as_covered(tmp_path: Path) -> None:
    clock = SyntheticClock()
    store = Store(tmp_path)
    try:
        prices = Prices(store, clock)
        run = cli.Run(3, started=clock.read())
        for second in range(1, 4):
            clock.advance(NS)
            prices.consume(message(START + second * NS), "test")
            prices.consume(message(START + NS, symbol="ETHUSDT"), "test")
        run.ended = clock.read()
        report = run.report(clock, prices, "normal_bounded_stop", None)
        assert report["symbols_with_messages"] == ["BTCUSDT", "ETHUSDT"]
        assert report["symbols_with_coverage"] == ["BTCUSDT"]
        assert report["price_status"] == "partial_coverage"
    finally:
        store.close()


@pytest.mark.parametrize("phase", ["startup", "websocket", "periodic", "closing"])
def test_observe_preserves_restriction_and_gap_and_suppresses_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    original_client = httpx.AsyncClient
    rest_calls = 0
    database_closed = False
    websocket_started = False

    def rest(request: httpx.Request) -> httpx.Response:
        nonlocal rest_calls
        rest_calls += 1
        blocked = (phase == "startup" and rest_calls == 1) or (
            phase in {"periodic", "closing"} and rest_calls == 4
        )
        return httpx.Response(429 if blocked else 200, json={"serverTime": 1000}, request=request)

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return original_client(transport=httpx.MockTransport(rest), **kwargs)

    async def source_connect(self: Source) -> dict[str, str]:
        return {"role": "fixture"}

    async def source_close(self: Source) -> None:
        nonlocal database_closed
        database_closed = True
        await self.engine.dispose()

    async def idle(*args: Any) -> None:
        await asyncio.Event().wait()

    async def websocket(prices: Prices, stop: float, access: cli.PublicAccess) -> None:
        nonlocal websocket_started
        websocket_started = True
        if phase == "websocket":
            access.check("websocket", 418)
        await idle()

    async def periodic(
        connection: httpx.AsyncClient, prices: Prices, stop: float, access: cli.PublicAccess
    ) -> None:
        if phase == "periodic":
            await cli.probe(connection, prices.store, prices.clock, access)
        await idle()

    monkeypatch.setattr(cli, "resource_gate", dict)
    monkeypatch.setattr(cli.httpx, "AsyncClient", client)
    monkeypatch.setattr(Source, "connect", source_connect)
    monkeypatch.setattr(Source, "close", source_close)
    monkeypatch.setattr(cli, "database", idle)
    monkeypatch.setattr(cli, "websocket", websocket)
    monkeypatch.setattr(cli, "periodic_probes", periodic)
    dsn = tmp_path / "dsn"
    dsn.touch(mode=0o600)
    dsn.write_text("postgresql+asyncpg://fixture@localhost/fixture")
    root = tmp_path / "run"
    result = asyncio.run(cli.observe(root, dsn, START, START + 3600 * NS, 1))
    assert result["termination"] == "public_endpoint_restricted_or_rate_limited"
    assert result["public_restriction"]["http_status"] == (418 if phase == "websocket" else 429)
    assert result["public_restriction"]["transport"] == (
        "websocket" if phase == "websocket" else "rest_time"
    )
    assert result["incomplete_coverage_from"]
    assert not result["run_checks_passed"]
    assert database_closed
    assert websocket_started == (phase != "startup")
    assert rest_calls == {"startup": 1, "websocket": 3, "periodic": 4, "closing": 4}[phase]
    store = Store(root)
    try:
        assert list(store.records("audit"))[-1][1] == result
    finally:
        store.close()


def test_route_and_sql_only_approved_columns() -> None:
    assert "/market/stream?" in WS_URL
    assert "btcusdt@markPrice@1s/ethusdt@markPrice@1s" in WS_URL
    assert tuple(SELECT_COLUMNS.split(", ")) == COLUMNS
    assert "ORDER BY generated_at,id" in PAGE_SQL
    assert "(generated_at,id) >" in PAGE_SQL
    for forbidden in ("settled_at", "settled_price", " result", "SELECT * FROM"):
        assert forbidden not in PAGE_SQL


@pytest.mark.parametrize("state,score", [("HIGHER", 75), ("STRONG_HIGHER", 85)])
def test_archives_all_original_identities_and_real_request(
    tmp_path: Path, state: str, score: int
) -> None:
    store, clock = Store(tmp_path), SyntheticClock()
    observer = Observer(store, clock, START, START + 3600 * NS)
    row = signal()
    row["score"] = row["assessment"]["score"] = score
    row["assessment"]["state"] = state
    result = ingest(observer, row)
    assert result and result["reason"] == "eligible"
    assert result["target_open"] == START + NS
    assert result["platform_request_at"] is None
    entry = store.entries[source_key(row)]
    discovery = store.read(entry.pointer)
    assert discovery["source"] == row
    assert discovery["source_available_at"] is None
    converted, _ = convert(discovery, result)
    assert converted and converted.reason() == "eligible"
    assert converted.request_basis == "recorded"
    assert ingest(observer, row) is None
    assert len(list(store.records("signals"))) == 2
    store.close()


@pytest.mark.parametrize(
    "offset,reason",
    [
        (-1, "outside_registered_window"),
        (0, "eligible"),
        (89 * NS, "eligible"),
        (90 * NS, "unavailable_or_expired"),
        (3600 * NS, "outside_registered_window"),
    ],
)
def test_half_open_window_and_reference_expiry(tmp_path: Path, offset: int, reason: str) -> None:
    store, clock = Store(tmp_path), SyntheticClock(START + offset)
    observer = Observer(store, clock, START, START + 3600 * NS)
    decision = ingest(observer, signal())
    assert decision and decision["reason"] == reason
    assert (decision["research_request"] is not None) == (reason == "eligible")
    store.close()


def test_last_reference_second_is_flagged(tmp_path: Path) -> None:
    store, clock = Store(tmp_path), SyntheticClock(START + 89 * NS)
    decision = ingest(Observer(store, clock, START, START + 3600 * NS), signal())
    assert decision and decision["target_open_outside_reference"]
    store.close()


def test_long_delayed_signal_archived_without_request(tmp_path: Path) -> None:
    store, clock = Store(tmp_path), SyntheticClock(START + 7 * 3600 * NS)
    observer = Observer(store, clock, START, START + 86400 * NS)
    decision = ingest(observer, signal())
    assert decision and decision["reason"] == "unavailable_or_expired"
    assert decision["research_request"] is None
    assert len(store.entries) == 1
    store.close()


def test_clock_jump_latches_rejection(tmp_path: Path) -> None:
    store, clock = Store(tmp_path), SyntheticClock()
    observer = Observer(store, clock, START, START + 3600 * NS)
    clock.at += NS
    decision = ingest(observer, signal())
    assert decision and decision["reason"] == "clock_anomaly"
    clock.advance(NS)
    assert not clock.healthy
    store.close()


def test_restart_keeps_first_observation_and_single_request(tmp_path: Path) -> None:
    store, clock = Store(tmp_path), SyntheticClock()
    observer = Observer(store, clock, START, START + 3600 * NS)
    original = ingest(observer, signal())
    store.checkpoint({"start": START, "end": START + 3600 * NS, "upper": START})
    store.close()
    store = Store(tmp_path)
    clock = SyntheticClock(START + 20 * NS)
    observer = Observer(store, clock, START, START + 3600 * NS)
    assert ingest(observer, signal()) is None
    decisions = [r for _, r in store.records("signals") if r["type"] == "decision"]
    assert decisions == [original]
    store.close()


def test_crash_after_discovery_never_backfills_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, clock = Store(tmp_path), SyntheticClock()
    observer = Observer(store, clock, START, START + 3600 * NS)
    original = store.append

    def crash(kind: str, row: dict[str, Any]) -> Any:
        if row["type"] == "decision":
            raise OSError("synthetic_crash")
        return original(kind, row)

    monkeypatch.setattr(store, "append", crash)
    with pytest.raises(OSError):
        ingest(observer, signal())
    store.close()
    recovered = Store(tmp_path)
    Observer(recovered, SyntheticClock(START + NS), START, START + 3600 * NS)
    entry = recovered.entries[source_key(signal())]
    assert entry.decision and recovered.read(entry.decision)["reason"] == "request_interrupted"
    recovered.close()


def test_partial_tail_quarantined_and_complete_checksum_corruption_rejected(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.append("audit", {"type": "complete"})
    store.close()
    path = tmp_path / "audit-00000000.jsonl"
    with path.open("ab") as stream:
        stream.write(b'{"uncommitted":')
    store = Store(tmp_path)
    assert any(r["type"] == "partial_tail_quarantined" for _, r in store.records("audit"))
    assert list(tmp_path.glob("tail-*.bin"))[0].read_bytes() == b'{"uncommitted":'
    store.close()
    with path.open("ab") as stream:
        stream.write(encoded({"record": {"type": "corrupt"}, "sha256": "wrong"}) + b"\n")
    with pytest.raises(ValueError, match="checksum"):
        Store(tmp_path)


def test_changed_source_quarantined_not_overwritten(tmp_path: Path) -> None:
    store, clock = Store(tmp_path), SyntheticClock()
    observer = Observer(store, clock, START, START + 3600 * NS)
    row = signal()
    ingest(observer, row)
    changed = copy.deepcopy(row)
    changed["assessment"]["features"]["current_rsi"] = 55
    with pytest.raises(ValueError, match="immutable"):
        ingest(observer, changed)
    assert store.read(store.entries[source_key(row)].pointer)["source"] == row
    assert any(r["type"] == "source_evidence_conflict" for _, r in store.records("audit"))
    store.close()


@pytest.mark.parametrize("field", ["evidence", "features"])
def test_missing_frozen_features_rejected(tmp_path: Path, field: str) -> None:
    store, clock = Store(tmp_path), SyntheticClock()
    row = signal()
    row["assessment"][field].pop(next(iter(row["assessment"][field])))
    result = ingest(Observer(store, clock, START, START + 3600 * NS), row)
    assert result and result["reason"] == "incomplete_frozen_evidence"
    assert store.read(store.entries[source_key(row)].pointer)["source"] == row
    store.close()


def test_price_matching_never_uses_mark_or_nearest(tmp_path: Path) -> None:
    store, clock = Store(tmp_path), SyntheticClock()
    prices = Prices(store, clock)
    observer = Observer(store, clock, START, START + 3600 * NS, prices.add)
    ingest(observer, signal())
    prices.consume(message(START), "test")
    clock.advance(NS)
    prices.consume(message(START + NS, index="101", mark="999"), "test")
    clock.advance(6 * NS)
    prices.finish(clock.at)
    results = [r for _, r in store.records("key") if r["type"] == "target_result"]
    assert results[0]["candidate"]["index"] == "101"
    assert results[0]["status"] == "public_index_observation_only"
    assert not results[0]["platform_price_verified"]
    clock.advance(30 * 60 * NS)
    prices.finish(clock.at)
    results = [r for _, r in store.records("key") if r["type"] == "target_result"]
    assert results[-1]["status"] == "missing_target_second"
    store.close()


def test_missing_target_second_does_not_borrow_later_message(tmp_path: Path) -> None:
    store, clock = Store(tmp_path), SyntheticClock()
    prices = Prices(store, clock)
    ingest(Observer(store, clock, START, START + 3600 * NS, prices.add), signal())
    clock.advance(2 * NS)
    prices.consume(message(START + NS), "test")  # E near target, receipt outside its second.
    clock.advance(5 * NS)
    prices.finish(clock.at)
    result = next(r for _, r in store.records("key") if r["type"] == "target_result")
    assert result["status"] == "missing_target_second"
    store.close()


def test_duplicate_conflict_disorder_and_gap_are_audited(tmp_path: Path) -> None:
    store, clock = Store(tmp_path), SyntheticClock()
    prices = Prices(store, clock)
    ingest(Observer(store, clock, START, START + 3600 * NS, prices.add), signal())
    clock.advance(NS)
    prices.consume(message(clock.at), "test")
    prices.consume(message(clock.at), "test")
    prices.consume(message(clock.at, index="100"), "test")
    prices.consume(message(clock.at - NS), "test")
    clock.advance(6 * NS)
    prices.consume(message(clock.at), "test")
    anomalies = [r for _, r in store.records("audit") if r["type"] == "price_anomaly"]
    assert any(r["duplicate"] for r in anomalies)
    assert any(r["conflict"] for r in anomalies)
    assert any(r["out_of_order"] for r in anomalies)
    assert any(r["estimated_missing_event_seconds"] == 5 for r in anomalies)
    result = next(r for _, r in store.records("key") if r["type"] == "target_result")
    assert result["status"] == "conflicting_event_prices"
    store.close()


def test_price_restart_marks_missing_coverage_without_rematching(tmp_path: Path) -> None:
    store, clock = Store(tmp_path), SyntheticClock()
    prices = Prices(store, clock)
    ingest(Observer(store, clock, START, START + 3600 * NS, prices.add), signal())
    clock.advance(NS)
    prices.consume(message(clock.at), "test")
    store.close()
    store = Store(tmp_path)
    Prices(store, SyntheticClock(START + 10 * NS))
    result = next(r for _, r in store.records("key") if r["type"] == "target_result")
    assert result["status"] == "coverage_or_clock_interruption"
    store.close()


def test_capacity_warns_and_never_deletes_key_evidence(tmp_path: Path) -> None:
    store = Store(tmp_path, limits())
    for _ in range(50):
        store.append("key", {"type": "test", "payload": "x" * 1000})
    with pytest.raises(StorageFull):
        for _ in range(50):
            store.append("key", {"type": "test", "payload": "x" * 1000})
    records = len(list(store.records("key")))
    assert records >= 50
    assert any(r["type"] == "capacity_review_required" for _, r in store.records("audit"))
    assert store.sizes["key"] <= store.limits["key"]
    store.emergency("capacity")
    assert len(list(store.records("key"))) == records
    store.close()


def test_raw_rotation_requires_durable_audit_and_recovers_unlink_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path, limits())
    for index in range(10):
        store.append(
            "raw", {"received": {"utc_ns": index}, "event_ms": index, "payload": "x" * 1000}
        )
    before = list(tmp_path.glob("raw-*.jsonl"))
    original = store.append

    def fail_audit(kind: str, row: dict[str, Any]) -> Any:
        if row["type"] == "delete_intent":
            raise OSError("disk_audit_failure")
        return original(kind, row)

    monkeypatch.setattr(store, "append", fail_audit)
    with pytest.raises(OSError):
        store.rotate_raw(100, 101)
    assert list(tmp_path.glob("raw-*.jsonl")) == before

    def crash_after_unlink(kind: str, row: dict[str, Any]) -> Any:
        if row["type"] == "delete_complete":
            raise OSError("crash_after_unlink")
        return original(kind, row)

    monkeypatch.setattr(store, "append", crash_after_unlink)
    with pytest.raises(OSError):
        store.rotate_raw(100, 101)
    store.close()
    recovered = Store(tmp_path, limits())
    rows = [r for _, r in recovered.records("audit")]
    assert any(r["type"] == "delete_recovered" and not r["file_present"] for r in rows)
    recovered.close()


@pytest.mark.parametrize(
    "field", ["dangerous_role", "forbidden_access", "owner_or_rls", "approved_columns"]
)
def test_permission_gate_fails_closed(field: str) -> None:
    row = {
        "dangerous_role": False,
        "forbidden_access": False,
        "owner_or_rls": False,
        "approved_columns": True,
    }
    require_permissions(row)
    row[field] = not row[field]
    with pytest.raises(PermissionError):
        require_permissions(row)


def test_bounded_retry_and_resources(tmp_path: Path) -> None:
    budget = RetryBudget()
    assert [budget.delay(i * NS) for i in range(6)] == [1, 2, 4, 8, 16, 30]
    with pytest.raises(RuntimeError):
        budget.delay(7 * NS)
    assert budget.delay(610 * NS) == 1
    (tmp_path / "memory.max").write_text(str(256 * MIB))
    (tmp_path / "cpu.max").write_text("25000 100000")
    (tmp_path / "pids.max").write_text("64")
    assert resource_gate(tmp_path)["memory_max"] == str(256 * MIB)
    (tmp_path / "cpu.max").write_text("max 100000")
    with pytest.raises(ValueError, match="cpu"):
        resource_gate(tmp_path)


def test_export_contains_rejected_and_unknown_requests(tmp_path: Path) -> None:
    store, clock = Store(tmp_path / "research"), SyntheticClock()
    observer = Observer(store, clock, START, START + 3600 * NS)
    ingest(observer, signal())
    clock.advance(100 * NS)
    ingest(observer, signal(2))
    output = tmp_path / "export"
    export(store, output)
    rows = json.loads((output / "signals.json").read_bytes())
    assert len(rows) == 2 and rows[1]["request"] is None
    assert rows[1]["request_basis"] == "unknown"
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["source_ids"] == 2 and manifest["strict_time_eligible"] == 1
    assert manifest["frozen_minute_settlement_unchanged"]
    store.close()


def test_single_writer_and_unknown_directory_protected(tmp_path: Path) -> None:
    store = Store(tmp_path)
    with pytest.raises(BlockingIOError):
        Store(tmp_path)
    store.close()
    (tmp_path / "not-owned.txt").write_text("preserve")
    with pytest.raises(ValueError, match="unsafe"):
        Store(tmp_path)


def test_protocol_freeze_and_microsecond_cursor() -> None:
    assert VERSION == "event-evidence-observer-v1.1"
    assert timestamp(utc(START + 123_456_000)) == START + 123_456_000
    assert qualification(signal()) == "eligible"
    row = signal()
    row["result"] = "win"
    assert qualification(row) == "source_columns_mismatch"
    assert sha(row) != sha(signal())


def test_registration_cannot_change_before_first_scan(tmp_path: Path) -> None:
    store = Store(tmp_path)
    Observer(store, SyntheticClock(), START, START + 3600 * NS)
    store.close()
    store = Store(tmp_path)
    with pytest.raises(ValueError, match="registered_window"):
        Observer(store, SyntheticClock(), START + NS, START + 3600 * NS)
    store.close()


def test_asyncpg_timestamp_parameters_are_aware_and_preserve_microseconds() -> None:
    values = window_parameters(START + 123_456_000, START + NS)
    assert values["lower"].tzinfo is not None
    assert values["lower"].microsecond == 123456
    assert timestamp(values["upper"].isoformat()) == START + NS


def test_disconnect_spanning_future_target_is_not_continuous(tmp_path: Path) -> None:
    store, clock = Store(tmp_path), SyntheticClock()
    prices = Prices(store, clock)
    observer = Observer(store, clock, START, START + 3600 * NS, prices.add)
    ingest(observer, signal())
    prices.interrupt("synthetic_disconnect")
    clock.advance(NS)
    prices.consume(message(clock.at), "reconnected")
    clock.advance(6 * NS)
    prices.finish(clock.at)
    result = next(r for _, r in store.records("key") if r["type"] == "target_result")
    assert result["candidate"] is not None
    assert result["status"] == "coverage_or_clock_interruption"
    store.close()


def test_request_is_recorded_only_after_discovery_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, clock = Store(tmp_path), SyntheticClock()
    observer = Observer(store, clock, START, START + 3600 * NS)
    original = store.append

    def delayed_fsync(kind: str, row: dict[str, Any]) -> Any:
        pointer = original(kind, row)
        if row["type"] == "discovery":
            clock.advance(91 * NS)
        return pointer

    monkeypatch.setattr(store, "append", delayed_fsync)
    result = ingest(observer, signal())
    assert result and result["reason"] == "unavailable_or_expired"
    assert result["research_request"] is None
    store.close()


def test_bounded_price_memory_windows(tmp_path: Path) -> None:
    store, clock = Store(tmp_path), SyntheticClock()
    prices = Prices(store, clock)
    for _ in range(1100):
        prices.consume(message(clock.at), "synthetic")
        clock.advance(NS)
    assert len(prices.events["BTCUSDT"]) == 512
    assert len(prices.intervals["BTCUSDT"]) == 1024
    assert len(prices.recent) <= 11
    store.close()


def test_small_file_allocation_and_count_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path)
    assert store.total() >= sum(path.stat().st_size for path in tmp_path.iterdir())
    count = sum(1 for _ in tmp_path.iterdir())
    monkeypatch.setattr(store, "MAX_FILES", count)
    with pytest.raises(StorageFull, match="file_count"):
        store.append("raw", {"type": "small"})
    assert not list(tmp_path.glob("raw-*.jsonl"))
    store.close()


async def test_stalled_database_close_is_bounded_and_invalidated() -> None:
    class StalledConnection:
        closed = False
        invalidated = False

        async def close(self) -> None:
            await asyncio.Event().wait()

        async def invalidate(self) -> None:
            self.invalidated = True

    source = Source("postgresql+asyncpg://reader:synthetic@127.0.0.1/disposable", SyntheticClock())
    stalled = StalledConnection()
    source.connection = cast(AsyncConnection, stalled)
    async with asyncio.timeout(4):
        await source.close()
    assert stalled.invalidated and source.connection is None

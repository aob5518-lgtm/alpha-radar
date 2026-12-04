from __future__ import annotations

import argparse
import asyncio
import json
import resource
import sys
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path
from statistics import median

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .config import MINUTE, iso
from .data import load_signals, write_json

STREAM = "wss://fstream.binance.com/market/stream?streams=btcusdt@markPrice@1s/ethusdt@markPrice@1s"
SERVER_TIME = "https://fapi.binance.com/fapi/v1/time"


class Store:
    """Owns only files created in its new directory; total raw + key records is bounded."""

    def __init__(self, root: Path, budget: int, fragment: int = 1024 * 1024) -> None:
        if not 64 * 1024 <= budget <= 64 * 1024 * 1024 or fragment <= 0:
            raise ValueError("Storage budget outside allowed range")
        root.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.root, self.budget = root, budget
        self.key_limit = budget // 4
        self.fragment = min(fragment, (budget - self.key_limit) // 2)
        self.files: list[tuple[Path, int]] = []
        self.serial = 0
        self.total = self.key_bytes = self.deleted_bytes = self.deleted_files = 0
        self.first_deleted_utc: str | None = None

    def append(self, record: dict[str, object], *, key: bool = False) -> None:
        data = (json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n").encode()
        if key:
            if self.key_bytes + len(data) > self.key_limit:
                raise BufferError("Critical observation budget exhausted; stop without data loss")
            with (self.root / "signal-points.ndjson").open("ab") as stream:
                stream.write(data)
            self.key_bytes += len(data)
            return
        if len(data) > self.fragment:
            raise BufferError("One record exceeds raw fragment budget")
        if not self.files or self.files[-1][1] + len(data) > self.fragment:
            self.serial += 1
            path = self.root / f"raw-{self.serial:06d}.ndjson"
            path.touch(exist_ok=False)
            self.files.append((path, 0))
        path, size = self.files[-1]
        with path.open("ab") as stream:
            stream.write(data)
        self.files[-1] = (path, size + len(data))
        self.total += len(data)
        while self.total > self.budget - self.key_limit:
            expired, length = self.files.pop(0)
            expired.unlink()
            self.total -= length
            self.deleted_bytes += length
            self.deleted_files += 1
            self.first_deleted_utc = self.first_deleted_utc or iso(time.time_ns() // 1_000_000)


class Tracker:
    def __init__(self) -> None:
        self.latest: dict[str, tuple[int, int]] = {}
        self.seen: dict[str, set[tuple[int, str, str]]] = {"BTCUSDT": set(), "ETHUSDT": set()}
        self.counts: Counter[str] = Counter()
        self.gaps: list[dict[str, object]] = []
        self.min_lag: float | None = None
        self.max_lag: float | None = None
        self.interval_sum: Counter[str] = Counter()
        self.interval_n: Counter[str] = Counter()
        self.intervals: dict[str, list[int]] = {"BTCUSDT": [], "ETHUSDT": []}
        self.receive_intervals: dict[str, list[float]] = {"BTCUSDT": [], "ETHUSDT": []}
        self.samples: dict[str, dict[str, object]] = {}

    def accept(self, payload: str, received_ns: int, monotonic_ns: int) -> dict[str, object]:
        envelope = json.loads(payload)
        data = envelope["data"]
        symbol = data["s"]
        event = data["E"]
        index, mark = str(data["i"]), str(data["p"])
        if (
            symbol not in self.latest.keys() | self.seen.keys()
            or data["e"] != "markPriceUpdate"
            or type(event) is not int
            or event < 0
            or not all(Decimal(v).is_finite() and Decimal(v) > 0 for v in (index, mark))
        ):
            raise ValueError("Invalid public index message")
        identity = (event, index, mark)
        duplicate = identity in self.seen[symbol]
        previous = self.latest.get(symbol)
        delta = event - previous[0] if previous else None
        self.counts[f"{symbol}/messages"] += 1
        self.counts["duplicates"] += duplicate
        self.counts["out_of_order"] += delta is not None and delta < 0
        missing = max(0, delta // 1000 - 1) if delta is not None and delta > 0 else 0
        self.counts["estimated_missing_seconds"] += missing
        if delta is not None and delta > 0:
            self.interval_sum[symbol] += delta
            self.interval_n[symbol] += 1
            if len(self.intervals[symbol]) < 7200:
                self.intervals[symbol].append(delta)
                if previous:
                    self.receive_intervals[symbol].append((monotonic_ns - previous[1]) / 1_000_000)
        if missing and len(self.gaps) < 100:
            self.gaps.append(
                {
                    "symbol": symbol,
                    "from_E": previous[0] if previous else None,
                    "to_E": event,
                    "estimated_missing_seconds": missing,
                }
            )
        self.seen[symbol].add(identity)
        # Older repetitions outside this bounded horizon are not guaranteed counted.
        self.seen[symbol] = {row for row in self.seen[symbol] if row[0] >= event - 120_000}
        if previous is None or event > previous[0]:
            self.latest[symbol] = (event, monotonic_ns)
        lag = received_ns / 1_000_000 - event
        self.min_lag = lag if self.min_lag is None else min(self.min_lag, lag)
        self.max_lag = lag if self.max_lag is None else max(self.max_lag, lag)
        record: dict[str, object] = {
            "kind": "index",
            "symbol": symbol,
            "i": index,
            "p": mark,
            "E": event,
            "received_utc": iso(received_ns // 1_000_000),
            "received_utc_ns": received_ns,
            "monotonic_ns": monotonic_ns,
            "event_to_receive_ms": lag,
            "event_interval_ms": delta,
            "receive_interval_ms": (monotonic_ns - previous[1]) / 1_000_000 if previous else None,
            "duplicate": duplicate,
            "out_of_order": delta is not None and delta < 0,
            "estimated_missing_seconds": missing,
        }
        self.samples[symbol] = record
        return record


def interval_summary(values: list[int] | list[float]) -> dict[str, float | int | None]:
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "min": ordered[0] if ordered else None,
        "median": median(ordered) if ordered else None,
        "p95": ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))] if ordered else None,
        "max": ordered[-1] if ordered else None,
    }


def network_counters() -> dict[str, int] | None:
    path = Path("/proc/net/dev")
    if not path.exists():
        return None
    received = sent = 0
    for line in path.read_text("ascii").splitlines()[2:]:
        interface, rest = line.split(":", 1)
        if interface.strip() == "lo":
            continue
        fields = rest.split()
        received += int(fields[0])
        sent += int(fields[8])
    return {"received_bytes": received, "sent_bytes": sent}


async def clock_probe(client: httpx.AsyncClient) -> dict[str, object]:
    left, mono = time.time_ns(), time.monotonic_ns()
    response = await client.get(SERVER_TIME)
    right, finished = time.time_ns(), time.monotonic_ns()
    response.raise_for_status()
    server = response.json()["serverTime"]
    if type(server) is not int:
        raise ValueError("Invalid server time")
    return {
        "kind": "clock",
        "serverTime": server,
        "sent_utc_ns": left,
        "received_utc_ns": right,
        "rtt_ms": (finished - mono) / 1_000_000,
        "offset_midpoint_ms": server - (left + right) / 2_000_000,
        "uncertainty_at_least_ms": (finished - mono) / 2_000_000,
        "local_wall_step_ms": (right - left - finished + mono) / 1_000_000,
        "assumption": "symmetric_network_delay_not_exact_index_pricing_time",
    }


async def run(
    output: Path,
    seconds: int,
    budget: int,
    signals: Path | None = None,
    signals_sha: str | None = None,
) -> dict[str, object]:
    if not 1 <= seconds <= 3600:
        raise ValueError("Finite observation must be 1..3600 seconds")
    store = Store(output, budget)
    tracker = Tracker()
    targets: list[tuple[str, str, int, str]] = []
    if signals:
        if signals.stat().st_size > 1024 * 1024:
            raise ValueError("Finite observer signal export is limited to 1 MiB")
        if signals_sha is None:
            raise ValueError("Signal checksum required")
        for row in load_signals(signals, signals_sha):
            if row.request is None or row.reason() not in ("eligible", "availability_unknown"):
                continue
            opening = (row.request // 1000 + 1) * 1000
            for name, at in (
                ("confirmed", row.confirmed),
                ("request", row.request),
                ("target_open", opening),
                ("target_expiry", opening + row.horizon * MINUTE),
            ):
                targets.append((row.identity, row.symbol, at, name))
                store.append(
                    {
                        "kind": "natural_signal_clock",
                        "identity": row.identity,
                        "symbol": row.symbol,
                        "field": name,
                        "target": at,
                        "available": row.available,
                        "available_basis": row.available_basis,
                        "request_basis": row.request_basis,
                    },
                    key=True,
                )
    begin = time.monotonic()
    started_utc_ms = time.time_ns() // 1_000_000
    cpu_before = resource.getrusage(resource.RUSAGE_SELF)
    net_before = network_counters()
    payload_bytes = 0
    deadline = begin + seconds
    errors: list[dict[str, object]] = []
    probes: list[dict[str, object]] = []
    connections = 0
    connection_timings: list[dict[str, object]] = []
    first_messages: dict[str, dict[str, object]] = {}
    observed_points: set[tuple[str, str]] = set()
    phase = "initial_clock"
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            for _ in range(3):
                probes.append(await clock_probe(client))
            while time.monotonic() < deadline:
                phase = "websocket"
                try:
                    connecting = time.monotonic()
                    async with connect(
                        STREAM,
                        open_timeout=8,
                        close_timeout=2,
                        max_size=8192,
                        max_queue=16,
                        proxy=None,
                    ) as websocket:
                        connected = time.monotonic()
                        connections += 1
                        connection_timings.append(
                            {
                                "number": connections,
                                "elapsed_seconds": connected - connecting,
                                "established_utc": iso(time.time_ns() // 1_000_000),
                            }
                        )
                        store.append(
                            {
                                "kind": "connected",
                                "number": connections,
                                "utc": iso(time.time_ns() // 1_000_000),
                            }
                        )
                        while (remaining := deadline - time.monotonic()) > 0:
                            try:
                                message = await asyncio.wait_for(
                                    websocket.recv(), timeout=min(5, remaining)
                                )
                            except TimeoutError:
                                tracker.counts["receive_timeouts"] += 1
                                continue
                            if not isinstance(message, str):
                                raise ValueError("Unexpected binary public stream")
                            payload_bytes += len(message.encode("utf-8"))
                            received_ns, monotonic_ns = time.time_ns(), time.monotonic_ns()
                            row = tracker.accept(message, received_ns, monotonic_ns)
                            first_messages.setdefault(
                                str(row["symbol"]),
                                {
                                    "connection_number": connections,
                                    "since_connect_attempt_seconds": monotonic_ns / 1e9
                                    - connecting,
                                    "since_connected_seconds": monotonic_ns / 1e9 - connected,
                                    "since_observation_start_seconds": monotonic_ns / 1e9 - begin,
                                    "received_utc_ns": received_ns,
                                    "monotonic_ns": monotonic_ns,
                                },
                            )
                            store.append(row)
                            for identity, symbol, target, name in targets:
                                if (
                                    row["symbol"] == symbol
                                    and isinstance(row["E"], int)
                                    and target >= started_utc_ms
                                    and target <= row["E"] <= target + 5_000
                                    and (identity, name) not in observed_points
                                ):
                                    store.append(
                                        {
                                            **row,
                                            "natural_signal_id": identity,
                                            "target_kind": name,
                                            "target_ms": target,
                                            "meaning": "event_after_target_not_exact_price",
                                        },
                                        key=True,
                                    )
                                    observed_points.add((identity, name))
                    break
                except ConnectionClosed as exc:
                    event: dict[str, object] = {
                        "kind": "disconnect",
                        "utc": iso(time.time_ns() // 1_000_000),
                        "error": str(exc),
                    }
                    errors.append(event)
                    store.append(event)
                    if connections >= 3:
                        break
                    await asyncio.sleep(min(1.0, max(0, deadline - time.monotonic())))
            phase = "final_clock"
            for _ in range(3):
                probes.append(await clock_probe(client))
    except Exception as exc:
        errors.append(
            {
                "type": type(exc).__name__,
                "error": str(exc),
                "phase": phase,
                "endpoint": STREAM if phase == "websocket" else SERVER_TIME,
                "utc": iso(time.time_ns() // 1_000_000),
                "action": "stopped_no_access_workaround",
            }
        )
    elapsed = time.monotonic() - begin
    cpu_after = resource.getrusage(resource.RUSAGE_SELF)
    net_after = network_counters()
    traffic = (
        {key: net_after[key] - net_before[key] for key in net_before}
        if net_before is not None and net_after is not None
        else None
    )
    user_cpu = cpu_after.ru_utime - cpu_before.ru_utime
    system_cpu = cpu_after.ru_stime - cpu_before.ru_stime
    result: dict[str, object] = {
        "observation_status": "received_both_symbols"
        if all(tracker.counts[f"{symbol}/messages"] for symbol in ("BTCUSDT", "ETHUSDT"))
        else "incomplete_or_no_market_messages",
        "started_utc": iso(started_utc_ms),
        "ended_utc": iso(time.time_ns() // 1_000_000),
        "seconds": elapsed,
        "requested_seconds": seconds,
        "stream_endpoint": STREAM,
        "connections": connections,
        "connection_timings": connection_timings,
        "first_message_timings_by_symbol": first_messages,
        "last_public_samples": tracker.samples,
        "event_interval_ms_by_symbol": {
            s: interval_summary(v) for s, v in tracker.intervals.items()
        },
        "receive_interval_ms_by_symbol": {
            s: interval_summary(v) for s, v in tracker.receive_intervals.items()
        },
        "interval_sample_cap_per_symbol": 7200,
        "counts": dict(tracker.counts),
        "errors": errors,
        "clock_probes": probes,
        "event_receive_lag_ms": [tracker.min_lag, tracker.max_lag],
        "mean_event_interval_ms": {
            s: tracker.interval_sum[s] / n for s, n in tracker.interval_n.items()
        },
        "gaps_first_100": tracker.gaps,
        "duplicate_detection_window_seconds": 120,
        "storage": {
            "budget_bytes": budget,
            "raw_bytes": store.total,
            "key_bytes": store.key_bytes,
            "removed_owned_fragments": store.deleted_files,
            "removed_bytes": store.deleted_bytes,
            "first_deletion_utc": store.first_deleted_utc,
        },
        "natural_signal_targets": len(targets),
        "matched_observation_targets": len(observed_points),
        "targets_before_observation": sum(target < started_utc_ms for _, _, target, _ in targets),
        "static_snapshot_only": True,
        "new_signals_after_start_captured": False,
        "resources": {
            "user_cpu_seconds": user_cpu,
            "system_cpu_seconds": system_cpu,
            "one_core_average_percent": (user_cpu + system_cpu) / elapsed * 100,
            "peak_rss_bytes": cpu_after.ru_maxrss * (1 if sys.platform == "darwin" else 1024),
            "network_namespace_delta": traffic,
            "network_scope": (
                "all non-loopback interfaces in process network namespace; includes TLS/DNS/HTTP"
            ),
            "websocket_decoded_payload_bytes": payload_bytes,
        },
        "grade": "unverified_second_level_index_timing",
        "limitations": [
            "E is message event time, not verified index pricing time",
            "missing seconds estimated without provider sequence numbers",
            "clock offset assumes symmetric delay",
            "no real platform orders",
        ],
    }
    write_json(output / "summary.json", result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Finite public index observer; never schedules a service"
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--budget-mib", type=int, default=16)
    parser.add_argument("--signals", type=Path)
    parser.add_argument("--signals-sha")
    args = parser.parse_args()
    result = asyncio.run(
        run(
            args.output, args.seconds, args.budget_mib * 1024 * 1024, args.signals, args.signals_sha
        )
    )
    print(json.dumps(result, ensure_ascii=False))
    if result["observation_status"] != "received_both_symbols":
        raise SystemExit(2)


if __name__ == "__main__":
    main()

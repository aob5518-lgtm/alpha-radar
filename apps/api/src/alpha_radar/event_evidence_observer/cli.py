from __future__ import annotations

import argparse
import asyncio
import json
import os
import resource
import signal
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .observer import Observer
from .prices import Prices
from .protocol import MIB, NS, TIME_URL, VERSION, WS_URL, Clock, Stamp, timestamp
from .source import Source
from .storage import StorageFull, Store

PUBLIC_STOP_CODES = frozenset({403, 418, 429, 451})
PRICE_GAP_LIMIT_NS = 5 * NS
SCAN_GAP_LIMIT_NS = 5 * NS


class PublicAccessStopped(PermissionError):
    def __init__(self, transport: str, status: int) -> None:
        super().__init__("public_endpoint_restricted_or_rate_limited")
        self.transport, self.status = transport, status


@dataclass
class PublicAccess:
    restriction: PublicAccessStopped | None = None

    def check(self, transport: str, status: int) -> None:
        if self.restriction is None and status in PUBLIC_STOP_CODES:
            self.restriction = PublicAccessStopped(transport, status)
        self.require_open()

    def require_open(self) -> None:
        if self.restriction is not None:
            raise self.restriction from None


@dataclass
class Run:
    duration: int
    started: Stamp | None = None
    ended: Stamp | None = None
    scan_count: int = 0
    scan_failures: int = 0
    first_scan: Stamp | None = None
    last_scan: Stamp | None = None
    max_scan_gap_ns: int = 0
    newly_observed_source_ids: int = 0
    research_requests: int = 0
    opening_probes: int = 0
    closing_probes: int = 0

    def complete_scan(self, completed: Stamp) -> None:
        if self.last_scan is not None:
            self.max_scan_gap_ns = max(
                self.max_scan_gap_ns, completed.mono_ns - self.last_scan.mono_ns
            )
        self.first_scan = self.first_scan or completed
        self.last_scan = completed
        self.scan_count += 1

    def report(
        self,
        clock: Clock,
        prices: Prices | None,
        reason: str,
        restriction: dict[str, Any] | None,
    ) -> dict[str, Any]:
        started, ended = self.started, self.ended
        elapsed = ended.mono_ns - started.mono_ns if started and ended else 0
        duration_met = elapsed >= self.duration * NS
        price_summary = prices.summary() if prices else None
        received: list[str] = []
        covered: list[str] = []
        for symbol in ("BTCUSDT", "ETHUSDT"):
            if price_summary and price_summary["counts"][symbol]:
                received.append(symbol)
            if prices and started and ended:
                first = prices.first_forward.get(symbol)
                last = prices.last_forward.get(symbol)
                if (
                    first is not None
                    and last is not None
                    and first < last
                    and max(
                        first - started.mono_ns,
                        ended.mono_ns - last,
                        prices.max_forward_gap[symbol],
                    )
                    <= PRICE_GAP_LIMIT_NS
                ):
                    covered.append(symbol)
        price_status = (
            "both_symbols_covered"
            if len(covered) == 2
            else "partial_coverage"
            if received
            else "no_messages"
        )
        database_status = (
            "failed" if self.scan_failures else "scanned" if self.scan_count else "no_scan"
        )
        database_coverage = (
            database_status == "scanned"
            and started is not None
            and ended is not None
            and self.first_scan is not None
            and self.last_scan is not None
            and max(
                self.first_scan.mono_ns - started.mono_ns,
                ended.mono_ns - self.last_scan.mono_ns,
                self.max_scan_gap_ns,
            )
            <= SCAN_GAP_LIMIT_NS
        )
        time_evidence = bool(clock.healthy and self.opening_probes and self.closing_probes)
        return {
            "type": "session_stopped",
            "protocol": VERSION,
            "termination": reason,
            "planned_seconds": self.duration,
            "collection_started": started.record() if started else None,
            "collection_ended": ended.record() if ended else None,
            "actual_duration_ns": elapsed,
            "duration_met": duration_met,
            "price_status": price_status,
            "symbols_with_messages": received,
            "symbols_with_coverage": covered,
            "receipt_gap_limit_ns": PRICE_GAP_LIMIT_NS,
            "prices": price_summary,
            "database_status": database_status,
            "completed_scans": self.scan_count,
            "scan_failures": self.scan_failures,
            "first_completed_scan": self.first_scan.record() if self.first_scan else None,
            "last_completed_scan": self.last_scan.record() if self.last_scan else None,
            "max_completed_scan_gap_ns": self.max_scan_gap_ns,
            "database_coverage_ok": database_coverage,
            "scan_gap_limit_ns": SCAN_GAP_LIMIT_NS,
            "newly_observed_source_ids": self.newly_observed_source_ids,
            "research_requests": self.research_requests,
            "clock_healthy": clock.healthy,
            "opening_ok_probes": self.opening_probes,
            "closing_ok_probes": self.closing_probes,
            "time_evidence_present": time_evidence,
            "public_restriction": restriction,
            "run_checks_passed": (
                reason == "normal_bounded_stop"
                and duration_met
                and price_status == "both_symbols_covered"
                and database_coverage
                and time_evidence
            ),
        }


def resource_gate(root: Path = Path("/sys/fs/cgroup")) -> dict[str, Any]:
    memory = (root / "memory.max").read_text().strip()
    cpu = (root / "cpu.max").read_text().split()
    pids = (root / "pids.max").read_text().strip()
    if memory == "max" or int(memory) > 256 * MIB:
        raise ValueError("memory_hard_limit_256MiB_required")
    if cpu[0] == "max" or int(cpu[0]) / int(cpu[1]) > 0.25:
        raise ValueError("cpu_hard_limit_quarter_core_required")
    if pids == "max" or int(pids) > 64:
        raise ValueError("pids_limit_64_required")
    return {"memory_max": memory, "cpu_max": cpu, "pids_max": pids}


class RetryBudget:
    def __init__(self) -> None:
        self.attempts: deque[int] = deque(maxlen=6)

    def delay(self, now: int) -> int:
        while self.attempts and now - self.attempts[0] >= 600 * NS:
            self.attempts.popleft()
        if len(self.attempts) == 6:
            raise RuntimeError("reconnect_budget_exhausted")
        self.attempts.append(now)
        return (1, 2, 4, 8, 16, 30)[len(self.attempts) - 1]


async def probe(
    client: httpx.AsyncClient, store: Store, clock: Clock, access: PublicAccess
) -> bool:
    access.require_open()
    started = clock.read()
    try:
        response = await client.get(TIME_URL)
        access.check("rest_time", response.status_code)
        response.raise_for_status()
        remote = int(response.json()["serverTime"]) * 1_000_000
        done = clock.read()
        rtt = done.mono_ns - started.mono_ns
        store.append(
            "audit",
            {
                "type": "time_probe",
                "started": started.record(),
                "completed": done.record(),
                "server_ns": remote,
                "rtt_ns": rtt,
                "midpoint_offset_ns": remote - (started.utc_ns + done.utc_ns) // 2,
                "minimum_uncertainty_ns": rtt // 2,
                "symmetric_network_assumed": True,
            },
        )
        return True
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        store.append(
            "audit",
            {
                "type": "time_probe_failed",
                "error_class": type(exc).__name__,
                "clock": clock.read().record(),
            },
        )
        return False


async def websocket(prices: Prices, stop: float, access: PublicAccess) -> None:
    budget = RetryBudget()
    loop = asyncio.get_running_loop()
    while loop.time() < stop:
        access.require_open()
        started = prices.clock.read()
        connection = str(uuid4())
        try:
            async with connect(
                WS_URL, proxy=None, open_timeout=8, close_timeout=2, max_size=8192, max_queue=16
            ) as ws:
                prices.store.append(
                    "audit",
                    {
                        "type": "websocket_connected",
                        "connection": connection,
                        "started": started.record(),
                        "completed": prices.clock.read().record(),
                    },
                )
                first = True
                while loop.time() < stop:
                    async with asyncio.timeout(min(5, max(0.01, stop - loop.time()))):
                        payload = await ws.recv()
                    received = prices.clock.read()
                    if first:
                        prices.store.append(
                            "audit",
                            {
                                "type": "websocket_first_message",
                                "connection": connection,
                                "clock": received.record(),
                            },
                        )
                        first = False
                    prices.consume(
                        payload.decode() if isinstance(payload, bytes) else payload,
                        connection,
                        received,
                    )
        except InvalidStatus as exc:
            status = exc.response.status_code
            access.check("websocket", status)
            prices.store.append("audit", {"type": "websocket_http_failure", "status": status})
            prices.interrupt("websocket_handshake")
        except ConnectionClosed:
            prices.interrupt("connection_closed")
        except (OSError, TimeoutError) as exc:
            prices.interrupt(type(exc).__name__)
        if loop.time() < stop:
            delay = budget.delay(prices.clock.read().mono_ns)
            prices.store.append("audit", {"type": "websocket_retry", "delay_seconds": delay})
            await asyncio.sleep(min(delay, max(0, stop - loop.time())))


async def database(
    source: Source, observer: Observer, prices: Prices, stop: float, run: Run
) -> None:
    from sqlalchemy.exc import DBAPIError

    loop = asyncio.get_running_loop()
    budget = RetryBudget()
    connected = True  # observe has already connected and verified the reader.
    while loop.time() < stop:
        started = loop.time()
        try:
            if not connected:
                observer.store.append(
                    "audit", {"type": "readonly_permissions", **await source.connect()}
                )
                connected = True
            previous_upper = observer.last_upper
            await observer.scan(source)
            if observer.last_upper != previous_upper:
                run.complete_scan(observer.clock.read())
        except (DBAPIError, OSError, TimeoutError) as exc:
            run.scan_failures += 1
            observer.store.append(
                "audit",
                {
                    "type": "database_gap",
                    "error_class": type(exc).__name__,
                    "clock": observer.clock.read().record(),
                },
            )
            await source.close()
            connected = False
            delay = budget.delay(observer.clock.read().mono_ns)
            await asyncio.sleep(min(delay, max(0, stop - loop.time())))
        except (ValueError, PermissionError):
            run.scan_failures += 1
            raise
        prices.finish(observer.clock.read().utc_ns)
        await asyncio.sleep(max(0, min(2 - (loop.time() - started), stop - loop.time())))


async def observe(
    root: Path, dsn_file: Path, start: int, end: int, duration: int
) -> dict[str, Any]:
    limits = resource_gate()
    if dsn_file.is_symlink() or dsn_file.stat().st_mode & 0o077:
        raise ValueError("dsn_file_must_be_private_regular_file")
    clock = Clock()
    store = Store(root)
    source: Source | None = None
    prices: Prices | None = None
    run = Run(duration)
    access = PublicAccess()
    preexisting_signals = len(store.entries)
    reason = "early_error"
    error_class = None
    restriction = None
    tasks: list[asyncio.Task[None | bool]] = []
    loop = asyncio.get_running_loop()
    interrupted = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, interrupted.set)
    try:
        source = Source(dsn_file.read_text().strip(), clock)
        # Authenticate and verify privileges BEFORE making any public connection or request.
        try:
            permissions = await source.connect()
        except Exception:
            run.scan_failures += 1
            raise
        store.append("audit", {"type": "readonly_permissions", **permissions})
        prices = Prices(store, clock)
        prices.interrupt("startup_public_connection_not_established")

        def register_request(decision: dict[str, Any]) -> None:
            run.research_requests += 1  # The decision has already been fsynced.
            prices.add(decision)

        observer = Observer(store, clock, start, end, register_request)
        store.append("audit", {"type": "resource_limits", **limits, "duration_seconds": duration})
        async with httpx.AsyncClient(timeout=4, trust_env=False, follow_redirects=False) as client:
            for _ in range(3):
                if interrupted.is_set():
                    break
                run.opening_probes += await probe(client, store, clock, access)

            if not interrupted.is_set():
                run.started = clock.read()
                stop = loop.time() + duration
                tasks = [
                    asyncio.create_task(websocket(prices, stop, access)),
                    asyncio.create_task(database(source, observer, prices, stop, run)),
                    asyncio.create_task(periodic_probes(client, prices, stop, access)),
                    asyncio.create_task(interrupted.wait()),
                ]
                # Join cancelled tasks before any closing probe. A simultaneous
                # restriction still wins even when the bounded timer also expires.
                await asyncio.wait(
                    tasks,
                    timeout=max(0, stop - loop.time()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                run.ended = clock.read()
                deadline_met = loop.time() >= stop
                for task in tasks:
                    if not task.done():
                        task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for result in results:
                    if isinstance(result, PublicAccessStopped):
                        raise result
                for result in results:
                    if isinstance(result, BaseException) and not isinstance(
                        result, asyncio.CancelledError
                    ):
                        raise result
                reason = (
                    "interrupted_by_signal"
                    if interrupted.is_set()
                    else "normal_bounded_stop"
                    if deadline_met
                    else "early_task_exit"
                )
            else:
                reason = "interrupted_by_signal"

            if reason == "normal_bounded_stop":
                prices.interrupt(reason)
                for _ in range(3):
                    if interrupted.is_set():
                        reason = "interrupted_by_signal"
                        break
                    run.closing_probes += await probe(client, store, clock, access)
                prices.finish(clock.read().utc_ns)
    except PublicAccessStopped as exc:
        reason = "public_endpoint_restricted_or_rate_limited"
        restriction = {
            "transport": exc.transport,
            "http_status": exc.status,
            "coverage_gap_from": clock.read().record(),
        }
    except Exception as exc:
        reason = "early_error"
        error_class = type(exc).__name__
    except BaseException as exc:
        store.emergency(type(exc).__name__)
        raise
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            if source is not None:
                await source.close()
        except Exception as exc:
            if reason != "public_endpoint_restricted_or_rate_limited":
                reason = "early_error"
                error_class = type(exc).__name__
        finally:
            for signum in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(signum)
        try:
            if run.started and run.ended is None:
                run.ended = clock.read()
            run.newly_observed_source_ids = len(store.entries) - preexisting_signals
            stopped_at = clock.read()
            report = run.report(clock, prices, reason, restriction)
            report.update(clock=stopped_at.record(), error_class=error_class)
            if reason != "normal_bounded_stop":
                report["incomplete_coverage_from"] = (
                    run.ended.record() if run.ended else report["clock"]
                )
            try:
                report["disk_bytes"] = store.total()
                store.append("audit", report)
            except (OSError, StorageFull):
                report["run_checks_passed"] = False
                report["audit_write_failed"] = True
                try:
                    store.emergency("session_summary_write_failed", report)
                except (OSError, StorageFull):
                    # The same restriction and gap still appear in the CLI report.
                    report["emergency_write_failed"] = True
        finally:
            store.close()
    return report


async def periodic_probes(
    client: httpx.AsyncClient, prices: Prices, stop: float, access: PublicAccess
) -> None:
    loop = asyncio.get_running_loop()
    while loop.time() < stop:
        await asyncio.sleep(600)
        if loop.time() >= stop:
            return
        await probe(client, prices.store, prices.clock, access)
        usage = resource.getrusage(resource.RUSAGE_SELF)
        prices.store.append(
            "audit",
            {
                **prices.summary(),
                "type": "resources",
                "clock": prices.clock.read().record(),
                "user_cpu_seconds": usage.ru_utime,
                "system_cpu_seconds": usage.ru_stime,
                "linux_peak_rss_kib": usage.ru_maxrss,
                "disk_bytes": prices.store.total(),
            },
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="独立只读研究证据观测；运行须另行授权")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("observe")
    run.add_argument("--directory", type=Path, required=True)
    run.add_argument("--dsn-file", type=Path, required=True)
    run.add_argument("--start", required=True)
    run.add_argument("--end", required=True)
    run.add_argument("--duration-seconds", type=int, required=True)
    convert = commands.add_parser("export")
    convert.add_argument("--directory", type=Path, required=True)
    convert.add_argument("--output", type=Path, required=True)
    archive = commands.add_parser("seal", help="在观察器停止后封存研究证据")
    archive.add_argument("--directory", type=Path, required=True)
    archive.add_argument("--archive-directory", type=Path, required=True)
    archive.add_argument("--budget-mib", type=int, default=4096)
    validate = commands.add_parser("verify-archive", help="离线核对封存文件和接续记录")
    validate.add_argument("--archive-directory", type=Path, required=True)
    validate.add_argument("--expected-head")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.command == "seal":
            from .retention import seal

            if not 1 <= args.budget_mib <= 16_384:
                raise ValueError("archive_budget_out_of_range")
            store = Store(args.directory, archive_recovery=True)
            try:
                manifest = seal(store, args.archive_directory, args.budget_mib * MIB)
            finally:
                store.close()
            print(
                json.dumps(
                    {
                        "segment": manifest["segment"] if manifest else None,
                        "manifest_sha256": manifest["manifest_sha256"] if manifest else None,
                        "archive_allocated_bytes": manifest["archive_allocated_bytes"]
                        if manifest
                        else None,
                        "archive_budget_bytes": args.budget_mib * MIB,
                        "capacity_review_required": manifest["capacity_review_required"]
                        if manifest
                        else None,
                    }
                )
            )
        elif args.command == "verify-archive":
            from .retention import verify

            print(json.dumps(verify(args.archive_directory, args.expected_head)))
        elif args.command == "export":
            from .adapter import export

            store = Store(args.directory)
            try:
                export(store, args.output)
            finally:
                store.close()
        else:
            start, end = timestamp(args.start), timestamp(args.end)
            if not 1 <= args.duration_seconds <= 3600:
                raise ValueError("initial_acceptance_runs_limited_to_3600_seconds")
            report = asyncio.run(
                observe(args.directory, args.dsn_file, start, end, args.duration_seconds)
            )
            print(json.dumps(report))
            if not report["run_checks_passed"]:
                raise SystemExit(1)
    except Exception as exc:
        # Never print DB URLs or driver exceptions, which can contain credentials.
        print(
            json.dumps(
                {"protocol": VERSION, "status": "stopped", "error_class": type(exc).__name__}
            )
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()

from __future__ import annotations

import argparse
import asyncio
import json
import os
import resource
import signal
from collections import deque
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from .observer import Observer
from .prices import Prices
from .protocol import MIB, NS, TIME_URL, VERSION, WS_URL, Clock, timestamp
from .source import Source
from .storage import Store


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


async def probe(client: httpx.AsyncClient, store: Store, clock: Clock) -> None:
    started = clock.read()
    try:
        response = await client.get(TIME_URL)
        if response.status_code in (403, 451):
            raise PermissionError("public_endpoint_access_restricted")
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
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        store.append(
            "audit",
            {
                "type": "time_probe_failed",
                "error_class": type(exc).__name__,
                "clock": clock.read().record(),
            },
        )


async def websocket(prices: Prices, stop: float) -> None:
    budget = RetryBudget()
    loop = asyncio.get_running_loop()
    while loop.time() < stop:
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
            prices.store.append("audit", {"type": "websocket_http_failure", "status": status})
            if status in (403, 451, 429, 418):
                raise PermissionError("public_endpoint_restricted_or_rate_limited") from None
            prices.interrupt("websocket_handshake")
        except (OSError, TimeoutError) as exc:
            prices.interrupt(type(exc).__name__)
        except Exception as exc:
            from websockets.exceptions import ConnectionClosed

            if not isinstance(exc, ConnectionClosed):
                raise
            prices.interrupt("connection_closed")
        if loop.time() < stop:
            delay = budget.delay(prices.clock.read().mono_ns)
            prices.store.append("audit", {"type": "websocket_retry", "delay_seconds": delay})
            await asyncio.sleep(min(delay, max(0, stop - loop.time())))


async def database(source: Source, observer: Observer, prices: Prices, stop: float) -> None:
    from sqlalchemy.exc import DBAPIError

    loop = asyncio.get_running_loop()
    budget = RetryBudget()
    connected = False
    while loop.time() < stop:
        started = loop.time()
        try:
            if not connected:
                observer.store.append(
                    "audit", {"type": "readonly_permissions", **await source.connect()}
                )
                connected = True
            await observer.scan(source)
            prices.finish(observer.clock.read().utc_ns)
        except (DBAPIError, OSError, TimeoutError) as exc:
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
        await asyncio.sleep(max(0, min(2 - (loop.time() - started), stop - loop.time())))


async def observe(root: Path, dsn_file: Path, start: int, end: int, duration: int) -> None:
    limits = resource_gate()
    if dsn_file.is_symlink() or dsn_file.stat().st_mode & 0o077:
        raise ValueError("dsn_file_must_be_private_regular_file")
    clock = Clock()
    store = Store(root)
    source: Source | None = None
    tasks: list[asyncio.Task[None]] = []
    loop = asyncio.get_running_loop()
    interrupted = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, interrupted.set)
    try:
        source = Source(dsn_file.read_text().strip(), clock)
        # Authenticate and verify privileges BEFORE making any public connection or request.
        store.append("audit", {"type": "readonly_permissions", **await source.connect()})
        prices = Prices(store, clock)
        prices.interrupt("startup_public_connection_not_established")
        observer = Observer(store, clock, start, end, prices.add)
        stop = asyncio.get_running_loop().time() + duration
        store.append("audit", {"type": "resource_limits", **limits, "duration_seconds": duration})
        async with httpx.AsyncClient(timeout=4, trust_env=False, follow_redirects=False) as client:
            for _ in range(3):
                await probe(client, store, clock)

            async def periodic() -> None:
                while True:
                    await asyncio.sleep(600)
                    await probe(client, store, clock)
                    usage = resource.getrusage(resource.RUSAGE_SELF)
                    store.append(
                        "audit",
                        {
                            "type": "resources",
                            "clock": clock.read().record(),
                            "user_cpu_seconds": usage.ru_utime,
                            "system_cpu_seconds": usage.ru_stime,
                            "linux_peak_rss_kib": usage.ru_maxrss,
                            "disk_bytes": store.total(),
                            **prices.summary(),
                        },
                    )

            async def wait_for_stop() -> None:
                await interrupted.wait()

            tasks = [
                asyncio.create_task(websocket(prices, stop)),
                asyncio.create_task(database(source, observer, prices, stop)),
                asyncio.create_task(periodic()),
                asyncio.create_task(wait_for_stop()),
            ]
            done, _ = await asyncio.wait(
                tasks,
                timeout=max(0, stop - asyncio.get_running_loop().time()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                task.result()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            prices.interrupt("normal_bounded_stop")
            for _ in range(3):
                await probe(client, store, clock)
            prices.finish(clock.read().utc_ns)
            store.append(
                "audit",
                {
                    "type": "session_stopped",
                    "clock": clock.read().record(),
                    "prices": prices.summary(),
                    "disk_bytes": store.total(),
                },
            )
    except BaseException as exc:
        store.emergency(type(exc).__name__)
        raise
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if source is not None:
            await source.close()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(signum)
        store.close()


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
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.command == "export":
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
            asyncio.run(observe(args.directory, args.dsn_file, start, end, args.duration_seconds))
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

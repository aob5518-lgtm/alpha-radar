"""Finite synthetic local measurement; no database, socket, model or production access."""

from __future__ import annotations

import argparse
import json
import platform
import resource
import tempfile
import time
from pathlib import Path

from . import cli  # Include the real runtime imports in RSS measurement.
from .integration_verify import AT, TestClock, fixture
from .observer import Observer
from .prices import Prices
from .protocol import NS, VERSION, sha
from .storage import Store


def run(seconds: int) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="observer-resource-") as directory:
        store, clock = Store(Path(directory).resolve()), TestClock()
        observer = Observer(store, clock, AT, AT + 86400 * NS)
        backfill_start = time.perf_counter()
        for i in range(1, 5001):
            row = fixture(i, AT - 3600 * NS)
            stamp = clock.read().record()
            observer.ingest(row, stamp, stamp)
        backfill_seconds = time.perf_counter() - backfill_start
        prices = Prices(store, clock)
        observer.on_request = prices.add
        started = time.perf_counter()
        cpu_start = time.process_time()
        for second in range(seconds):
            clock.at = AT + (10 + second) * NS
            if second % 5 == 0:
                row = fixture(5001 + second, clock.at)
                stamp = clock.read().record()
                observer.ingest(row, stamp, stamp)
            for symbol in ("BTCUSDT", "ETHUSDT"):
                prices.consume(
                    json.dumps(
                        {
                            "stream": symbol.lower() + "@markPrice@1s",
                            "data": {
                                "e": "markPriceUpdate",
                                "s": symbol,
                                "E": clock.at // 1_000_000,
                                "i": "100.01",
                                "p": "100.02",
                            },
                        }
                    ),
                    "synthetic",
                )
            time.sleep(max(0, started + second + 1 - time.perf_counter()))
        elapsed = time.perf_counter() - started
        cpu = time.process_time() - cpu_start
        usage = resource.getrusage(resource.RUSAGE_SELF)
        journals = dict(store.sizes)
        total = store.total()
        result: dict[str, object] = {
            "protocol": VERSION,
            "synthetic_only": True,
            "platform": platform.platform(),
            "duration_seconds": elapsed,
            "cpu_seconds": cpu,
            "single_core_cpu_percent": cpu / elapsed * 100,
            "peak_rss_bytes": usage.ru_maxrss * (1 if platform.system() == "Darwin" else 1024),
            "backfill_records": 5000,
            "backfill_seconds": backfill_seconds,
            "messages": dict(prices.counts),
            "disk_bytes": total,
            "journal_bytes": journals,
            "index_entries": len(store.entries),
            "pending_targets": len(prices.targets),
            "public_network_bytes": 0,
            "production_queries": 0,
            "cgroup_enforced": False,
            "not_production_resource_acceptance": True,
            "source_query_p95": None,
            "limits": (
                "Synthetic 60s pacing excludes DB/network/real payload costs; no long-run claim"
            ),
            "runtime_imported": cli.__name__,
            "synthetic_input_sha256": sha(fixture(1, AT - 3600 * NS)),
        }
        store.close()
        return result


def main() -> None:
    parser = argparse.ArgumentParser(description="仅合成有限资源测量，无生产或网络访问")
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 60:
        raise ValueError("finite_synthetic_measurement_required")
    result = run(args.seconds)
    with args.output.open("x", encoding="utf-8") as file:
        file.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()

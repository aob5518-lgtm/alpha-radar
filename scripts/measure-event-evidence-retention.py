"""本地合成封存测量。仅写独立临时目录。"""

import argparse
import hashlib
import json
import resource
import sys
import tempfile
import time
from pathlib import Path

from alpha_radar.event_evidence_observer.integration_verify import AT, TestClock
from alpha_radar.event_evidence_observer.observer import Observer
from alpha_radar.event_evidence_observer.protocol import NS
from alpha_radar.event_evidence_observer.retention import seal, verify
from alpha_radar.event_evidence_observer.storage import Store


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scans", type=int, choices=(1800, 10800), default=10800)
    scans = parser.parse_args().scans
    with tempfile.TemporaryDirectory(prefix="observer-retention-measure-") as temporary:
        root = Path(temporary).resolve()
        store = Store(root / "live")
        clock = TestClock()
        Observer(store, clock, AT, AT + 86400 * NS)
        try:
            for index in range(scans):
                clock.at = AT + (10 + 2 * index) * NS
                store.append(
                    "audit",
                    {
                        "type": "scan_complete",
                        "full": index == 0,
                        "lower": clock.at - 600 * NS,
                        "upper": clock.at,
                        "started": clock.read().record(),
                        "completed": clock.read().record(),
                        "rows": index % 3,
                        "new_requests": 0,
                        "groups": {"synthetic_batch": index % 3} if index % 3 else {},
                        "population_sha256": hashlib.sha256(str(index).encode()).hexdigest(),
                        "snapshot": [
                            f"2040-01-01 00:00:{index % 60:02d}+00",
                            f"{index}:{index + 1}:",
                        ],
                        "max_query_ns": 230000 + index,
                        "query_ns": [230000 + index],
                        "local_ids": index % 3,
                    },
                )
            wall, cpu = time.perf_counter(), time.process_time()
            segment = seal(store, root / "archive")
            seal_wall, seal_cpu = time.perf_counter() - wall, time.process_time() - cpu
            assert segment is not None
            wall = time.perf_counter()
            checked = verify(root / "archive")
            verification_seconds = time.perf_counter() - wall
            members = list(segment["files"].values())
            raw = sum(item["bytes"] for item in members)
            gzip_bytes = sum(item["gzip_bytes"] for item in members)
            print(
                json.dumps(
                    {
                        "synthetic_scans": scans,
                        "span_seconds": (segment["end_utc_ns"] - segment["first_utc_ns"]) / NS,
                        "original_audit_bytes": raw,
                        "gzip_bytes": gzip_bytes,
                        "size_ratio": gzip_bytes / raw,
                        "allocated_archive_bytes": checked["allocated_bytes"],
                        "seal_wall_seconds": seal_wall,
                        "seal_cpu_seconds": seal_cpu,
                        "verify_wall_seconds": verification_seconds,
                        "peak_rss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                        "peak_rss_unit": "bytes" if sys.platform == "darwin" else "KiB",
                    },
                    ensure_ascii=False,
                )
            )
        finally:
            store.close()


if __name__ == "__main__":
    main()

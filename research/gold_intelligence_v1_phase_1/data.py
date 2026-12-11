"""Streaming, immutable-source audit and normalized offline research data."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import sys
import zipfile
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gold_intelligence_v1"))
from audit import ARCHIVE, Fetcher, timestamp  # noqa: E402

ROOT = Path(__file__).parent
START = timestamp("2025-12-11T08:05:00Z")
AUDIT_START = timestamp("2026-01-01T00:00:00Z")
END = timestamp("2026-12-05T00:00:00Z")
KINDS = ("klines", "indexPriceKlines", "markPriceKlines", "premiumIndexKlines")
HEADER = [
    "open_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "close_time",
    "quote_volume",
    "count",
    "taker_buy_volume",
    "taker_buy_quote_volume",
    "ignore",
]


def digest(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def rows(fetch: Fetcher, key: str) -> Iterator[list[str]]:
    body = fetch.get(ARCHIVE + key)
    checksum = fetch.get(ARCHIVE + key + ".CHECKSUM").decode().split()[0]
    if hashlib.sha256(body).hexdigest() != checksum:
        raise ValueError("Official SHA256 mismatch: " + key)
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        if len(archive.infolist()) != 1 or archive.infolist()[0].file_size > 100_000_000:
            raise ValueError("Unexpected archive shape/expanded limit")
        with archive.open(archive.namelist()[0]) as f:
            reader = csv.reader(io.TextIOWrapper(f, encoding="utf-8-sig"))
            first = next(reader, list[str]())
            if first and first[0].isdigit():
                yield first
            yield from reader


def validate(row: list[str], kind: str, step: int = 60000) -> str | None:
    if len(row) != 12 or any(v == "" for v in row):
        return "field_count_or_empty"
    try:
        t, end = timestamp(row[0]), timestamp(row[6])
        values = [float(v) for v in row]
        if any(not math.isfinite(v) for v in values):
            return "nonfinite"
        if t % step or end != t + step - 1:
            return "absolute_grid_or_close_time"
        o, h, lo, c = values[1:5]
        if not lo <= min(o, c) <= max(o, c) <= h:
            return "ohlc"
        if kind != "premiumIndexKlines" and lo <= 0:
            return "price_nonpositive"
        if kind == "klines":
            v, q, n, tb, tq = values[5], values[7], values[8], values[9], values[10]
            if min(v, q, n, tb, tq) < 0 or n != int(n) or tb > v or tq > q:
                return "volume_or_trade_count"
            if (v == 0) != (n == 0) or (v == 0) != (q == 0):
                return "zero_volume_count_mismatch"
    except (ValueError, OverflowError):
        return "parse"
    return None


def ranges(slots: list[int], step: int = 60000) -> list[list[int]]:
    result: list[list[int]] = []
    for t in slots:
        if result and t == result[-1][1]:
            result[-1][1] += step
        else:
            result.append([t, t + step])
    return result


def keys_for(kind: str) -> list[str]:
    interval = "/1m" if kind in KINDS else ""
    dates = ["2025-12"] + [f"2026-{m:02}" for m in range(1, 12)]
    stem = "1m" if kind in KINDS else kind
    keys = [
        f"data/futures/um/monthly/{kind}/XAUUSDT{interval}/XAUUSDT-{stem}-{d}.zip" for d in dates
    ]
    if kind in KINDS:
        keys += [
            f"data/futures/um/daily/{kind}/XAUUSDT/1m/XAUUSDT-1m-2026-12-{d:02}.zip"
            for d in range(1, 5)
        ]
        # Deliberate overlaps independently verify monthly-vs-daily identity/deduplication.
        keys += [
            f"data/futures/um/daily/{kind}/XAUUSDT/1m/XAUUSDT-1m-{d}.zip"
            for d in ("2026-01-05", "2026-06-29", "2026-11-30")
        ]
    return keys


def audit_kind(fetch: Fetcher, kind: str, out: Path) -> dict[str, object]:
    n = (END - START) // 60000
    seen, fingerprints = bytearray(n), bytearray(n * 16)
    counts: Counter[str] = Counter()
    issues: list[dict[str, object]] = []
    keys = keys_for(kind)
    with (out / f"{kind}.csv").open("w", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(HEADER)
        for key in keys:
            try:
                previous = -1
                for line, row in enumerate(rows(fetch, key), 2):
                    counts["rows_read"] += 1
                    error = validate(row, kind)
                    if error:
                        counts[error] += 1
                        issues.append({"key": key, "line": line, "error": error, "row": row})
                        continue
                    t = int(row[0])
                    if t < previous:
                        counts["out_of_order"] += 1
                    previous = t
                    if not START <= t < END:
                        counts["outside_research_and_warmup"] += 1
                        continue
                    j = (t - START) // 60000
                    fingerprint = hashlib.sha256(",".join(row).encode()).digest()[:16]
                    if seen[j]:
                        counts["cross_file_duplicates"] += 1
                        if bytes(fingerprints[j * 16 : (j + 1) * 16]) != fingerprint:
                            counts["conflicting_duplicates"] += 1
                            raise ValueError("Conflicting duplicate; normalization stopped")
                        continue
                    seen[j] = 1
                    fingerprints[j * 16 : (j + 1) * 16] = fingerprint
                    counts["unique_valid"] += 1
                    counts["zero_volume"] += kind == "klines" and float(row[5]) == 0
                    writer.writerow(row)
            except ValueError as exc:
                if "Conflicting" in str(exc):
                    raise
                issues.append({"key": key, "error": str(exc)})
                counts["source_errors"] += 1
    # Sort repair rows in bounded monthly chunks.
    normalized = out / f"{kind}.csv"
    partitions: dict[str, Path] = {}
    for stale in out.glob(f".{kind}-*.tmp"):
        stale.unlink()
    # Use short-lived writers per partition at month transitions; raw CSV is never all materialized.
    with normalized.open() as source:
        reader = csv.reader(source)
        next(reader)
        current = ""
        target = None
        try:
            for row in reader:
                month = datetime.fromtimestamp(int(row[0]) / 1000, UTC).strftime("%Y-%m")
                if month != current:
                    if target:
                        target.close()
                    path = out / f".{kind}-{month}.tmp"
                    partitions[month] = path
                    target = path.open("a", newline="")
                    current = month
                if target:
                    csv.writer(target, lineterminator="\n").writerow(row)
        finally:
            if target:
                target.close()
    with normalized.open("w", newline="") as target:
        writer = csv.writer(target, lineterminator="\n")
        writer.writerow(HEADER)
        for _month, path in sorted(partitions.items()):
            with path.open() as source:
                chunk = sorted(csv.reader(source), key=lambda row: int(row[0]))
            writer.writerows(chunk)
            path.unlink()
    missing = [t for t in range(AUDIT_START, END, 60000) if not seen[(t - START) // 60000]]
    return {
        "counts": dict(counts),
        "expected_start_inclusive": AUDIT_START,
        "expected_end_exclusive": END,
        "expected_minutes": (END - AUDIT_START) // 60000,
        "missing_minutes": len(missing),
        "missing_ratio": len(missing) / ((END - AUDIT_START) // 60000),
        "missing_ranges": ranges(missing),
        "issues": issues,
        "source_keys": keys,
        "normalized_sha256": digest(out / f"{kind}.csv"),
    }


def funding_audit(fetch: Fetcher, out: Path) -> dict[str, object]:
    records: dict[int, tuple[int, str]] = {}
    duplicates = conflicts = 0
    errors: list[dict[str, object]] = []
    sources = keys_for("fundingRate")
    # December archive is attempted explicitly, followed by unauthenticated public history API.
    sources += ["data/futures/um/monthly/fundingRate/XAUUSDT/XAUUSDT-fundingRate-2026-12.zip"]
    sources += [sources[1]]  # Independent duplicate pass, not a second economic settlement.
    for key in sources:
        try:
            for row in rows(fetch, key):
                if len(row) != 3:
                    raise ValueError("funding fields")
                t, interval, rate = timestamp(row[0]), int(row[1]), row[2]
                if not math.isfinite(float(rate)) or interval not in (1, 4, 8):
                    raise ValueError("invalid funding")
                if t in records:
                    duplicates += 1
                    conflicts += records[t] != (interval, rate)
                else:
                    records[t] = (interval, rate)
        except ValueError as exc:
            errors.append({"key": key, "error": str(exc)})
    for start, end in [
        ("2026-06-24T00:00:00Z", "2026-06-25T00:00:00Z"),
        ("2026-12-01T00:00:00Z", "2026-12-05T00:00:00Z"),
    ]:
        url = (
            "https://fapi.binance.com/fapi/v1/fundingRate?symbol=XAUUSDT&startTime="
            f"{timestamp(start)}&endTime={timestamp(end) - 1}&limit=1000"
        )
        try:
            payload = cast(list[dict[str, object]], json.loads(fetch.get(url)))
            for item in payload:
                t, rate = int(str(item["fundingTime"])), str(item["fundingRate"])
                if not math.isfinite(float(rate)):
                    raise ValueError("invalid rate")
                if t not in records:
                    records[t] = (4, rate)
        except (ValueError, KeyError) as exc:
            errors.append({"url": url, "error": str(exc)})
    if conflicts:
        raise ValueError("Conflicting funding duplicates")
    ordered = sorted(
        (t, interval, rate)
        for t, (interval, rate) in records.items()
        if timestamp("2025-12-11T00:00:00Z") <= t < END
    )
    with (out / "funding.csv").open("w", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(["event_time", "interval_hours", "rate"])
        writer.writerows(ordered)
    # Independent pass over normalized file; don't trust the accumulator that produced it.
    from decimal import Decimal

    with (out / "funding.csv").open() as f:
        normalized = list(csv.DictReader(f))
    rates = [Decimal(r["rate"]) for r in normalized]
    observed = {int(r["event_time"]) // 60000 * 60000 for r in normalized}
    expected = list(range(AUDIT_START, END, 4 * 3600000))
    missing = [t for t in expected if t not in observed]
    result: dict[str, object] = {
        "records": len(normalized),
        "unique_timestamps": len({r["event_time"] for r in normalized}),
        "cross_file_duplicates": duplicates,
        "conflicts": conflicts,
        "sum_rates_decimal": str(sum(rates, Decimal(0))),
        "mean_rate_decimal": str(sum(rates, Decimal(0)) / len(rates)),
        "min": str(min(rates)),
        "max": str(max(rates)),
        "positive": sum(r > 0 for r in rates),
        "negative": sum(r < 0 for r in rates),
        "zero": sum(r == 0 for r in rates),
        "interval_counts": dict(Counter(r["interval_hours"] for r in normalized)),
        "expected_4h_slots": len(expected),
        "missing_expected_slots": missing,
        "missing_ratio": len(missing) / len(expected),
        "errors": errors,
        "schedule_note": (
            "4h grid is diagnostic; Jan30 temporary8h is registered separately; no fill."
        ),
        "normalized_sha256": digest(out / "funding.csv"),
    }
    return result


def resample_file(path: Path, minutes: int) -> Iterator[list[str]]:
    group: list[list[str]] = []
    bucket = -1
    with path.open() as handle:
        for row in csv.DictReader(handle):
            values = [row[k] for k in HEADER]
            t = int(values[0])
            current = t // (minutes * 60000) * minutes * 60000
            if current != bucket:
                group = []
                bucket = current
            group.append(values)
            if (
                len(group) == minutes
                and int(group[0][0]) == bucket
                and t == bucket + (minutes - 1) * 60000
                and all(int(r[0]) == bucket + i * 60000 for i, r in enumerate(group))
            ):
                from decimal import Decimal

                sums = {
                    i: str(sum((Decimal(r[i]) for r in group), Decimal(0)))
                    for i in (5, 7, 8, 9, 10)
                }
                yield [
                    str(bucket),
                    group[0][1],
                    str(max(Decimal(r[2]) for r in group)),
                    str(min(Decimal(r[3]) for r in group)),
                    group[-1][4],
                    sums[5],
                    group[-1][6],
                    sums[7],
                    sums[8],
                    sums[9],
                    sums[10],
                    "0",
                ]


def high_timeframe_audit(fetch: Fetcher, out: Path) -> dict[str, object]:
    from decimal import Decimal

    result: dict[str, object] = {}
    for interval, minutes in [("5m", 5), ("15m", 15), ("1h", 60), ("4h", 240), ("1d", 1440)]:
        path = out / f"trade_{interval}.csv"
        compared: dict[int, list[str]] = {}
        with path.open("w", newline="") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(HEADER)
            for row in resample_file(out / "klines.csv", minutes):
                writer.writerow(row)
                if (
                    timestamp("2026-11-30T00:00:00Z")
                    <= int(row[0])
                    < timestamp("2026-12-01T00:00:00Z")
                ):
                    compared[int(row[0])] = row
        key = f"data/futures/um/daily/klines/XAUUSDT/{interval}/XAUUSDT-{interval}-2026-11-30.zip"
        mismatches: list[int] = []
        count = 0
        for row in rows(fetch, key):
            count += 1
            generated = compared.get(int(row[0]))
            if generated is None or any(
                Decimal(row[i]) != Decimal(generated[i]) for i in range(11)
            ):
                mismatches.append(int(row[0]))
        result[interval] = {"compared": count, "mismatches": mismatches, "sha256": digest(path)}
    return result


def run(offline: bool) -> None:
    out = ROOT / "data"
    out.mkdir(exist_ok=True)
    fetch = Fetcher(ROOT / "raw", offline, max_bytes=150_000_000)
    # Funding/data total needs >180 requests; reset in bounded batches, retain total accounting.
    report: dict[str, object] = {}
    requests = 0
    for kind in KINDS:
        report[kind] = audit_kind(fetch, kind, out)
        requests += fetch.requests
        fetch.requests = 0
    report["funding"] = funding_audit(fetch, out)
    report["resample"] = high_timeframe_audit(fetch, out)
    report["sources"] = fetch.manifest
    report["resources"] = {
        "requests": requests + fetch.requests,
        "download_bytes": fetch.bytes,
        "offline": offline,
    }
    report["config_sha256"] = digest(ROOT / "frozen_config.json")
    (ROOT / "results").mkdir(exist_ok=True)
    (ROOT / "results" / "data_quality.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["resources"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true")
    run(parser.parse_args().offline)

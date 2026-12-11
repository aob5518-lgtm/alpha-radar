"""Bounded public, read-only Binance archive audit; no application imports or credentials."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import statistics
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict, cast
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

SYMBOL = "XAUUSDT"
ASSET_ID = str(uuid5(NAMESPACE_URL, "alpha-radar:research:gold"))
INSTRUMENT_ID = str(uuid5(NAMESPACE_URL, "alpha-radar:research:binance:um:XAUUSDT"))
ARCHIVE = "https://data.binance.vision/"
BUCKET = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
NS = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}
INTERVALS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}


class Entry(TypedDict):
    key: str
    size: int
    last_modified: str


def utc(ts: int) -> str:
    return datetime.fromtimestamp(ts / 1000, UTC).isoformat()


def timestamp(value: str) -> int:
    if "-" in value:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        normalized = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        return int(normalized.timestamp() * 1000)
    number = int(value)
    if not 1_500_000_000_000 <= number < 4_000_000_000_000:
        raise ValueError("Expected UTC milliseconds in research date range")
    return number


class Fetcher:
    """Persist exact bytes plus retrieval metadata. Cache replay performs no network IO."""

    def __init__(self, root: Path, offline: bool, max_bytes: int = 100_000_000) -> None:
        self.root = root
        self.offline = offline
        self.max_bytes = max_bytes
        self.bytes = 0
        self.requests = 0
        self.manifest: list[dict[str, object]] = []
        root.mkdir(parents=True, exist_ok=True)

    def get(self, url: str) -> bytes:
        parts = urllib.parse.urlparse(url)
        if parts.scheme != "https" or parts.hostname not in {
            "data.binance.vision",
            "s3-ap-northeast-1.amazonaws.com",
            "fapi.binance.com",
        }:
            raise ValueError("Only reviewed public hosts allowed")
        key = hashlib.sha256(url.encode()).hexdigest()
        path, meta_path = self.root / key, self.root / (key + ".json")
        if meta_path.exists():
            meta = cast(dict[str, object], json.loads(meta_path.read_text()))
            self.manifest.append(meta)
            if meta["status"] != "ok":
                raise ValueError(str(meta["error"]))
            body = path.read_bytes()
            if hashlib.sha256(body).hexdigest() != meta["sha256"]:
                raise ValueError("Cached response hash mismatch")
            return body
        if self.offline:
            raise ValueError("Offline cache miss: " + url)
        if self.requests >= 180 or self.bytes >= self.max_bytes:
            raise ValueError("Network budget exhausted")
        self.requests += 1
        meta: dict[str, object] = {"url": url, "fetched_at": datetime.now(UTC).isoformat()}
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "AlphaRadar-Phase0/1.0"})
            with urllib.request.urlopen(request, timeout=10) as response:
                body = response.read(self.max_bytes - self.bytes + 1)
                self.bytes += len(body)
                if self.bytes > self.max_bytes:
                    raise ValueError("Download exceeds byte budget")
                meta.update(
                    {
                        "status": "ok",
                        "http_status": response.status,
                        "bytes": len(body),
                        "sha256": hashlib.sha256(body).hexdigest(),
                    }
                )
                path.write_bytes(body)
        except (OSError, ValueError) as exc:
            meta.update({"status": "error", "error": str(exc)})
            meta_path.write_text(json.dumps(meta, indent=2) + "\n")
            self.manifest.append(meta)
            raise ValueError(str(exc)) from exc
        meta_path.write_text(json.dumps(meta, indent=2) + "\n")
        self.manifest.append(meta)
        time.sleep(0.08)
        return body

    def listing(self, prefix: str) -> list[Entry]:
        entries: list[Entry] = []
        marker = ""
        for _ in range(10):
            query = urllib.parse.urlencode({"prefix": prefix, "max-keys": 1000, "marker": marker})
            root = ET.fromstring(self.get(BUCKET + "?" + query))
            page = root.findall("s:Contents", NS)
            for node in page:
                key = node.findtext("s:Key", "", NS)
                if key.endswith(".zip"):
                    entries.append(
                        {
                            "key": key,
                            "size": int(node.findtext("s:Size", "0", NS)),
                            "last_modified": node.findtext("s:LastModified", "", NS),
                        }
                    )
            if root.findtext("s:IsTruncated", "false", NS) == "false":
                return entries
            if not page:
                raise ValueError("Truncated empty listing")
            marker = page[-1].findtext("s:Key", "", NS)
        raise ValueError("Listing pagination cap reached; coverage unknown")

    def rows(self, entry: Entry) -> list[list[str]]:
        body = self.get(ARCHIVE + entry["key"])
        checksum = self.get(ARCHIVE + entry["key"] + ".CHECKSUM").decode().split()[0]
        if hashlib.sha256(body).hexdigest() != checksum:
            raise ValueError("Official checksum mismatch")
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            if len(archive.infolist()) != 1 or archive.infolist()[0].file_size > 250_000_000:
                raise ValueError("Unexpected archive shape/expanded size")
            with archive.open(archive.namelist()[0]) as handle:
                rows = list(csv.reader(io.TextIOWrapper(handle, encoding="utf-8-sig")))
        if rows and not rows[0][0].replace(".", "", 1).isdigit() and "-" not in rows[0][0]:
            rows = rows[1:]
        return rows


def audit_rows(rows: list[list[str]], kind: str, step: int | None = None) -> dict[str, object]:
    times: list[int] = []
    identities: list[str] = []
    invalid = 0
    zeros = 0
    for row in rows:
        try:
            ti = 5 if kind == "aggTrades" else 4 if kind == "trades" else 0
            t = timestamp(row[ti])
            identity = row[0] + (":" + row[1] if kind == "bookDepth" else "")
            numbers = [
                float(v)
                for i, v in enumerate(row)
                if i != ti
                and v not in {"true", "false", SYMBOL}
                and not (kind == "metrics" and i == 1)
            ]
            if any(not math.isfinite(v) for v in numbers):
                raise ValueError("Nonfinite field")
            if "Klines" in kind or kind == "klines":
                o, h, lo, c = map(float, row[1:5])
                if not lo <= min(o, c) <= max(o, c) <= h:
                    raise ValueError("Invalid OHLC")
                if kind != "premiumIndexKlines" and lo <= 0:
                    raise ValueError("Nonpositive price")
                if kind == "klines":
                    volume, taker = float(row[5]), float(row[9])
                    if volume < 0 or not 0 <= taker <= volume:
                        raise ValueError("Invalid volume")
                    zeros += volume == 0
            elif kind in {"aggTrades", "trades"}:
                if float(row[1]) <= 0 or float(row[2]) <= 0:
                    raise ValueError("Invalid trade")
                if kind == "aggTrades" and int(row[3]) > int(row[4]):
                    raise ValueError("Reversed aggregate trade range")
            elif kind == "metrics":
                if row[1] != SYMBOL or float(row[2]) < 0 or float(row[3]) < 0:
                    raise ValueError("Wrong symbol or invalid OI")
            elif kind == "bookDepth" and (float(row[2]) < 0 or float(row[3]) < 0):
                raise ValueError("Negative depth")
            times.append(t)
            identities.append(identity)
        except (ValueError, IndexError, OverflowError):
            invalid += 1
    unique = sorted(set(times))
    missing: int | None = None
    expected: int | None = None
    off_grid: int | None = None
    if unique and step:
        step_ms = step * 1000
        expected = (unique[-1] - unique[0]) // step_ms + 1
        off_grid = sum((t - unique[0]) % step_ms != 0 for t in unique)
        on_grid = sum((t - unique[0]) % step_ms == 0 for t in unique)
        missing = expected - on_grid
    id_gaps: int | None = None
    if kind in {"trades", "aggTrades"} and identities:
        ids = sorted({int(i) for i in identities})
        id_gaps = ids[-1] - ids[0] + 1 - len(ids)
    return {
        "records": len(rows),
        "valid_records": len(times),
        "invalid_records": invalid,
        "earliest": utc(unique[0]) if unique else None,
        "latest": utc(unique[-1]) if unique else None,
        "duplicate_identities": len(identities) - len(set(identities)),
        "out_of_order": sum(b < a for a, b in zip(times, times[1:], strict=False)),
        "missing_slots_within_observed_span": missing,
        "expected_slots": expected,
        "missing_ratio": missing / expected if missing is not None and expected else None,
        "off_grid_records": off_grid,
        "zero_volume_bars": zeros,
        "trade_id_gaps": id_gaps,
        "scope": "downloaded sample only; no inference of full-archive completeness",
    }


def describe(values: list[float]) -> dict[str, object]:
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    return {
        "n": len(values),
        "mean": statistics.mean(values),
        "median": statistics.median(values),
        "min": ordered[0],
        "max": ordered[-1],
        "p05": ordered[int((len(values) - 1) * 0.05)],
        "p95": ordered[int((len(values) - 1) * 0.95)],
        "stdev": statistics.stdev(values) if len(values) > 1 else None,
    }


def correlation(pairs: list[tuple[float, float]]) -> float | None:
    if len(pairs) < 3:
        return None
    x, y = [p[0] for p in pairs], [p[1] for p in pairs]
    if statistics.pstdev(x) == 0 or statistics.pstdev(y) == 0:
        return None
    return statistics.correlation(x, y)


def market_stats(rows: list[list[str]]) -> dict[str, object]:
    groups: dict[str, list[tuple[int, float, float]]] = {}
    for row in rows:
        t = timestamp(row[0])
        dt = datetime.fromtimestamp(t / 1000, UTC)
        ret = math.log(float(row[4]) / float(row[1])) * 10000
        volume = float(row[7])
        names = [
            "all",
            "weekend" if dt.weekday() >= 5 else "weekday",
            "positive" if ret > 0 else "negative" if ret < 0 else "flat",
        ]
        # Official FOMC release: 2026-01-28 14:00 EST = 19:00 UTC.
        # Fixed descriptive windows, no event surprise labels or strategy selection.
        event = int(datetime(2026, 1, 28, 19, tzinfo=UTC).timestamp() * 1000)
        if event - 3600000 <= t < event:
            names.append("fomc_pre_60m")
        if event <= t < event + 1800000:
            names.append("fomc_post_30m")
        for name, zone, start, end in [
            ("asia", "Asia/Tokyo", 9, 17),
            ("london", "Europe/London", 8, 16),
            ("new_york", "America/New_York", 8, 17),
        ]:
            if start <= dt.astimezone(ZoneInfo(zone)).hour < end:
                names.append(name)
        for name in names:
            groups.setdefault(name, []).append((t, ret, volume))
    result: dict[str, object] = {}
    for name, values in groups.items():
        pairs = [
            (a[1], b[1]) for a, b in zip(values, values[1:], strict=False) if b[0] - a[0] == 60000
        ]
        nonzero = [(a, b) for a, b in pairs if a != 0 and b != 0]
        result[name] = {
            "return_bps": describe([v[1] for v in values]),
            "absolute_return_bps": describe([abs(v[1]) for v in values]),
            "quote_volume_usdt": describe([v[2] for v in values]),
            "lag1_correlation": correlation(pairs)
            if name not in {"positive", "negative", "flat"}
            else None,
            "adjacent_pairs": len(pairs),
            "same_sign_fraction": sum(a * b > 0 for a, b in nonzero) / len(nonzero)
            if nonzero and name not in {"positive", "negative", "flat"}
            else None,
        }
    return result


def run(root: Path, offline: bool) -> None:
    started = time.monotonic()
    fetch = Fetcher(root / "raw", offline)
    specs: list[tuple[str, str | None, int | None]] = [
        ("klines", i, seconds) for i, seconds in INTERVALS.items()
    ]
    specs.extend(
        (k, "1m", 60) for k in ("indexPriceKlines", "markPriceKlines", "premiumIndexKlines")
    )
    specs += [
        (k, None, None)
        for k in ("trades", "aggTrades", "fundingRate", "bookDepth", "metrics", "bookTicker")
    ]
    inventories: list[dict[str, object]] = []
    samples: list[dict[str, object]] = []
    funding: list[list[str]] = []
    descriptive: dict[str, object] = {}
    for kind, interval, step in specs:
        suffix = SYMBOL + "/" + (interval + "/" if interval else "")
        monthly = fetch.listing("data/futures/um/monthly/" + kind + "/" + suffix)
        daily = fetch.listing("data/futures/um/daily/" + kind + "/" + suffix)
        inventories.append(
            {
                "kind": kind,
                "interval": interval,
                "monthly": monthly,
                "daily": daily,
                "monthly_compressed_bytes": sum(e["size"] for e in monthly),
                "daily_compressed_bytes": sum(e["size"] for e in daily),
                "note": "monthly and daily overlap; do not sum as unique coverage",
            }
        )
        chosen = (monthly[:1] or daily[:1]) + daily[-1:]
        if kind == "fundingRate":
            chosen = monthly  # Tiny monthly files; preserve actual settlement intervals.
        if kind == "klines" and interval == "1m":
            chosen += [e for e in monthly if "2026-11.zip" in e["key"]]
            # Fixed small mechanism samples, never selected by strategy performance.
            chosen += [
                e
                for e in daily
                if any(
                    d in e["key"]
                    for d in (
                        "2026-01-12.zip",
                        "2026-01-17.zip",
                        "2026-01-28.zip",
                        "2026-05-04.zip",
                        "2026-05-09.zip",
                    )
                )
            ]
        for entry in {e["key"]: e for e in chosen}.values():
            item: dict[str, object] = {"kind": kind, "interval": interval, "key": entry["key"]}
            try:
                rows = fetch.rows(entry)
                quality = audit_rows(rows, kind, 300 if kind == "metrics" else step)
                item.update(quality)
                item["checksum_verified"] = True
                if quality["invalid_records"] or quality["duplicate_identities"]:
                    raise ValueError("Invalid/duplicate data excluded from descriptive statistics")
                if kind == "fundingRate":
                    funding.extend(rows)
                if kind == "klines" and interval == "1m":
                    descriptive[entry["key"]] = market_stats(rows)
            except ValueError as exc:
                item.update({"status": "error", "error": str(exc)})
            samples.append(item)
    funding.sort(key=lambda row: int(row[0]))
    intervals = Counter(
        str(round((int(b[0]) - int(a[0])) / 3600000, 6))
        for a, b in zip(funding, funding[1:], strict=False)
    )
    changes = [
        {"event_time": utc(int(b[0])), "interval_hours": b[1]}
        for a, b in zip(funding, funding[1:], strict=False)
        if a[1] != b[1]
    ]
    api: list[dict[str, object]] = []
    for endpoint in (
        "/fapi/v1/exchangeInfo",
        "/fapi/v1/fundingInfo",
        "/fapi/v1/premiumIndex?symbol=XAUUSDT",
        "/fapi/v1/depth?symbol=XAUUSDT&limit=5",
        "/fapi/v1/openInterest?symbol=XAUUSDT",
    ):
        url = "https://fapi.binance.com" + endpoint
        try:
            payload: object = json.loads(fetch.get(url))
            api.append({"url": url, "status": "ok", "payload": payload})
        except ValueError as exc:
            api.append({"url": url, "status": "unavailable", "error": str(exc)})
    results: dict[str, object] = {
        "schema_version": "gold-phase0-v1",
        "asset_id": ASSET_ID,
        "instrument_id": INSTRUMENT_ID,
        "provider": "binance",
        "market": "usd-m-perpetual",
        "provider_symbol": SYMBOL,
        "inventory": inventories,
        "samples": samples,
        "market_stats": descriptive,
        "funding": {
            "quality": audit_rows(funding, "fundingRate"),
            "rates": describe([float(r[2]) for r in funding]),
            "declared_intervals": dict(Counter(r[1] for r in funding)),
            "observed_gap_hours": dict(intervals),
            "declared_interval_changes": changes,
            "positive": sum(float(r[2]) > 0 for r in funding),
            "negative": sum(float(r[2]) < 0 for r in funding),
            "zero": sum(float(r[2]) == 0 for r in funding),
        },
        "api_probes": api,
        "resources": {
            "network_requests": fetch.requests,
            "network_bytes": fetch.bytes,
            "wall_seconds": round(time.monotonic() - started, 3),
            "offline": offline,
            "max_network_bytes": fetch.max_bytes,
        },
        "provenance": fetch.manifest,
    }
    (root / "audit.json").write_text(json.dumps(results, indent=2, allow_nan=False) + "\n")
    write_tables(root)
    print(json.dumps(results["resources"]))


def write_tables(root: Path) -> None:
    saved = cast(dict[str, object], json.loads((root / "audit.json").read_text()))
    samples = cast(list[dict[str, object]], saved["samples"])
    inventories = cast(list[dict[str, object]], saved["inventory"])
    fields = [
        "kind",
        "interval",
        "key",
        "earliest",
        "latest",
        "records",
        "valid_records",
        "invalid_records",
        "duplicate_identities",
        "out_of_order",
        "expected_slots",
        "missing_slots_within_observed_span",
        "missing_ratio",
        "trade_id_gaps",
        "zero_volume_bars",
        "checksum_verified",
    ]
    with (root / "sample_quality.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=fields, extrasaction="ignore", lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(samples)
    fields = [
        "kind",
        "interval",
        "sample_earliest_utc",
        "sample_latest_utc",
        "sample_records",
        "monthly_files",
        "daily_files",
        "monthly_compressed_bytes",
        "daily_compressed_bytes",
        "full_archive_record_count",
        "full_archive_missing_ratio",
        "source",
    ]
    with (root / "availability.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        for inventory in inventories:
            group = [
                s
                for s in samples
                if s["kind"] == inventory["kind"] and s["interval"] == inventory["interval"]
            ]
            starts = [str(s["earliest"]) for s in group if s.get("earliest")]
            ends = [str(s["latest"]) for s in group if s.get("latest")]
            writer.writerow(
                {
                    "kind": inventory["kind"],
                    "interval": inventory["interval"],
                    "sample_earliest_utc": min(starts) if starts else "unknown",
                    "sample_latest_utc": max(ends) if ends else "unknown",
                    "sample_records": sum(cast(int, s.get("records", 0)) for s in group),
                    "monthly_files": len(cast(list[Entry], inventory["monthly"])),
                    "daily_files": len(cast(list[Entry], inventory["daily"])),
                    "monthly_compressed_bytes": inventory["monthly_compressed_bytes"],
                    "daily_compressed_bytes": inventory["daily_compressed_bytes"],
                    "full_archive_record_count": "unknown",
                    "full_archive_missing_ratio": "unknown",
                    "source": ARCHIVE + "data/futures/um/",
                }
            )


def verify_snapshot(root: Path, offline: bool) -> None:
    """Recheck the committed sample without relisting a mutable archive or replacing evidence."""
    saved = cast(dict[str, object], json.loads((root / "audit.json").read_text()))
    samples = cast(list[dict[str, object]], saved["samples"])
    provenance = cast(list[dict[str, object]], saved["provenance"])
    by_url = {str(p["url"]): p for p in provenance}
    fetch = Fetcher(root / "raw", offline)
    for sample in samples:
        key = str(sample["key"])
        url = ARCHIVE + key
        expected_hash = by_url[url]["sha256"]
        if hashlib.sha256(fetch.get(url)).hexdigest() != expected_hash:
            raise ValueError("Published snapshot changed: " + key)
        rows = fetch.rows({"key": key, "size": 0, "last_modified": ""})
        kind = str(sample["kind"])
        step = 300 if kind == "metrics" else INTERVALS.get(str(sample["interval"]))
        actual = audit_rows(rows, kind, step)
        if any(value != sample[field] for field, value in actual.items()):
            raise ValueError("Quality replay mismatch: " + key)
        stats = cast(dict[str, object], saved["market_stats"])
        if key in stats and market_stats(rows) != stats[key]:
            raise ValueError("Descriptive replay mismatch: " + key)
    print(
        json.dumps(
            {
                "verified_samples": len(samples),
                "network_requests": fetch.requests,
                "network_bytes": fetch.bytes,
            }
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(__file__).parent / "evidence")
    parser.add_argument("--offline", action="store_true", help="Replay saved bytes, no network")
    parser.add_argument(
        "--verify-snapshot",
        action="store_true",
        help="Verify published samples, hashes and stats without replacing audit.json",
    )
    parser.add_argument("--tables-only", action="store_true", help="Regenerate CSV from saved JSON")
    args = parser.parse_args()
    if args.tables_only:
        write_tables(args.output)
    elif args.verify_snapshot:
        verify_snapshot(args.output, args.offline)
    else:
        run(args.output, args.offline)

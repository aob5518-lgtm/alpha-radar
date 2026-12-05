"""Independent archive duplicate recomputation and Decimal trade-ledger replay (offline)."""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import sqlite3
import tempfile
import zipfile
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import cast

ROOT = Path(__file__).parent
D = Decimal
Q = D("0.00000001")


def sha(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def archive_duplicates() -> dict[str, object]:
    """Re-read source bytes, not normalization's counters or in-memory timestamp map."""
    report = json.loads((ROOT / "results/data_quality.json").read_text())
    result: dict[str, object] = {}
    for kind in ("klines", "indexPriceKlines", "markPriceKlines", "premiumIndexKlines", "funding"):
        if kind == "funding":
            keys = [
                f"data/futures/um/monthly/fundingRate/XAUUSDT/XAUUSDT-fundingRate-{month}.zip"
                for month in ["2025-12"] + [f"2026-{i:02}" for i in range(1, 12)]
            ]
            keys.append(keys[1])
        else:
            keys = report[kind]["source_keys"]
        with tempfile.TemporaryDirectory(prefix="gold-independent-") as tmp:
            connection = sqlite3.connect(Path(tmp) / "audit.sqlite")
            connection.execute("CREATE TABLE records (t INTEGER PRIMARY KEY, row TEXT NOT NULL)")
            duplicates = conflicts = 0
            for key in keys:
                url = "https://data.binance.vision/" + key
                path = ROOT / "raw" / hashlib.sha256(url.encode()).hexdigest()
                checksum = ROOT / "raw" / hashlib.sha256((url + ".CHECKSUM").encode()).hexdigest()
                assert sha(path) == checksum.read_text().split()[0]
                with (
                    zipfile.ZipFile(path) as archive,
                    archive.open(archive.namelist()[0]) as stream,
                ):
                    for row in csv.reader(io.TextIOWrapper(stream, encoding="utf-8-sig")):
                        if not row or not row[0].isdigit():
                            continue
                        t = int(row[0])
                        lower = 1765411200000 if kind == "funding" else 1765440300000
                        if not lower <= t < 1796428800000:
                            continue
                        raw = ",".join(row)
                        previous = connection.execute(
                            "SELECT row FROM records WHERE t=?", (t,)
                        ).fetchone()
                        if previous is not None:
                            duplicates += 1
                            conflicts += raw != previous[0]
                        else:
                            connection.execute("INSERT INTO records VALUES (?,?)", (t, raw))
            connection.commit()
            n = 0
            rate_sum = D(0)
            with (ROOT / "data" / f"{kind}.csv").open() as handle:
                reader = csv.reader(handle)
                next(reader)
                for row in reader:
                    n += 1
                    source = connection.execute(
                        "SELECT row FROM records WHERE t=?", (int(row[0]),)
                    ).fetchone()
                    assert source is not None and source[0] == ",".join(row)
                    if kind == "funding":
                        rate_sum += D(row[2])
            assert n == connection.execute("SELECT COUNT(*) FROM records").fetchone()[0]
            expected = report[kind] if kind == "funding" else report[kind]["counts"]
            assert duplicates == expected["cross_file_duplicates"]
            assert conflicts == 0
            if kind == "funding":
                assert rate_sum == D(report[kind]["sum_rates_decimal"])
            result[kind] = {
                "unique_rows": n,
                "cross_file_duplicates": duplicates,
                "conflicts": conflicts,
            }
            if kind == "funding":
                cast(dict[str, object], result[kind])["sum_rates_decimal"] = str(rate_sum)
            connection.close()
    return result


def replay() -> dict[str, object]:
    payload = json.loads((ROOT / "results/study.json").read_text())
    assert sha(ROOT / "results/trades.jsonl.gz") == payload["ledger_sha256"]
    cash: dict[tuple[str, str], Decimal] = defaultdict(lambda: D(10000))
    count: dict[tuple[str, str], int] = defaultdict(int)
    previous_exit: dict[tuple[str, str], int] = {}
    n = 0
    max_rounding_error = D(0)
    with gzip.open(ROOT / "results/trades.jsonl.gz", "rt") as f:
        for line in f:
            r = json.loads(line)
            key = (str(r["cell"]), str(r["fold"]))
            qty, entry, exit_price = D(r["quantity"]), D(r["entry"]), D(r["exit"])
            assert qty > 0 and qty % D("0.001") == 0
            assert qty <= D(r["requested_quantity"])
            assert D(r["theoretical_stop_risk"]) <= D(r["risk_budget"])
            assert qty * entry <= cash[key]
            assert int(r["entry_t"]) == int(r["signal_t"]) + 60000
            assert int(r["exit_t"]) >= int(r["entry_t"])
            assert int(r["entry_t"]) > previous_exit.get(key, 0)
            gross = (D(r["side"]) * qty * (exit_price - entry)).quantize(Q)
            net = gross - sum((D(r[k]) for k in ("fees", "funding_cost", "bnb_cost")), D(0))
            assert gross == D(r["gross_fill_pnl"]) and net == D(r["net_pnl"])
            reference_net = D(r["gross_reference_pnl"]) - sum(
                (D(r[k]) for k in ("execution_cost", "fees", "funding_cost", "bnb_cost")), D(0)
            )
            max_rounding_error = max(max_rounding_error, abs(reference_net - net))
            assert abs(reference_net - net) <= Q
            cash[key] += net
            assert cash[key] == D(r["cash_after"])
            assert abs(float(net / D(r["theoretical_stop_risk"])) - r["net_R"]) < 1e-10
            assert r["config_sha256"] == payload["manifest"]["config_sha256"]
            previous_exit[key] = int(r["exit_t"])
            count[key] += 1
            n += 1
    assert len(payload["cells"]) == 144
    for cell, summary in payload["cells"].items():
        key = (cell, "continuous")
        assert count[key] == summary["n"]
        assert abs(cash[key] - 10000 - D(str(summary["net_pnl"]))) < D("0.000001")
        assert summary["raw_opportunities"] == summary["n"] + sum(summary["rejected"].values())
    for fold in payload["walk_forward"]:
        key = (fold["cell"], f"2026-{fold['month']:02}")
        assert count[key] == fold["n"]
        assert abs(cash[key] - 10000 - D(str(fold["net_pnl"]))) < D("0.000001")
        assert fold["raw_opportunities"] == fold["n"] + sum(fold["rejected"].values())
    return {
        "trades_replayed": n,
        "continuous_cells": 144,
        "fold_cells": len(payload["walk_forward"]),
        "maximum_reference_rounding_error": str(max_rounding_error),
        "all_assertions_passed": True,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--ledgers-only", action="store_true")
    parser.add_argument("--data-only", action="store_true")
    args = parser.parse_args()
    result: dict[str, object] = {}
    if not args.ledgers_only:
        result["archives"] = archive_duplicates()
    if not args.data_only:
        result["ledgers"] = replay()
    name = (
        "independent_data.json"
        if args.data_only
        else "independent_ledgers.json"
        if args.ledgers_only
        else "independent_verification.json"
    )
    (ROOT / "results" / name).write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))

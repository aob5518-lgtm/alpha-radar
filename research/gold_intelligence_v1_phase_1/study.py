"""Execute the frozen family once; publish all cells, controls, ledgers and time-block intervals."""

from __future__ import annotations

import csv
import gzip
import json
import math
import random
import resource
import statistics
import subprocess
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from data import END, ROOT, digest, timestamp
from engine import (
    BOUNDARIES,
    CONFIG_HASH,
    COST_ERRATUM_HASH,
    RESEARCH_START,
    Market,
    randomized,
    signals,
    simulate,
)


def number(row: dict[str, object], key: str) -> float:
    return float(str(row[key]))


def metrics(run: dict[str, object]) -> dict[str, object]:
    trades = cast(list[dict[str, object]], run["trades"])
    pnls = [number(t, "net_pnl") for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [-p for p in pnls if p < 0]
    n = len(pnls)
    streak = longest = 0
    for p in pnls:
        streak = streak + 1 if p < 0 else 0
        longest = max(longest, streak)
    monthly: dict[str, float] = defaultdict(float)
    for t in trades:
        monthly[datetime.fromtimestamp(int(str(t["entry_t"])) / 1000, UTC).strftime("%Y-%m")] += (
            number(t, "net_pnl")
        )
    positive_months = sum(max(v, 0) for v in monthly.values())
    positive = sum(wins)
    fields = [
        "gross_reference_pnl",
        "gross_fill_pnl",
        "execution_cost",
        "fees",
        "funding_cost",
        "bnb_cost",
    ]
    net = sum(pnls)
    turnover = sum(number(t, "quantity") * (number(t, "entry") + number(t, "exit")) for t in trades)
    result: dict[str, object] = {k: sum(number(t, k) for t in trades) for k in fields}
    result.update(
        {
            "n": n,
            "net_pnl": net,
            "return": net / 10000,
            "win_rate": len(wins) / n if n else None,
            "profit_factor": sum(wins) / sum(losses) if losses else None,
            "profit_factor_status": "no_losses"
            if n and not losses
            else "no_trades"
            if not n
            else "finite",
            "average_win_loss_ratio": statistics.mean(wins) / statistics.mean(losses)
            if wins and losses
            else None,
            "expectancy_usdt": net / n if n else None,
            "expectancy_R": statistics.mean(number(t, "net_R") for t in trades) if n else None,
            "max_drawdown": run["max_drawdown"],
            "longest_loss_streak": longest,
            "mean_holding_minutes": statistics.mean(number(t, "holding_minutes") for t in trades)
            if n
            else None,
            "trades_per_calendar_day": n / max(len(cast(dict[str, float], run["daily_equity"])), 1),
            "average_utilization": run["average_utilization_full_window"],
            "turnover_usdt": turnover,
            "break_even_total_one_way_cost_bps": (
                sum(number(t, "gross_reference_pnl") - number(t, "funding_cost") for t in trades)
                / turnover
                * 10000
            )
            if turnover
            else None,
            "incremental_cost_headroom_bps": net / turnover * 10000 if turnover else None,
            "top5_winners_fraction": sum(sorted(wins, reverse=True)[:5]) / positive
            if positive
            else None,
            "best_month_fraction": max(monthly.values()) / positive_months
            if positive_months
            else None,
            "partial_entries": sum(bool(t["partial_entry"]) for t in trades),
            "exit_capacity_flags": sum(bool(t["exit_capacity_flag"]) for t in trades),
            "loss_above_theoretical_stop_count": sum(
                bool(t["actual_loss_exceeds_theoretical_stop"]) for t in trades
            ),
            "largest_actual_loss_R": min((number(t, "net_R") for t in trades), default=None),
            "data_affected_trades": sum(bool(t["data_affected"]) for t in trades),
            "pre_exit_exposure_overshoot_count": sum(
                number(t, "pre_exit_notional_equity_ratio") > 1 for t in trades
            ),
            "max_pre_exit_notional_equity_ratio": max(
                (number(t, "pre_exit_notional_equity_ratio") for t in trades), default=None
            ),
            "theoretical_stop_risk_usdt_sum": sum(
                number(t, "theoretical_stop_risk") for t in trades
            ),
            "largest_actual_loss_usdt": min(pnls, default=None),
            "bnb_extra_cost_break_even_bps": (net + number(result, "bnb_cost")) / turnover * 10000
            if turnover
            else None,
            "raw_opportunities": run["raw_opportunities"],
            "rejected": run["rejected"],
            "opportunity_reconciliation": cast(int, run["raw_opportunities"])
            == n + sum(cast(dict[str, int], run["rejected"]).values()),
            "monthly_net_pnl": dict(monthly),
        }
    )
    if not result["opportunity_reconciliation"]:
        raise AssertionError("Opportunity count mismatch")
    return result


def intervals(
    daily: dict[str, float], trades: list[dict[str, object]], control: dict[str, float]
) -> dict[str, object]:
    days = sorted(daily)
    returns: list[float] = []
    paired: list[float] = []
    previous = prior_control = 10000.0
    grouped: dict[str, list[float]] = defaultdict(list)
    grouped_usdt: dict[str, list[float]] = defaultdict(list)
    for t in trades:
        day = datetime.fromtimestamp(int(str(t["entry_t"])) / 1000, UTC).strftime("%Y-%m-%d")
        grouped[day].append(number(t, "net_R"))
        grouped_usdt[day].append(number(t, "net_pnl"))
    sum_r: list[float] = []
    counts: list[int] = []
    sum_usdt: list[float] = []
    for day in days:
        r = daily[day] / previous - 1
        cr = control[day] / prior_control - 1
        returns.append(r)
        paired.append(r - cr)
        sum_r.append(sum(grouped[day]))
        sum_usdt.append(sum(grouped_usdt[day]))
        counts.append(len(grouped[day]))
        previous = daily[day]
        prior_control = control[day]
    n = len(days)
    block = 7
    if not n:
        return {}
    totals = [
        (
            sum(returns[(i + j) % n] for j in range(block)),
            sum(paired[(i + j) % n] for j in range(block)),
            sum(sum_r[(i + j) % n] for j in range(block)),
            sum(counts[(i + j) % n] for j in range(block)),
            sum(sum_usdt[(i + j) % n] for j in range(block)),
        )
        for i in range(n)
    ]
    rng = random.Random(20261206)
    boot_ret: list[float] = []
    boot_paired: list[float] = []
    boot_r: list[float] = []
    boot_usdt: list[float] = []
    for _ in range(2000):
        chosen = [totals[rng.randrange(n)] for _ in range(math.ceil(n / block))]
        boot_ret.append(sum(x[0] for x in chosen) / (block * len(chosen)))
        boot_paired.append(sum(x[1] for x in chosen) / (block * len(chosen)))
        denominator = sum(x[3] for x in chosen)
        if denominator:
            boot_r.append(sum(x[2] for x in chosen) / denominator)
            boot_usdt.append(sum(x[4] for x in chosen) / denominator)

    def ci(values: list[float], alpha: float) -> list[float] | None:
        if not values:
            return None
        a = sorted(values)
        return [a[int((len(a) - 1) * alpha / 2)], a[math.ceil((len(a) - 1) * (1 - alpha / 2))]]

    return {
        "daily_return_95": ci(boot_ret, 0.05),
        "paired_random_difference_95": ci(boot_paired, 0.05),
        "trade_expectancy_R_95": ci(boot_r, 0.05),
        "trade_expectancy_USDT_95": ci(boot_usdt, 0.05),
        "daily_return_bonferroni144": ci(boot_ret, 0.05 / 144),
        "paired_difference_bonferroni144": ci(boot_paired, 0.05 / 144),
        "trade_expectancy_R_bonferroni144": ci(boot_r, 0.05 / 144),
        "trade_expectancy_USDT_bonferroni144": ci(boot_usdt, 0.05 / 144),
        "block_days": 7,
        "replicates": 2000,
        "tail_resolution_insufficient_for_promotion": True,
        "note": (
            "144-cell Bonferroni percentile tails have <1 draw; descriptive extreme bounds only, "
            "not calibrated familywise proof. Short blocks and dependence also limit inference."
        ),
    }


def strata(trades: list[dict[str, object]]) -> dict[str, object]:
    result: dict[str, dict[str, list[float]]] = {
        k: defaultdict(list)
        for k in (
            "month",
            "weekday_weekend",
            "direction",
            "regime",
            "scheduled_session",
            "partition",
        )
    }
    from engine import session

    for t in trades:
        ms = int(str(t["entry_t"]))
        dt = datetime.fromtimestamp(ms / 1000, UTC)
        pnl = number(t, "net_pnl")
        import bisect

        labels = {
            "month": dt.strftime("%Y-%m"),
            "weekday_weekend": "weekend" if dt.weekday() >= 5 else "weekday",
            "direction": "long" if t["side"] == 1 else "short",
            "regime": str(bisect.bisect_right(BOUNDARIES, ms)),
            "scheduled_session": "regular_proxy" if session(ms, "regular") else "off_hours_proxy",
            "partition": "development"
            if ms < timestamp("2026-11-01T00:00:00Z")
            else "nov_diagnostic"
            if ms < timestamp("2026-12-01T00:00:00Z")
            else "dec_rule_diagnostic",
        }
        for key, label in labels.items():
            result[key][label].append(pnl)
    return {
        key: {
            label: {"n": len(values), "net": sum(values), "expectancy": statistics.mean(values)}
            for label, values in group.items()
        }
        for key, group in result.items()
    }


def run() -> None:
    if digest(ROOT / "frozen_cost_erratum.json") != COST_ERRATUM_HASH:
        raise ValueError("Frozen cost erratum hash mismatch")
    if (
        digest(ROOT / "frozen_config.json") != CONFIG_HASH
        or (ROOT / "frozen_config.sha256").read_text().split()[0] != CONFIG_HASH
    ):
        raise ValueError("Frozen config hash mismatch")
    started = time.monotonic()
    m = Market(ROOT / "data")
    out = ROOT / "results"
    out.mkdir(exist_ok=True)
    quality = json.loads((out / "data_quality.json").read_text())
    for kind in ("klines", "indexPriceKlines", "markPriceKlines", "premiumIndexKlines", "funding"):
        if digest(ROOT / "data" / f"{kind}.csv") != quality[kind]["normalized_sha256"]:
            raise ValueError("Normalized data differs from audited snapshot: " + kind)
    for interval, item in quality["resample"].items():
        if digest(ROOT / "data" / f"trade_{interval}.csv") != item["sha256"]:
            raise ValueError("Resampled data differs from audited snapshot")
    if any(
        quality[k]["missing_minutes"]
        for k in ("klines", "indexPriceKlines", "markPriceKlines", "premiumIndexKlines")
    ):
        print("Data gaps retained; simulation validity must be reported.", flush=True)
    summary: dict[str, object] = {}
    walk: list[dict[str, object]] = []
    manifest = {
        "config_sha256": CONFIG_HASH,
        "cost_erratum_sha256": COST_ERRATUM_HASH,
        "asset_id": "e2fd3af6-fc04-513b-b810-58045c866d1f",
        "instrument_id": "e5051283-dc31-504a-8f80-30ba7ca8f4b6",
        "engine_sha256": digest(ROOT / "engine.py"),
        "study_sha256": digest(Path(__file__)),
        "quality_sha256": digest(out / "data_quality.json"),
        "preregistration_commit": "440520e999d65077b2306ce66685fea53a7d5a51",
        "execution_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip(),
        "started_at_utc": datetime.now(UTC).isoformat(),
    }
    (out / "run_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    # Deterministic gzip headers; full trade ledgers retained for every registered cell/fold.
    with (out / "trades.jsonl.gz").open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as ledger:
            for strategy in ("G1", "G2", "G3"):
                original = signals(m, strategy)
                controls = randomized(m, original, strategy)
                print(
                    strategy, "raw candidates", len(original), "random", len(controls), flush=True
                )
                for exit_mode in ("fixed_rr", "atr_trailing", "structure"):
                    for scenario in ("A", "B", "C", "D"):
                        for sess in ("regular", "weekend_diagnostic"):
                            runs = {
                                kind: simulate(m, candidates, strategy, exit_mode, scenario, sess)
                                for kind, candidates in [("signal", original), ("random", controls)]
                            }
                            for kind, sim in runs.items():
                                cell = "/".join([strategy, exit_mode, scenario, sess, kind])
                                trades = cast(list[dict[str, object]], sim["trades"])
                                item = metrics(sim)
                                item["strata"] = strata(trades)
                                item["bootstrap"] = intervals(
                                    cast(dict[str, float], sim["daily_equity"]),
                                    trades,
                                    cast(dict[str, float], runs["random"]["daily_equity"]),
                                )
                                item["daily_equity"] = sim["daily_equity"]
                                summary[cell] = item
                                for trade in trades:
                                    ledger.write(
                                        (
                                            json.dumps(
                                                {"cell": cell, "fold": "continuous", **trade}
                                            )
                                            + "\n"
                                        ).encode()
                                    )
                                for month in range(1, 13):
                                    first = timestamp(f"2026-{month:02}-01T00:00:00Z")
                                    last = (
                                        timestamp(f"2026-{month + 1:02}-01T00:00:00Z")
                                        if month < 12
                                        else END
                                    )
                                    begin = max(first + 86400000, RESEARCH_START)
                                    end = min(last - 86400000, END)
                                    if end <= begin:
                                        continue
                                    fold = simulate(
                                        m,
                                        original if kind == "signal" else controls,
                                        strategy,
                                        exit_mode,
                                        scenario,
                                        sess,
                                        begin,
                                        end,
                                    )
                                    stats = metrics(fold)
                                    walk.append(
                                        {
                                            "cell": cell,
                                            "month": month,
                                            "start": begin,
                                            "end": end,
                                            **stats,
                                        }
                                    )
                                    for trade in cast(list[dict[str, object]], fold["trades"]):
                                        ledger.write(
                                            (
                                                json.dumps(
                                                    {
                                                        "cell": cell,
                                                        "fold": f"2026-{month:02}",
                                                        **trade,
                                                    }
                                                )
                                                + "\n"
                                            ).encode()
                                        )
                            print(strategy, exit_mode, scenario, sess, "done", flush=True)
    payload = {
        "manifest": manifest,
        "cells": summary,
        "walk_forward": walk,
        "no_trade": {
            "initial_equity": 10000,
            "final_equity": 10000,
            "net_pnl": 0,
            "max_drawdown": 0,
        },
        "resources": {
            "wall_seconds": time.monotonic() - started,
            "max_rss_platform_units": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        },
        "ledger_sha256": digest(out / "trades.jsonl.gz"),
    }
    (out / "study.json").write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n")
    flat = [
        {
            "cell": key,
            **{
                k: v
                for k, v in cast(dict[str, object], value).items()
                if not isinstance(v, dict | list)
            },
        }
        for key, value in summary.items()
    ]
    with (out / "comparison.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(flat[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(flat)
    print(json.dumps(payload["resources"]), flush=True)


if __name__ == "__main__":
    run()

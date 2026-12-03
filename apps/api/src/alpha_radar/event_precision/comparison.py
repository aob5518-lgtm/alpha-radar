"""Compare frozen offline artifacts on a common UTC window and price proxy."""

from __future__ import annotations

import argparse
import gzip
import json
from collections import Counter
from pathlib import Path

from alpha_radar.event_trend.replay import SPLITS as TREND_SPLITS


def compare(precision: Path, trend: Path) -> dict[str, object]:
    start, end = TREND_SPLITS["holdout"]
    precision_index: dict[tuple[str, int, int], tuple[str, str]] = {}
    source_events: dict[str, set[tuple[str, int, str]]] = {
        "klines": set(),
        "indexPriceKlines": set(),
    }
    trade_losses: set[tuple[str, int, str]] = set()
    with gzip.open(precision, "rt", encoding="utf-8") as rows:
        for line in rows:
            row = json.loads(line)
            if row["kind"] != "TD9_CONFIRMED" or row["algorithm"] != "simple":
                continue
            if row["rejected"]["V0"]:
                continue
            signal_key = (row["market"], row["confirmed_at"], row["side"])
            source_events[row["source"]].add(signal_key)
            replay = row["base"]
            if not replay:
                continue
            label = replay["label"]
            if row["source"] == "klines" and label["result"] == "loss":
                trade_losses.add(signal_key)
            if (
                row["source"] != "indexPriceKlines"
                or row["rejected"]["V3"]
                or not start <= replay["request"] < end
                or label["known"] >= end
            ):
                continue
            key = (replay["symbol"], replay["horizon"], replay["request"])
            previous = precision_index.get(key)
            if previous is None or replay["identity"] < previous[0]:
                precision_index[key] = (replay["identity"], label["result"])

    precision_counts: dict[str, Counter[str]] = {}
    for (symbol, horizon, _), (_, result) in precision_index.items():
        precision_counts.setdefault(f"{symbol}:{horizon}", Counter())[result] += 1

    trend_counts: dict[str, Counter[str]] = {}
    seen: set[str] = set()
    with gzip.open(trend, "rt", encoding="utf-8") as rows:
        for line in rows:
            row = json.loads(line)
            cue = row["signal"]
            if cue["score"] < 85 or row["id"] in seen:
                continue
            seen.add(row["id"])
            if start <= cue["generated"] < end and row["label"]["known"] < end:
                market = f"{cue['symbol']}:{cue['horizon']}"
                trend_counts.setdefault(market, Counter())[row["label"]["result"]] += 1

    return {
        "window": (start, end),
        "precision_index_v3": precision_counts,
        "trend_combined_85": trend_counts,
        "trade_simple_v0_losses": len(trade_losses),
        "trade_losses_without_same_time_index_signal": len(
            trade_losses - source_events["indexPriceKlines"]
        ),
        "trade_source_valid_setups": len(source_events["klines"]),
        "index_source_valid_setups": len(source_events["indexPriceKlines"]),
        "same_time_source_agreement": len(
            source_events["klines"] & source_events["indexPriceKlines"]
        ),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("precision", type=Path)
    parser.add_argument("trend", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(args.precision, args.trend), indent=2, sort_keys=True))

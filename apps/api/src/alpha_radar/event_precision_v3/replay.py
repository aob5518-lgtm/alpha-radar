from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from alpha_radar.event_precision.config import PUBLICATION_LAG, SPECS, SPLITS
from alpha_radar.event_precision.replay import END, dump, settle, split_at
from alpha_radar.event_precision.study import Study, direction, opportunity_id, rejected
from alpha_radar.event_precision.td9 import scan
from alpha_radar.event_precision_v2.replay import gzip_output
from alpha_radar.event_trend.pricing import FIDELITY, targets

from .analysis import Cue, agreement, analyze
from .archive import INDEX, SYMBOL, TRADE, load_inputs
from .features import market_regime, qualifying, trade_flow

VERSION = "event-precision-v3.predeclared.1"
PARENT = "77b578df0da5ba24527f396be4bd6d1fd8b0c5fb"
FREEZE = "bb234b93be86e9c8b426824c13a244be78004e70"
V2_MANIFEST_HASH = "a3e5681a1d45ea4d46cbd055a3a4a7e17d3fdcb290e5f2ad700138a91979b187"
SPEC = next(spec for spec in SPECS if spec.horizon == 30 and spec.trigger == "5m")
PERIODS = tuple(dict.fromkeys((SPEC.trigger, SPEC.structure, *SPEC.context)))


def jsonable(value: object) -> object:
    return json.loads(json.dumps(value, default=str))


def frozen_rows(path: Path) -> dict[str, dict[str, object]]:
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        rows = [json.loads(line) for line in stream]
    by_id = {row["id"]: row for row in rows}
    if len(rows) != 5_324 or len(by_id) != len(rows):
        raise ValueError("Frozen V2 opportunity population is incomplete or duplicated")
    return by_id


def run(archive: Path, v2: Path, output: Path) -> None:
    v2_manifest = (v2 / "SHA256SUMS").read_bytes()
    if hashlib.sha256(v2_manifest).hexdigest() != V2_MANIFEST_HASH:
        raise ValueError("Unexpected frozen V2 SHA256SUMS")
    frozen = {
        entry.split()[1]: entry.split()[0] for entry in v2_manifest.decode("ascii").splitlines()
    }
    input_names = ("inputs.json", "opportunities.ndjson.gz")
    for name in input_names:
        if hashlib.sha256((v2 / name).read_bytes()).hexdigest() != frozen[name]:
            raise ValueError(f"Frozen V2 artifact failed verification: {name}")
    baseline = frozen_rows(v2 / input_names[1])
    series, flows, coverage = load_inputs(archive, v2 / input_names[0])
    trades = {period: series[TRADE, period] for period in PERIODS}
    index = {period: series[INDEX, period] for period in PERIODS}
    grade_c_minutes = {bar.start: bar for bar in series[INDEX, "1m"].candles}
    index_study = Study(index, trades)
    index_candles = index["5m"].candles
    index_positions = {bar.end: i for i, bar in enumerate(index_candles)}
    index_frames = index_study.frames["5m"]
    cues: list[Cue] = []
    evidence_rows: dict[str, object] = {}
    for kind, study in ((TRADE, Study(trades, trades)), (INDEX, index_study)):
        trigger = study.prices["5m"]
        for event in scan(trigger, "simple", END):
            if event.status != "TD9_CONFIRMED":
                continue
            scope = split_at(event.at + PUBLICATION_LAG)
            if scope is None:
                continue
            split, cutoff = scope
            side, identity = direction(event), opportunity_id(trigger, SPEC, event, "simple")
            features = study.features(SPEC, event)
            rejection = rejected(features, study.frames["5m"][event.index], event.perfected)
            row, issue = settle(identity, event.at, SPEC, SYMBOL, side, grade_c_minutes, cutoff)
            previous = baseline.pop(identity)
            v3, context = not rejection["V3"], not rejection["V3_CONTEXT"]
            if (
                previous["source"] != kind
                or previous["split"] != split
                or previous["confirmed_at"] != event.at
                or previous["direction"] != side
                or previous["features"] != jsonable(asdict(features))
                or previous["immediate"] != (jsonable(asdict(row)) if row else None)
                or previous["immediate_issue"] != issue
                or previous["v1_rejections"]
                != jsonable({key: rejection[key] for key in ("V3", "V3_CONTEXT")})
            ):
                raise ValueError(f"Recomputed original opportunity differs from V2: {identity}")
            position = index_positions.get(event.at)
            regime = market_regime(
                index_candles, index_frames, position if position is not None else -1
            )
            flow = trade_flow(event.evidence, flows, event.at, event.side)
            cues.append(
                Cue(identity, kind, event.at, side, split, row, issue, v3, context, regime, flow)
            )
            evidence_rows[identity] = {
                "episode_at": event.start_at,
                "candles_td6_to_td9": [asdict(bar) for bar in event.evidence],
                "original_features": asdict(features),
                "original_rejections": {key: rejection[key] for key in ("V3", "V3_CONTEXT")},
            }
    if baseline:
        raise ValueError("Not all frozen V2 TD9 opportunities were independently recomputed")
    matches = agreement(cues)
    model_lists = {
        cue.identity: qualifying(
            cue.source == INDEX and cue.context,
            cue.regime.allows(cue.direction),
            cue.flow.base_pass,
            matches.get(cue.at) == "confirmed",
        )
        for cue in cues
    }
    output.mkdir(parents=True, exist_ok=False)
    with gzip_output(output / "opportunities.ndjson.gz") as stream:
        for cue in sorted(cues, key=lambda c: (c.at, c.source, c.identity)):
            request = cue.at + PUBLICATION_LAG
            target_open, target_expiry = targets(request, SPEC.horizon)
            proxy_open = (request // 60_000 + 1) * 60_000
            proxy_expiry = proxy_open + SPEC.horizon * 60_000
            dump(
                stream,
                {
                    **asdict(cue),
                    "evidence": evidence_rows[cue.identity],
                    "market_regime_pass": cue.regime.allows(cue.direction),
                    "agreement": matches[cue.at] if cue.context else "not_context_eligible",
                    "eligible": model_lists[cue.identity],
                    "times": {
                        "confirmed": cue.at,
                        "request": request,
                        "next_second_target_open": target_open,
                        "next_second_target_expiry": target_expiry,
                        "proxy_open": proxy_open,
                        "proxy_expiry": proxy_expiry,
                        "proxy_known": proxy_expiry + 60_000,
                        "reference_expiry": cue.at + SPEC.reference_seconds * 1_000,
                    },
                },
            )
    flow_rows = list(flows.values())
    write_json(
        output / "inputs.json",
        {
            "frozen_v2_head": PARENT,
            "frozen_v2_manifest_sha256": V2_MANIFEST_HASH,
            "frozen_v2_inputs": {name: frozen[name] for name in input_names},
            "native_archives": coverage,
            "flow_schema": {
                "source": "Binance USD-M BTCUSDT perpetual 5m klines",
                "row_count": len(flow_rows),
                "base_unit": "BTC",
                "quote_unit": "USDT",
                "timestamps": "UTC ms, inclusive archive close, exclusive normalized close",
                "first_open_ms": flow_rows[0].start,
                "last_close_ms": flow_rows[-1].end,
                "zero_base": sum(row.base == 0 for row in flow_rows),
                "zero_quote": sum(row.quote == 0 for row in flow_rows),
                "zero_trades": sum(row.trades == 0 for row in flow_rows),
                "timestamp_gaps_or_duplicates": 0,
                "ohlcv_alignment_errors": 0,
                "negative_or_taker_exceeds_total": 0,
                "official_docs": "https://github.com/binance/binance-public-data#klines",
            },
        },
    )
    write_json(
        output / "report.json",
        {
            "version": VERSION,
            "rules_commit": FREEZE,
            "fidelity": FIDELITY,
            "grade": "C",
            "split_ms": SPLITS,
            "baseline_recomputed": dict(Counter(cue.source for cue in cues)),
            "results": analyze(cues, matches, model_lists),
        },
    )


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, default=str, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Run the frozen Event Precision V3 historical study"
    )
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--v2", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.archive, args.v2, args.output)

"""Replay frozen signal decisions with separate decision and outcome clocks."""

import argparse
import gzip
import hashlib
import json
import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

CENT = Decimal(".01")
ZERO = Decimal(0)


def instant(value):
    return datetime.fromisoformat(value) if value else None


def encode(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(type(value))


def wilson(wins, size):
    if not size:
        return None
    z = 1.959963984540054
    p = wins / size
    center, margin = (
        p + z * z / (2 * size),
        z * math.sqrt((p * (1 - p) + z * z / (4 * size)) / size),
    )
    return [
        (center - margin) / (1 + z * z / size),
        (center + margin) / (1 + z * z / size),
    ]


def outcome(signal):
    price = signal.get("settled_price")
    if signal["result"] == "missing" and price is None:
        return "void"
    if signal["result"] in ("win", "loss") and price is not None and price > 0:
        reference = signal["reference_price"]
        if price == reference:
            return "loss"
        return (
            "win"
            if (price > reference) == (signal["direction"] == "higher")
            else "loss"
        )
    return None


def signals_and_clock(data, historical=False):
    rows = {}
    clock = defaultdict(list)
    bets = {b["event_signal_id"]: b for b in data["bets"]}
    cutoff = instant(data["as_of"])
    for signal in data["signals"]:
        signal = signal.copy()
        key = signal["id"]
        for field in ("reference_price", "settled_price"):
            if signal.get(field) is not None:
                signal[field] = Decimal(signal[field])
        for field in (
            "generated_at",
            "confirmed_at",
            "expires_at",
            "closed_trigger_ingested_at",
        ):
            signal[field] = instant(signal.get(field))
        created = instant(signal.get("decided_at"))
        available = instant(signal.get("settled_at"))
        paper = bets.get(key)
        # For a recorded order use its actual ledger settlement. Other outcomes use
        # persisted proxy publication plus the next assumed 20-second tick.
        settled = instant(paper["settled_at"]) if paper else None
        if not settled and available:
            settled = available if historical else available + timedelta(seconds=20)
        signal["known_at"] = settled
        signal["paper_id"] = paper["id"] if paper else key
        rows[key] = signal
        if created and created <= cutoff:
            clock[created].append(key)
        if settled and settled <= cutoff:
            clock[settled]
    return rows, clock


def replay(
    data,
    *,
    losses=None,
    minutes=None,
    shadow_wins=0,
    min_score=None,
    one_direction=False,
    prefer_score=False,
    eth_filter=None,
    historical=False,
):
    run = data["run"]
    cfg = run["settings_snapshot"]
    rows, clock = signals_and_clock(data, historical)
    balance = peak = initial = Decimal(run["starting_bankroll"])
    baseline = balance
    day = instant(run["started_at"]).date()
    end = instant(data["as_of"])
    active, path, settlements = {}, {}, []
    episodes, exposure = [], []
    overlapping_pairs = []
    current_episode = None
    shadow_key = None
    success_count = risk_count = losing = max_losing = 0
    cooldown = recovered_at = exposed_at = None
    drawdown = ZERO
    for at, keys in sorted(clock.items()):
        if at.date() > day:
            day, baseline = at.date(), balance
        due = [key for key in active if rows[key]["known_at"] == at]
        for key in sorted(
            due, key=lambda item: (rows[item]["expires_at"], rows[item]["paper_id"])
        ):
            item = active.pop(key)
            result = outcome(rows[key])
            if result is None:
                active[key] = item
                continue
            stake = item["stake"]
            pnl = (
                (stake * item["payout"]).quantize(CENT, rounding=ROUND_HALF_UP) - stake
                if result == "win"
                else -stake
                if result == "loss"
                else ZERO
            )
            item.update(settled_at=at, outcome=result, pnl=pnl)
            if item["reason"] == "shadow":
                shadow_key = None
                if result != "void":
                    success_count = success_count + 1 if result == "win" else 0
                if success_count >= shadow_wins:
                    current_episode["ended_at"] = recovered_at = at
                    risk_count = 0
                    current_episode = None
                continue
            item["bankroll_before"] = balance
            balance += pnl
            item["bankroll_after"] = balance
            peak = max(peak, balance)
            drawdown = max(drawdown, (peak - balance) / peak)
            settlements.append(item)
            if result == "win":
                losing = risk_count = 0
            elif result == "loss":
                losing += 1
                max_losing = max(max_losing, losing)
                if cooldown is None or at >= cooldown:
                    risk_count += 1
                    if risk_count >= (losses or cfg["max_consecutive_losses"]):
                        if shadow_wins and current_episode is None:
                            current_episode = {
                                "trigger_at": at,
                                "shadow_started_at": None,
                                "ended_at": None,
                            }
                            episodes.append(current_episode)
                            success_count = 0
                        elif not shadow_wins:
                            cooldown = at + timedelta(
                                minutes=minutes or cfg["cooldown_minutes"]
                            )
                            episodes.append({"trigger_at": at, "ended_at": cooldown})
                            recovered_at = cooldown
                            risk_count = 0
        normal = {
            key: item for key, item in active.items() if item["reason"] == "opened"
        }
        if current_episode and not normal and current_episode["shadow_started_at"] is None:
            current_episode["shadow_started_at"] = at
        if exposed_at and not normal:
            exposure.append((exposed_at, at))
            exposed_at = None
        # Only signals with the same generation time and observed decision tick
        # can compete by score. Previously opened positions stay unchanged.
        order = sorted(
            keys,
            key=lambda key: (
                rows[key]["generated_at"],
                -rows[key]["score"] if prefer_score else 0,
                key,
            ),
        )
        for key in order:
            signal = rows[key]
            requested = (
                Decimal(cfg["fixed_stake"])
                if cfg["stake_mode"] == "fixed"
                else balance * Decimal(cfg["stake_percent"]) / 100
            )
            stake = min(requested, balance * Decimal(".02")).quantize(
                CENT, rounding=ROUND_DOWN
            )
            reserved = sum((item["stake"] for item in normal.values()), ZERO)
            budget = baseline * Decimal(cfg["max_daily_loss_percent"]) / 100
            budget += min(ZERO, balance - baseline)
            same_direction = any(
                rows[k]["direction"] == signal["direction"] for k in normal
            )
            is_eth10 = signal["symbol"] == "ETHUSDT" and signal["horizon_minutes"] == 10
            reason = "opened"
            if signal["reason"] in ("invalid_signal", "simulation_paused"):
                reason = signal["reason"]
            elif (
                not signal["generated_at"]
                <= at
                < signal["confirmed_at"] + timedelta(seconds=90)
            ):
                reason = "signal_expired"
            elif signal.get("settled_at") and instant(signal["settled_at"]) <= at:
                reason = "signal_expired"
            elif signal["symbol"] not in cfg["markets"]:
                reason = "market_disabled"
            elif signal["horizon_minutes"] not in cfg["horizons"]:
                reason = "horizon_disabled"
            elif not signal["assessment"]["state"].startswith("STRONG_") and (
                shadow_wins or not cfg["allow_regular_signals"]
            ):
                reason = "signal_not_strong"
            elif signal["score"] < (min_score or cfg["minimum_score"]):
                reason = "score_below_threshold"
            elif is_eth10 and (
                eth_filter == "none"
                or eth_filter == "no_lower"
                and signal["direction"] == "lower"
                or eth_filter == "90"
                and signal["score"] < 90
            ):
                reason = "research_eth_filter"
            elif cooldown and at < cooldown:
                reason = "cooldown"
            elif any(
                (rows[k]["market_instrument_id"], rows[k]["horizon_minutes"])
                == (signal["market_instrument_id"], signal["horizon_minutes"])
                for k in normal
            ):
                reason = "existing_active_bet"
            elif len(normal) >= cfg["max_active_bets"]:
                reason = "max_active_bets"
            elif stake < CENT or stake > balance - reserved:
                reason = "insufficient_bankroll"
            elif (
                shadow_wins and recovered_at and signal["generated_at"] <= recovered_at
            ):
                reason = "predates_recovery"
            elif current_episode:
                if normal:
                    reason = "draining"
                elif signal["generated_at"] <= current_episode["shadow_started_at"]:
                    reason = "before_shadow"
                else:
                    reason = "shadow_busy" if shadow_key else "shadow"
            elif one_direction and same_direction:
                reason = "same_direction"
            elif budget < stake + reserved:
                reason = "daily_loss_limit"
            item = path[key] = {
                "id": key,
                "at": at,
                "reason": reason,
                "known_at": signal["known_at"],
                "observed_outcome": outcome(signal),
            }
            if reason not in ("opened", "shadow"):
                continue
            item.update(
                stake=stake, payout=Decimal(cfg[f"payout_{signal['horizon_minutes']}m"])
            )
            active[key] = item
            if reason == "shadow":
                shadow_key = key
            else:
                overlapping_pairs.extend((other, key) for other in normal)
                normal[key] = item
                exposed_at = exposed_at or at
    if exposed_at:
        exposure.append((exposed_at, end))
    opened = [v for v in path.values() if v["reason"] == "opened"]
    shadows = [v for v in path.values() if v["reason"] == "shadow"]
    wins = sum(item["outcome"] == "win" for item in settlements)
    losses_total = sum(item["outcome"] == "loss" for item in settlements)
    profit = sum((max(ZERO, item["pnl"]) for item in settlements), ZERO)
    loss = sum((min(ZERO, item["pnl"]) for item in settlements), ZERO)
    turnover = sum((item["stake"] for item in settlements), ZERO)
    recovered = [
        episode["ended_at"]
        for episode in episodes
        if episode["ended_at"] and episode["ended_at"] < end
    ]
    recovery_orders = []
    for at in recovered:
        next_trigger = next(
            (e["trigger_at"] for e in episodes if e["trigger_at"] > at), end
        )
        recovery_orders.append([o for o in opened if at <= o["at"] < next_trigger][:3])
    first = Counter(
        part[0].get("outcome", "pending") for part in recovery_orders if part
    )
    first_three = Counter(
        o.get("outcome", "pending") for part in recovery_orders for o in part
    )
    skipped = Counter(
        v["observed_outcome"] or "unknown"
        for v in path.values()
        if v["reason"] not in ("opened", "signal_not_strong")
    )
    return {
        "opened": len(opened),
        "shadow_orders": len(shadows),
        "shadow_outcomes": dict(Counter(v.get("outcome", "pending") for v in shadows)),
        "wins": wins,
        "losses": losses_total,
        "voids": len(settlements) - wins - losses_total,
        "win_rate": wins / (wins + losses_total) if wins + losses_total else None,
        "wilson95": wilson(wins, wins + losses_total),
        "net_pnl": balance - initial,
        "balance": balance,
        "roi": (balance - initial) / initial,
        "turnover_roi": (balance - initial) / turnover if turnover else None,
        "profit_factor": profit / -loss if loss else None,
        "max_drawdown": drawdown.quantize(Decimal(".0000000001")),
        "max_streak": max_losing,
        "average_pnl": (balance - initial) / len(settlements) if settlements else None,
        "triggers": len(episodes),
        "recovered": len(recovered),
        "blocked_seconds": sum(
            (min(e["ended_at"] or end, end) - e["trigger_at"]).total_seconds()
            for e in episodes
        ),
        "exposed_seconds": sum(
            (right - left).total_seconds() for left, right in exposure
        ),
        "skipped_outcomes": dict(skipped),
        "post_recovery_first": dict(first),
        "post_recovery_first_three": dict(first_three),
        "paths": list(path.values()),
        "episodes": episodes,
        "overlap_pairs": overlapping_pairs,
        "settlement_order": [o["id"] for o in settlements],
    }


def archive_input(path, settings):
    with gzip.open(path, "rt") as source:
        raw = json.load(source, parse_float=Decimal)
    signals = []
    for report in raw["reports"]:
        for row in report["observations"]:
            assessment = row["assessment"]
            if not assessment["state"].startswith("STRONG_"):
                continue
            at = assessment["as_of"]
            signal_id = str(
                uuid5(NAMESPACE_URL, f"{report['symbol']}:{report['horizon']}:{at}")
            )
            signals.append(
                {
                    "id": signal_id,
                    "symbol": report["symbol"],
                    "horizon_minutes": report["horizon"],
                    "market_instrument_id": report["market_instrument_id"],
                    "direction": assessment["direction"],
                    "score": assessment["score"],
                    "assessment": assessment,
                    "confirmed_at": at,
                    "generated_at": at,
                    "decided_at": at,
                    "expires_at": row["expiry"],
                    "settled_at": row["expiry"],
                    "reference_price": row["reference_price"],
                    "settled_price": row["settled_price"],
                    "result": row["result"],
                    "reason": None,
                }
            )
    return {
        "as_of": raw["end"],
        "signals": signals,
        "bets": [],
        "run": {
            "started_at": raw["start"],
            "settings_snapshot": settings,
            "starting_bankroll": settings["starting_bankroll"],
        },
    }


def reconcile(data, baseline):
    paths = {o["id"]: o for o in baseline["paths"]}
    differences = []
    for s in data["signals"]:
        if s["decided_at"] and paths[s["id"]]["reason"] != s["reason"]:
            differences.append(
                [s["id"], "reason", s["reason"], paths[s["id"]]["reason"]]
            )
    for bet in data["bets"]:
        p = paths[bet["event_signal_id"]]
        for actual, simulated in (
            ("virtual_stake", "stake"),
            ("net_pnl", "pnl"),
            ("bankroll_after", "bankroll_after"),
        ):
            if bet[actual] is not None and Decimal(bet[actual]) != p.get(simulated):
                differences.append([bet["id"], actual, bet[actual], p.get(simulated)])
        for actual, simulated in (
            ("bet_created_at", "at"),
            ("settled_at", "settled_at"),
        ):
            if instant(bet[actual]) != p.get(simulated):
                differences.append([bet["id"], actual, bet[actual], p.get(simulated)])
        if bet["status"] != p.get("outcome", "active"):
            differences.append([bet["id"], "status", bet["status"], p.get("outcome")])
    for field, value in (
        ("current_bankroll", baseline["balance"]),
        ("max_drawdown", baseline["max_drawdown"]),
    ):
        if Decimal(data["run"][field]) != value:
            differences.append([field, data["run"][field], value])
    if instant(data["run"]["cooldown_until"]) != (
        baseline["episodes"][-1]["ended_at"] if baseline["episodes"] else None
    ):
        differences.append(
            ["cooldown_until", data["run"]["cooldown_until"], baseline["episodes"]]
        )
    if [
        b["event_signal_id"]
        for b in data["bets"]
        if b["settlement_sequence"] is not None
    ] != baseline["settlement_order"]:
        differences.append(["settlement_order"])
    return differences


def cross_sections(data, baseline):
    rows = {s["id"]: s for s in data["signals"]}
    paths = {p["id"]: p for p in baseline["paths"]}
    groups = defaultdict(Counter)
    overlap = defaultdict(Counter)
    overlap_orders = defaultdict(set)
    cutoff = instant(data["as_of"])
    for left, right in baseline["overlap_pairs"]:
        a, b = rows[left], rows[right]
        side = "same" if a["direction"] == b["direction"] else "opposite"
        if a["symbol"] == b["symbol"] and (
            side != "same" or a["horizon_minutes"] == b["horizon_minutes"]
        ):
            continue
        group = (
            f"{'same_market' if a['symbol'] == b['symbol'] else 'cross_market'}:{side}"
        )
        outcomes = "/".join(
            sorted(paths[k].get("outcome", "pending") for k in (left, right))
        )
        overlap[group][outcomes] += 1
        overlap[group]["pair_pnl"] += sum(
            (paths[k].get("pnl", ZERO) for k in (left, right)), ZERO
        )
        first, second = paths[left], paths[right]
        overlap_end = min(
            first.get("settled_at", cutoff), second.get("settled_at", cutoff)
        )
        seconds = max(0, (overlap_end - second["at"]).total_seconds())
        exposure = first["stake"] + second["stake"]
        overlap[group]["pair_exposure_seconds"] += seconds
        overlap[group]["peak_pair_stake"] = max(
            overlap[group]["peak_pair_stake"], exposure
        )
        overlap_orders[group].update((left, right))
    for group, ids in overlap_orders.items():
        peak = balance = Decimal(data["run"]["starting_bankroll"])
        drawdown = ZERO
        for key in baseline["settlement_order"]:
            if key in ids:
                balance += paths[key]["pnl"]
                peak = max(peak, balance)
                drawdown = max(drawdown, (peak - balance) / peak)
        overlap[group]["deduplicated_orders"] = len(ids)
        overlap[group]["cohort_drawdown"] = drawdown
    overlap_keys = {
        k
        for pair in baseline["overlap_pairs"]
        for k in pair
        if rows[pair[0]]["symbol"] != rows[pair[1]]["symbol"]
        and rows[pair[0]]["direction"] == rows[pair[1]]["direction"]
    }
    for item in baseline["paths"]:
        if item["reason"] != "opened":
            continue
        s = rows[item["id"]]
        a = s["assessment"]
        hour = (instant(s["generated_at"]).hour + 8) % 24
        score = "85–89" if s["score"] < 90 else "90–94" if s["score"] < 95 else "95–100"
        labels = {
            "market_direction": f"{s['symbol']}:{s['horizon_minutes']}:{s['direction']}",
            "regime": a.get("regime") or "unknown",
            "score": score,
            "utc8_quarter": hour // 6,
            "cross_market_same_direction": item["id"] in overlap_keys,
            **(a.get("evidence") or {}),
        }
        for label, value in labels.items():
            for scope in ("all", labels["market_direction"]):
                count = groups[f"{scope}:{label}:{value}"]
                count[item.get("outcome", "pending")] += 1
                count["net_pnl"] += item.get("pnl", ZERO)
    return {"observed_groups": groups, "observed_overlap": overlap}


def compare(data, historical=False):
    variants = {
        "A": {},
        "B": {"losses": 2, "minutes": 120},
        "C": {"losses": 2, "shadow_wins": 1},
        "D": {"losses": 2, "shadow_wins": 2},
        "F": {"one_direction": True},
        "G": {"one_direction": True, "prefer_score": True},
        "score_90": {"min_score": 90},
        "score_95": {"min_score": 95},
        "eth_no_lower": {"eth_filter": "no_lower"},
        "eth_none": {"eth_filter": "none"},
        "eth_90": {"eth_filter": "90"},
    }
    results = {
        name: replay(data, historical=historical, **params)
        for name, params in variants.items()
    }
    return {
        "as_of": data["as_of"],
        "from": data["run"]["started_at"],
        "frozen_strong": sum(
            s["assessment"]["state"].startswith("STRONG_") for s in data["signals"]
        ),
        "baseline_differences": None if historical else reconcile(data, results["A"]),
        "variants": results,
        **cross_sections(data, results["A"]),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    raw = args.input.read_bytes()
    data = json.loads(raw, parse_float=Decimal)
    report = {
        "production": compare(data),
        "source_sha256": hashlib.sha256(raw).hexdigest(),
    }
    if args.archive:
        archive = archive_input(args.archive, data["run"]["settings_snapshot"])
        report["historical"] = compare(archive, historical=True)
        report["archive_sha256"] = hashlib.sha256(args.archive.read_bytes()).hexdigest()
    args.output.write_text(
        json.dumps(report, default=encode, ensure_ascii=False, indent=2) + "\n"
    )
    if report["production"]["baseline_differences"]:
        raise SystemExit(
            "Baseline reconciliation differs. Inspect the report before interpreting variants."
        )


if __name__ == "__main__":
    main()

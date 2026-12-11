"""Closed-bar signals and conservative nominal-exposure taker research engine."""

from __future__ import annotations

import bisect
import csv
import math
import random
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from data import END, timestamp

D = Decimal
Q = D("0.00000001")
NY = ZoneInfo("America/New_York")
CONFIG_HASH = "63ddbd78feb443f3d5be5e1fae797395426156827aa25c560f3ce35088c872d6"
COST_ERRATUM_HASH = "16085e9697868e0a68d280ac0fbd310f1804ed2e4bc4dd9f237c69372ea4c3d4"
RESEARCH_START = timestamp("2026-01-06T00:00:00Z")
PROMO = timestamp("2026-03-31T02:00:00Z")
EARLY_PROMO = timestamp("2026-02-04T02:00:00Z")
MAX_HOLD = {"G1": 1440, "G2": 720, "G3": 360}
BOUNDARIES = [
    timestamp(s)
    for s in (
        "2026-01-30T12:15:00Z",
        "2026-01-30T18:15:00Z",
        "2026-02-04T02:00:00Z",
        "2026-03-31T02:00:00Z",
        "2026-05-08T21:00:00Z",
        "2026-07-16T08:00:00Z",
        "2026-12-03T03:30:00Z",
    )
]


@dataclass(slots=True)
class Bar:
    t: int
    o: float
    h: float
    lo: float
    c: float
    v: float


@dataclass(slots=True)
class Feature:
    fast: float = math.nan
    slow: float = math.nan
    atr: float = math.nan
    tr50: float = math.nan
    er: float = math.nan
    z: float = math.nan
    hi20: float = math.nan
    lo20: float = math.nan
    hi8: float = math.nan
    lo8: float = math.nan
    higher_low: bool = False
    lower_high: bool = False


@dataclass(slots=True)
class Candidate:
    t: int
    side: int
    atr: float
    structure: float


@dataclass(slots=True)
class Position:
    entry_t: int
    signal_t: int
    side: int
    quantity: Decimal
    requested_quantity: Decimal
    entry: Decimal
    stop: float
    target: float
    initial_stop: float
    risk_budget: Decimal
    theoretical_risk: Decimal
    entry_fee: Decimal
    entry_bnb: Decimal
    funding: Decimal
    reference: Decimal
    best: float
    deadline: int
    pending_exit: int
    pending_reason: str
    structure: float
    data_affected: bool = False


def read_bars(path: Path) -> list[Bar]:
    with path.open() as f:
        return [
            Bar(
                int(r["open_time"]),
                *(float(r[k]) for k in ["open", "high", "low", "close", "volume"]),
            )
            for r in csv.DictReader(f)
        ]


def features(bars: list[Bar], minutes: int) -> list[Feature]:
    result: list[Feature] = []
    closes: list[float] = []
    trs: list[float] = []
    fast = slow = math.nan
    segment = 0
    for i, b in enumerate(bars):
        if i == 0 or b.t - bars[i - 1].t != minutes * 60000:
            closes = []
            trs = []
            fast = slow = math.nan
            segment = i
        prev = closes[-1] if closes else b.o
        closes.append(b.c)
        trs.append(max(b.h - b.lo, abs(b.h - prev), abs(b.lo - prev)))
        n = len(closes)
        if n == 20:
            fast = statistics.mean(closes)
        elif n > 20:
            fast = fast + 2 / 21 * (b.c - fast)
        if n == 50:
            slow = statistics.mean(closes)
        elif n > 50:
            slow = slow + 2 / 51 * (b.c - slow)
        f = Feature(fast=fast, slow=slow)
        if n >= 15:
            f.atr = statistics.mean(trs[-14:])
        if n >= 51:
            f.tr50 = statistics.mean(trs[-50:])
        if n >= 21:
            window = closes[-21:]
            den = sum(abs(v - u) for u, v in zip(window, window[1:], strict=False))
            f.er = abs(window[-1] - window[0]) / den if den else 0
            sd = statistics.pstdev(closes[-20:])
            f.z = (b.c - statistics.mean(closes[-20:])) / sd if sd else 0
            prior = bars[i - 20 : i]
            f.hi20 = max(x.h for x in prior)
            f.lo20 = min(x.lo for x in prior)
        if i - segment >= 8:
            prior = bars[i - 8 : i]
            f.hi8 = max(x.h for x in prior)
            f.lo8 = min(x.lo for x in prior)
            f.higher_low = min(x.lo for x in bars[i - 3 : i + 1]) > min(
                x.lo for x in bars[i - 7 : i - 3]
            )
            f.lower_high = max(x.h for x in bars[i - 3 : i + 1]) < max(
                x.h for x in bars[i - 7 : i - 3]
            )
        result.append(f)
    return result


class Market:
    def __init__(self, directory: Path) -> None:
        self.bars = read_bars(directory / "klines.csv")
        self.times = [b.t for b in self.bars]
        self.time_set = set(self.times)
        self.days = [datetime.fromtimestamp(t / 1000, UTC).strftime("%Y-%m-%d") for t in self.times]
        self.higher = {
            m: read_bars(directory / f"trade_{s}.csv")
            for m, s in [(5, "5m"), (15, "15m"), (60, "1h"), (240, "4h")]
        }
        self.ends = {m: [b.t + m * 60000 for b in v] for m, v in self.higher.items()}
        self.ind = {m: features(v, m) for m, v in self.higher.items()}
        with (directory / "funding.csv").open() as f:
            self.funding = {int(r["event_time"]): D(r["rate"]) for r in csv.DictReader(f)}
        observed = {t // 60000 * 60000 for t in self.funding}
        self.missing_funding = [
            t for t in range(timestamp("2026-01-01T00:00:00Z"), END, 14400000) if t not in observed
        ]
        self.settlements: dict[int, list[tuple[int, Decimal]]] = defaultdict(list)
        for t, rate in self.funding.items():
            self.settlements[t // 60000 * 60000].append((t, rate))

    def context(self, m: int, t: int) -> tuple[Bar, Feature, int] | None:
        i = bisect.bisect_right(self.ends[m], t) - 1
        if i < 0 or t - self.ends[m][i] >= m * 60000:
            return None
        return self.higher[m][i], self.ind[m][i], i

    def candidate(self, t: int, side: int) -> Candidate | None:
        ctx = self.context(15, t)
        if ctx is None:
            return None
        _, f, _ = ctx
        if not math.isfinite(f.atr) or f.atr <= 0:
            return None
        return Candidate(t, side, f.atr, f.lo8 if side > 0 else f.hi8)


def signals(m: Market, strategy: str) -> list[Candidate]:
    result: list[Candidate] = []
    for t in m.ends[5]:
        if not RESEARCH_START <= t < END:
            continue
        c5 = m.context(5, t)
        c15 = m.context(15, t)
        c60 = m.context(60, t)
        c240 = m.context(240, t)
        if c5 is None or c15 is None or c60 is None or c240 is None:
            continue
        b5, f5, _ = c5
        b15, f15, j = c15
        _, f60, _ = c60
        _, f240, _ = c240
        side = 0
        if strategy == "G1":
            if (
                f60.fast > f60.slow
                and f240.fast > f240.slow
                and f15.higher_low
                and b5.lo <= f5.fast + 0.25 * f15.atr
                and b5.c > max(f5.fast, b5.o)
            ):
                side = 1
            elif (
                f60.fast < f60.slow
                and f240.fast < f240.slow
                and f15.lower_high
                and b5.h >= f5.fast - 0.25 * f15.atr
                and b5.c < min(f5.fast, b5.o)
            ):
                side = -1
        elif strategy == "G2" and t % 900000 == 0 and j > 0:
            previous = m.ind[15][j - 1]
            if previous.atr <= 0.8 * previous.tr50:
                if b15.c > f15.hi20 and f60.fast > f60.slow:
                    side = 1
                elif b15.c < f15.lo20 and f60.fast < f60.slow:
                    side = -1
        elif strategy == "G3" and f15.er <= 0.25:
            if f15.z <= -2 and b5.c > b5.o:
                side = 1
            elif f15.z >= 2 and b5.c < b5.o:
                side = -1
        if side:
            candidate = m.candidate(t, side)
            if candidate is not None:
                result.append(candidate)
    return result


def randomized(m: Market, candidates: list[Candidate], strategy: str) -> list[Candidate]:
    rng = random.Random(20261206 + int(strategy[1]))
    grouped: dict[str, list[int]] = defaultdict(list)
    for c in candidates:
        grouped[datetime.fromtimestamp(c.t / 1000, UTC).strftime("%Y-%m")].append(c.side)
    grids: dict[str, list[int]] = defaultdict(list)
    for t in m.ends[5]:
        if RESEARCH_START <= t < END:
            grids[datetime.fromtimestamp(t / 1000, UTC).strftime("%Y-%m")].append(t)
    result: list[Candidate] = []
    for month, sides in grouped.items():
        times = rng.sample(grids[month], min(len(sides), len(grids[month])))
        rng.shuffle(sides)
        for t, side in zip(times, sides, strict=False):
            candidate = m.candidate(t, side)
            if candidate:
                result.append(candidate)
    return sorted(result, key=lambda c: c.t)


def session(t: int, mode: str) -> bool:
    dt = datetime.fromtimestamp(t / 1000, UTC)
    if mode == "weekend_diagnostic":
        return dt.weekday() >= 5
    local = dt.astimezone(NY)
    wd = local.weekday()
    h = local.hour
    return (wd < 4 and h != 17) or (wd == 4 and h < 17) or (wd == 6 and h >= 18)


def fee_rate(scenario: str, t: int) -> Decimal:
    if scenario in ("A", "D") or t < EARLY_PROMO:
        return D("0.0005")
    if t < PROMO:
        return D("0.00025") if scenario == "B" else D("0.000225")
    return D("0.0004") if scenario == "B" else D("0.00036")


def adverse_fill(reference: float, side: int, scenario: str, stop: bool = False) -> Decimal:
    bp = 1 + (30 if scenario == "D" else 2) + (50 if scenario == "D" and stop else 0)
    value = D(str(reference)) * (1 + D(side) * D(bp) / 10000)
    return (value / D("0.01")).to_integral_value(
        rounding=ROUND_CEILING if side > 0 else ROUND_FLOOR
    ) * D("0.01")


def close_position(
    p: Position,
    reference: float,
    t: int,
    reason: str,
    scenario: str,
    cash: Decimal,
    prev_volume: float,
) -> tuple[Decimal, dict[str, object]]:
    price = adverse_fill(reference, -p.side, scenario, reason in ("stop", "cap", "gap_data_stop"))
    exit_fee = (p.quantity * price * fee_rate(scenario, t)).quantize(Q)
    bnb = (
        (p.quantity * price * D("0.00002")).quantize(Q)
        if scenario == "C" and t >= EARLY_PROMO
        else D(0)
    )
    gross = (D(p.side) * p.quantity * (price - p.entry)).quantize(Q)
    new_cash = cash + gross - exit_fee - bnb
    net = gross - p.entry_fee - exit_fee - p.entry_bnb - bnb - p.funding
    reference_gross = D(p.side) * p.quantity * (D(str(reference)) - p.reference)
    execution_cost = (reference_gross - gross).quantize(Q)
    record: dict[str, object] = {
        "signal_t": p.signal_t,
        "entry_t": p.entry_t,
        "exit_t": t,
        "exit_time_precision": "minute_path_unknown"
        if reason in ("stop", "target", "cap")
        else "modeled_boundary",
        "exit_minute_end": t // 60000 * 60000 + 59999,
        "side": p.side,
        "quantity": str(p.quantity),
        "requested_quantity": str(p.requested_quantity),
        "partial_entry": p.quantity < p.requested_quantity,
        "entry": str(p.entry),
        "exit": str(price),
        "reference_entry": str(p.reference),
        "reference_exit": str(reference),
        "initial_stop": p.initial_stop,
        "theoretical_stop_risk": str(p.theoretical_risk),
        "risk_budget": str(p.risk_budget),
        "gross_reference_pnl": str(reference_gross.quantize(Q)),
        "gross_fill_pnl": str(gross),
        "execution_cost": str(execution_cost),
        "fees": str(p.entry_fee + exit_fee),
        "bnb_cost": str(p.entry_bnb + bnb),
        "funding_cost": str(p.funding),
        "net_pnl": str(net),
        "net_R": float(net / p.theoretical_risk),
        "reason": reason,
        "holding_minutes": (t - p.entry_t) / 60000,
        "cash_after": str(new_cash),
        "actual_loss_exceeds_theoretical_stop": -net > p.theoretical_risk,
        "data_affected": p.data_affected,
        "exit_capacity_flag": float(p.quantity) > max(prev_volume, 0) * 0.001,
        "pre_exit_notional_equity_ratio": float(
            p.quantity
            * D(str(reference))
            / max(cash + D(p.side) * p.quantity * (D(str(reference)) - p.entry), D("0.00000001"))
        ),
        "config_sha256": CONFIG_HASH,
        "cost_erratum_sha256": COST_ERRATUM_HASH,
    }
    if abs((cash + gross - exit_fee - bnb) - new_cash) > Q:
        raise AssertionError("Cash reconciliation")
    return new_cash, record


def update_closed_minute(m: Market, p: Position, b: Bar, exit_mode: str) -> None:
    """Only completed data; any new stop/exit becomes effective after this minute."""
    if p.pending_reason in ("gap_data_stop", "data_gap_exit"):
        return
    ctx = m.context(15, b.t + 60000)
    if exit_mode == "atr_trailing" and ctx and math.isfinite(ctx[1].atr):
        p.best = max(p.best, b.h) if p.side > 0 else min(p.best, b.lo)
        trail = p.best - p.side * 2 * ctx[1].atr
        p.stop = max(p.stop, trail) if p.side > 0 else min(p.stop, trail)
    if exit_mode == "structure" and ctx and (b.t + 60000) % 900000 == 0:
        last, f, _ = ctx
        if (p.side > 0 and last.c < f.lo8) or (p.side < 0 and last.c > f.hi8):
            p.pending_exit = b.t + 120000
            p.pending_reason = "structure"


def simulate(
    m: Market,
    candidates: list[Candidate],
    strategy: str,
    exit_mode: str,
    scenario: str,
    session_mode: str,
    start: int = RESEARCH_START,
    end: int = END,
) -> dict[str, object]:
    cash = D("10000")
    position: Position | None = None
    ledger: list[dict[str, object]] = []
    rejected: Counter[str] = Counter()
    daily: dict[str, float] = {}
    peak = 10000.0
    max_dd = 0.0
    util = 0.0
    held = 0
    violations = 0
    schedule = {c.t + 60000: c for c in candidates if start <= c.t < end}
    raw = len(schedule)
    lookahead = MAX_HOLD[strategy] * 60000
    begin = bisect.bisect_left(m.times, start)
    finish = bisect.bisect_left(m.times, end)
    previous_t = -1
    last_valid: Bar | None = None
    for i in range(begin, finish):
        b = m.bars[i]
        t = b.t
        candidate = schedule.get(t)
        prev_volume = m.bars[i - 1].v if i > 0 and m.bars[i - 1].t == t - 60000 else 0
        busy_at_open = position is not None
        if position is not None:
            p = position
            if previous_t >= 0 and t - previous_t != 60000:
                p.data_affected = True
                p.pending_exit = t
                p.pending_reason = "data_gap_exit"
            # Actual settlements, including small millisecond offsets, belong to incumbent position.
            for event, rate in m.settlements.get(t, []):
                if event >= p.entry_t:
                    signed = D(p.side) * rate
                    if scenario == "D":
                        signed = max(signed, D("0.001"))
                    cost = (p.quantity * D(str(b.o)) * signed).quantize(Q)
                    cash -= cost
                    p.funding += cost
            reason = ""
            reference = b.o
            cap = (
                (float(cash) + float(p.quantity * p.entry)) / (2 * float(p.quantity))
                if p.side < 0
                else math.inf
            )
            if b.v > 0:
                if p.side > 0 and cash < p.quantity * p.entry:
                    reason = "cap"
                elif p.side < 0 and b.h >= cap:
                    reason = "cap"
                    reference = max(b.o, cap)
                stop_hit = b.lo <= p.stop if p.side > 0 else b.h >= p.stop
                target_hit = b.h >= p.target if p.side > 0 else b.lo <= p.target
                if stop_hit:
                    stop_ref = min(b.o, p.stop) if p.side > 0 else max(b.o, p.stop)
                    if (
                        not reason
                        or (p.side > 0 and stop_ref < reference)
                        or (p.side < 0 and stop_ref > reference)
                    ):
                        reason = "stop"
                        reference = stop_ref
                if not reason and t >= p.pending_exit and p.pending_exit:
                    reason = p.pending_reason
                    reference = (
                        (min(b.o, p.stop) if p.side > 0 else max(b.o, p.stop))
                        if reason == "gap_data_stop"
                        else b.o
                    )
                if not reason and t >= p.deadline:
                    reason = "time"
                    reference = b.o
                if not reason and exit_mode == "fixed_rr" and target_hit:
                    reason = "target"
                    reference = p.target  # No favorable gap benefit.
            if b.v == 0:
                if (p.side > 0 and b.lo <= p.stop) or (p.side < 0 and b.h >= p.stop):
                    p.pending_exit = t + 60000
                    p.pending_reason = "gap_data_stop"
                    p.data_affected = True
            if reason:
                cash, record = close_position(p, reference, t, reason, scenario, cash, prev_volume)
                if reason == "cap":
                    violations += 1
                ledger.append(record)
                position = None
            else:
                held += 1
                equity = float(cash) + p.side * float(p.quantity) * (b.c - float(p.entry))
                util += float(p.quantity) * b.c / max(equity, 1e-9)
                worst = float(cash) + p.side * float(p.quantity) * (
                    (b.lo if p.side > 0 else b.h) - float(p.entry)
                )
                worst -= float(p.quantity) * b.c * float(fee_rate(scenario, t))
                max_dd = max(max_dd, (peak - worst) / peak)
                update_closed_minute(m, p, b, exit_mode)
        if candidate is not None:
            if busy_at_open:
                rejected["position_busy"] += 1
            elif not session(candidate.t, session_mode):
                rejected["session"] += 1
            elif candidate.t + lookahead + 60000 >= end:
                rejected["boundary_horizon"] += 1
            elif b.v <= 0 or prev_volume <= 0:
                rejected["zero_volume_or_missing_previous"] += 1
            elif candidate.t - 60000 not in m.time_set:
                rejected["missing_decision_close"] += 1
            elif any(t <= x <= t + lookahead for x in m.missing_funding):
                rejected["unknown_funding_horizon"] += 1
            elif candidate.atr * 1.5 / m.bars[
                bisect.bisect_left(m.times, candidate.t) - 1
            ].c < 2 * (2 * (0.0005 + 0.0003)):
                rejected["cost_ineligible"] += 1
            else:
                side = candidate.side
                entry = adverse_fill(b.o, side, scenario)
                distance = D(str(1.5 * candidate.atr))
                risk = cash * D("0.0025")
                requested = min(risk / distance, cash * D("0.95") / entry)
                requested = (requested / D("0.001")).to_integral_value(rounding=ROUND_FLOOR) * D(
                    "0.001"
                )
                qty = min(requested, D(str(prev_volume)) * D("0.001"))
                qty = (qty / D("0.001")).to_integral_value(rounding=ROUND_FLOOR) * D("0.001")
                if qty <= 0 or qty * entry < D("5"):
                    rejected["quantity_or_min_notional"] += 1
                else:
                    entry_fee = (qty * entry * fee_rate(scenario, t)).quantize(Q)
                    bnb = (
                        (qty * entry * D("0.00002")).quantize(Q)
                        if scenario == "C" and t >= EARLY_PROMO
                        else D(0)
                    )
                    cash -= entry_fee + bnb
                    position = Position(
                        t,
                        candidate.t,
                        side,
                        qty,
                        requested,
                        entry,
                        float(entry - side * distance),
                        float(entry + side * 2 * distance),
                        float(entry - side * distance),
                        risk,
                        qty * distance,
                        entry_fee,
                        bnb,
                        D(0),
                        D(str(b.o)),
                        float(entry),
                        t + lookahead,
                        0,
                        "",
                        candidate.structure,
                    )
                    # Entry-bar stop/target must be evaluated; pessimistic stop first, not skipped.
                    p = position
                    for event, rate in m.settlements.get(t, []):
                        if event > t:
                            signed = D(side) * rate
                            if scenario == "D":
                                signed = max(signed, D("0.001"))
                            cost = (qty * D(str(b.o)) * signed).quantize(Q)
                            cash -= cost
                            p.funding += cost
                    stop_hit = b.lo <= p.stop if side > 0 else b.h >= p.stop
                    target_hit = b.h >= p.target if side > 0 else b.lo <= p.target
                    cap = (float(cash) + float(qty * entry)) / (2 * float(qty))
                    cap_hit = b.h >= cap if side < 0 else cash < qty * entry
                    if stop_hit or cap_hit or (exit_mode == "fixed_rr" and target_hit):
                        reason = "stop" if stop_hit else "cap" if cap_hit else "target"
                        ref = (
                            (min(b.o, p.stop) if side > 0 else max(b.o, p.stop))
                            if stop_hit
                            else p.target
                        )
                        if cap_hit:
                            cap_ref = max(b.o, cap) if side < 0 else b.o
                            if not stop_hit or side * cap_ref < side * ref:
                                ref, reason = cap_ref, "cap"
                            violations += 1
                        cash, record = close_position(
                            p, ref, t, reason, scenario, cash, prev_volume
                        )
                        ledger.append(record)
                        position = None
                    else:
                        held += 1
                        eq = float(cash) + side * float(qty) * (b.c - float(entry))
                        util += float(qty) * b.c / max(eq, 1e-9)
                        worst = float(cash) + side * float(qty) * (
                            (b.lo if side > 0 else b.h) - float(entry)
                        )
                        max_dd = max(max_dd, (peak - worst) / peak)
                        update_closed_minute(m, p, b, exit_mode)
        if b.v > 0:
            last_valid = b
        equity = float(cash) + (
            position.side * float(position.quantity) * (b.c - float(position.entry))
            if position
            else 0
        )
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak)
        daily[m.days[i]] = equity
        previous_t = t
    # Missing scheduled minute is a rejection, never a synthetic execution.
    executed_grid = set(m.times[begin:finish])
    rejected["missing_execution_minute"] += sum(t not in executed_grid for t in schedule)
    if position is not None and last_valid is not None:
        if last_valid.t < m.bars[finish - 1].t:
            raise ValueError("Unsettled terminal position: final minutes have no execution volume")
        cash, record = close_position(
            position,
            last_valid.c,
            last_valid.t + 59999,
            "end_of_data",
            scenario,
            cash,
            last_valid.v,
        )
        ledger.append(record)
        max_dd = max(max_dd, (peak - float(cash)) / peak)
        daily[datetime.fromtimestamp(last_valid.t / 1000, UTC).strftime("%Y-%m-%d")] = float(cash)
    if abs(D("10000") + sum((D(str(r["net_pnl"])) for r in ledger), D(0)) - cash) > D("0.000001"):
        raise AssertionError("Trade-level net PnL does not reconcile to cash")
    return {
        "strategy": strategy,
        "exit": exit_mode,
        "cost": scenario,
        "session": session_mode,
        "raw_opportunities": raw,
        "trades": ledger,
        "rejected": dict(rejected),
        "final_equity": str(cash),
        "max_drawdown": max_dd,
        "held_minutes": held,
        "average_utilization_when_held": util / held if held else 0,
        "average_utilization_full_window": util / max(finish - begin, 1),
        "cap_exits": violations,
        "daily_equity": daily,
    }

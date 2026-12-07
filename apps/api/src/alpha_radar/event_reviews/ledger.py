from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import cast

from alpha_radar.event_reviews.periods import LOCAL, Window, days_in, midnight
from alpha_radar.event_reviews.schemas import Calendar, CalendarRow, Group, Performance, Point
from alpha_radar.event_simulator.models import SimulationBet

ZERO = Decimal(0)
ONE = Decimal(1)
PRECISION = Decimal("0.0000000001")
Z_95 = Decimal("1.959963984540054")


def ratio(numerator: Decimal | int, denominator: Decimal | int) -> Decimal | None:
    return (Decimal(numerator) / denominator).quantize(PRECISION) if denominator else None


def wilson(wins: int, count: int) -> tuple[Decimal, Decimal] | None:
    if not count:
        return None
    rate = Decimal(wins) / count
    scale = ONE + Z_95**2 / count
    center = (rate + Z_95**2 / (2 * count)) / scale
    radius = Z_95 * (rate * (ONE - rate) / count + Z_95**2 / (4 * count**2)).sqrt() / scale
    return max(ZERO, center - radius).quantize(PRECISION), min(ONE, center + radius).quantize(
        PRECISION
    )


def total(rows: list[SimulationBet]) -> Decimal:
    return sum((item.net_pnl for item in rows if item.net_pnl is not None), ZERO)


def streak(rows: list[SimulationBet], carried: int = 0) -> tuple[int, int | None, int]:
    current = longest = 0
    extended: int | None = None
    inherited = carried
    for item in rows:
        if item.status == "win":
            current = inherited = 0
        elif item.status == "loss":
            current += 1
            longest = max(longest, current)
            if inherited:
                extended = inherited + current
    return longest, extended, inherited + current


def group(key: str, rows: list[SimulationBet], intervals: bool) -> Group:
    wins = sum(item.status == "win" for item in rows)
    losses = sum(item.status == "loss" for item in rows)
    samples = wins + losses
    valid = [item for item in rows if item.status in ("win", "loss")]
    pnl = total(valid)
    stake = sum((item.virtual_stake for item in valid), ZERO)
    return Group(
        key=key,
        samples=samples,
        wins=wins,
        losses=losses,
        win_rate=ratio(wins, samples),
        net_pnl=pnl if samples else None,
        stake=stake if samples else None,
        stake_return=ratio(pnl, stake),
        mean_pnl=ratio(pnl, samples),
        longest_loss=streak(rows)[0] if samples else None,
        wilson_95=wilson(wins, samples) if intervals else None,
    )


def summarize(
    rows: list[SimulationBet],
    *,
    opening: Decimal | None,
    opened: int,
    pending: int,
    carried: int,
    intervals: bool,
) -> Performance:
    valid = group("all", rows, intervals)
    payout_pairs = {
        (row.payout_multiplier, row.breakeven_probability)
        for row in rows
        if row.status in ("win", "loss")
    }
    payout, breakeven = next(iter(payout_pairs)) if len(payout_pairs) == 1 else (None, None)
    pnl = total(rows)
    positive = sum(
        (item.net_pnl for item in rows if item.net_pnl is not None and item.net_pnl > ZERO), ZERO
    )
    negative = -sum(
        (item.net_pnl for item in rows if item.net_pnl is not None and item.net_pnl < ZERO), ZERO
    )
    win_pnl = total([row for row in rows if row.status == "win"])
    loss_pnl = total([row for row in rows if row.status == "loss"])
    closing = rows[-1].bankroll_after if rows else opening
    peak = opening
    drawdown: Decimal | None = ZERO if opening is not None and opening > ZERO else None
    drawdown_at = None
    for row in rows:
        balance = row.bankroll_after
        if balance is None or peak is None:
            continue
        peak = max(peak, balance)
        decline = ratio(peak - balance, peak)
        if decline is not None and (drawdown is None or decline > drawdown):
            drawdown, drawdown_at = decline, row.settled_at
    _, cross, ending = streak(rows, carried)
    return Performance(
        opening=opening,
        closing=closing,
        net_pnl=pnl if opening is not None else None,
        period_return=ratio(pnl, opening) if opening is not None else None,
        opened=opened,
        settled=len(rows),
        voids=sum(item.status == "void" for item in rows),
        pending=pending,
        valid=valid,
        mean_win=ratio(win_pnl, valid.wins),
        mean_loss=ratio(loss_pnl, valid.losses),
        profit_factor=ratio(positive, negative),
        profit_factor_reason=None if negative else "no_losses" if valid.samples else "no_samples",
        max_drawdown=drawdown,
        drawdown_at=drawdown_at,
        carried_loss=carried if opening is not None else None,
        cross_period_loss=cross,
        loss_streak_at_end=ending if opening is not None else None,
        fixed_payout=payout,
        breakeven=breakeven,
        observed_ev=(Decimal(valid.wins) * payout / valid.samples - ONE).quantize(PRECISION)
        if payout is not None and valid.samples
        else None,
    )


def equity(
    period: Window,
    rows: list[SimulationBet],
    opening: Decimal | None,
    effective_start: datetime,
) -> list[Point]:
    if opening is None:
        return []
    points = [Point(at=effective_start, bankroll=opening)]
    points.extend(
        Point(at=row.settled_at, bankroll=row.bankroll_after)
        for row in rows
        if row.settled_at is not None and row.bankroll_after is not None
    )
    points.append(Point(at=period.cutoff, bankroll=points[-1].bankroll))
    # Full sequence drives all calculations. Limit visualization payload, keeping endpoints
    # and the minimum/maximum settlement in each consecutive bucket.
    if len(points) <= 122:
        return points
    step = (len(points) - 2 + 59) // 60
    indices = {0, len(points) - 1}
    for start in range(1, len(points) - 1, step):
        sample = range(start, min(start + step, len(points) - 1))
        indices.update(
            (
                min(sample, key=lambda index: points[index].bankroll),
                max(sample, key=lambda index: points[index].bankroll),
            )
        )
    return [points[index] for index in sorted(indices)]


def calendar(
    period: Window,
    rows: list[SimulationBet],
    opening: Decimal | None,
    started: datetime,
) -> Calendar:
    daily: list[CalendarRow] = []
    weekly: list[CalendarRow] = []
    by_day: dict[object, list[SimulationBet]] = {}
    for row in rows:
        if row.settled_at is not None:
            by_day.setdefault(row.settled_at.astimezone(LOCAL).date(), []).append(row)
    balance = opening
    week_balance = opening
    weekly_pnl = ZERO
    weekly_count = 0
    week_start = period.date
    days = [day for day in days_in(period) if midnight(day + timedelta(days=1)) > started]
    for index, day in enumerate(days):
        after = day + timedelta(days=1)
        if index == 0:
            week_start = day
        sample = by_day.get(day, [])
        pnl = total(sample)
        daily.append(
            CalendarRow(
                start=day,
                end=after,
                settled=len(sample),
                net_pnl=pnl,
                period_return=ratio(pnl, balance) if balance is not None else None,
            )
        )
        if sample:
            balance = sample[-1].bankroll_after
        weekly_pnl += pnl
        weekly_count += len(sample)
        if after.weekday() == 0 or index == len(days) - 1:
            weekly.append(
                CalendarRow(
                    start=week_start,
                    end=after,
                    settled=weekly_count,
                    net_pnl=weekly_pnl,
                    period_return=ratio(weekly_pnl, week_balance)
                    if week_balance is not None
                    else None,
                )
            )
            week_start, week_balance, weekly_pnl, weekly_count = after, balance, ZERO, 0
    winning = sum(row.net_pnl > ZERO for row in daily)
    losing = sum(row.net_pnl < ZERO for row in daily)
    flat = sum(row.net_pnl == ZERO and row.settled > 0 for row in daily)
    return Calendar(
        daily=daily,
        weekly=weekly,
        winning_days=winning,
        losing_days=losing,
        flat_days=flat,
        no_settlement_days=sum(row.settled == 0 for row in daily),
        active_win_share=ratio(winning, winning + losing + flat),
    )


EVIDENCE = {
    "deviation": ("bollinger_extreme", "vwap_extension", "atr_impulse"),
    "rsi_divergence": ("rsi_divergence",),
    "momentum_deceleration": ("momentum_deceleration",),
    "volume_exhaustion": ("volume_exhaustion",),
    "rejection": ("wick_rejection", "band_reentry", "failed_breakout"),
    "failed_breakout": ("failed_breakout",),
    "structure": ("near_structure",),
    "trend_conflict": ("trend_conflict",),
}
REGIMES = ("ranging", "weak_trend", "strong_trend", "reversal", "unknown")


def evidence_group(row: SimulationBet, names: tuple[str, ...]) -> bool:
    evidence = row.assessment.get("evidence")
    if not isinstance(evidence, dict):
        return False
    flags = cast(Mapping[str, object], evidence)
    return any(flags.get(name) is True for name in names)


def groups(
    rows: list[SimulationBet],
    settled_ids: set[object],
    intervals: bool,
    signal_cohort: list[SimulationBet],
) -> dict[str, list[Group]]:
    def by(
        keys: tuple[str, ...],
        key_for: Callable[[SimulationBet], str],
        source: list[SimulationBet] = rows,
    ) -> list[Group]:
        buckets: dict[str, list[SimulationBet]] = {key: [] for key in keys}
        for item in source:
            if (bucket := buckets.get(key_for(item))) is not None:
                bucket.append(item)
        return [group(key, bucket, intervals) for key, bucket in buckets.items()]

    def bucket(row: SimulationBet) -> str:
        score = row.signal_score
        return (
            "75–84"
            if score < 85
            else "85–89"
            if score < 90
            else "90–94"
            if score < 95
            else "95–100"
        )

    def regime(row: SimulationBet) -> str:
        value = row.assessment.get("regime")
        return value if isinstance(value, str) and value in REGIMES else "unknown"

    times = ("00:00–08:00", "08:00–16:00", "16:00–24:00")
    # The fixed time bands follow signal generation. Outcomes still require settlement
    # by the report cutoff, including positions opened near a period boundary.
    cohort = [item for item in signal_cohort if item.id in settled_ids]
    score_groups = by(("75–84", "85–89", "90–94", "95–100"), bucket, cohort)
    return {
        "combinations": by(
            tuple(
                f"{symbol}:{horizon}"
                for symbol in ("BTCUSDT", "ETHUSDT")
                for horizon in (10, 30, 60, 1440)
            ),
            lambda row: f"{row.symbol}:{row.horizon_minutes}",
        ),
        "markets": by(("BTCUSDT", "ETHUSDT"), lambda row: row.symbol),
        "horizons": by(("10", "30", "60", "1440"), lambda row: str(row.horizon_minutes)),
        "scores": [item for item in score_groups if item.key != "75–84" or item.samples > 0],
        "directions": by(("higher", "lower"), lambda row: row.direction, cohort),
        "regimes": by(REGIMES, regime, cohort),
        "time_bands": by(
            times,
            lambda row: times[row.signal_generated_at.astimezone(LOCAL).hour // 8],
            cohort,
        ),
        "evidence": [
            group(key, [row for row in cohort if evidence_group(row, names)], intervals)
            for key, names in EVIDENCE.items()
        ],
    }

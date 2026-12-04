from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from alpha_radar.event_adaptive.replay import Candidate, Opportunity, common_label, order
from alpha_radar.event_adaptive.study import FrozenAudit, old_signals
from alpha_radar.event_trend.data import Candle, read_zip
from alpha_radar.event_trend.pricing import proxy_label
from alpha_radar.event_trend.strategy import Direction

from .config import CONTINUOUS, EVIDENCE, MINUTE


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, default=str, allow_nan=False) + "\n", "utf-8")


class FrozenSignal(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    identity: str = Field(min_length=1)
    symbol: Literal["BTCUSDT", "ETHUSDT"]
    horizon: Literal[10, 30]
    side: Direction
    score: int = Field(ge=0, le=100)
    state: Literal["HIGHER", "LOWER", "STRONG_HIGHER", "STRONG_LOWER"]
    confirmed: int = Field(ge=0)
    available: int | None = Field(ge=0)
    available_basis: Literal["recorded", "unknown"] = "unknown"
    generated: int | None = Field(default=None, ge=0)
    request_basis: Literal["recorded", "generation_time_proxy", "unknown"] = "unknown"
    request: int | None = Field(ge=0)
    valid_until: int = Field(ge=0)
    evidence: dict[str, bool]
    features: dict[str, float]
    regime: str | None = None

    def candidate(self) -> Candidate:
        if self.request is None:
            raise ValueError("Cannot construct a candidate without a request time")
        return Candidate(
            self.identity,
            "signal",
            self.symbol,
            self.horizon,
            self.side,
            self.confirmed,
            self.request,
            self.valid_until,
            "frozen_signal_export",
            self.score,
            self.regime,
            {**self.evidence, "strong": self.state.startswith("STRONG_")},
            self.features,
            generated=self.generated if self.generated is not None else self.available,
        )

    def reason(self) -> str:
        if self.available is None or self.available_basis == "unknown":
            return "availability_unknown"
        if self.request is None or self.request_basis == "unknown":
            return "request_unknown"
        if self.request_basis == "generation_time_proxy":
            return "request_time_proxy"
        if self.valid_until != self.confirmed + 90_000:
            return "reference_period_mismatch"
        if not self.confirmed <= self.available <= self.request < self.valid_until:
            return "unavailable_or_expired"
        if (self.side == "higher") != self.state.endswith("HIGHER"):
            return "direction_mismatch"
        if self.score < 75:
            return "below_75"
        if self.state.startswith("STRONG_") and self.score < 85:
            return "inconsistent_original_strong_label"
        if set(self.evidence) - set(EVIDENCE) or set(self.features) - set(CONTINUOUS):
            return "unregistered_feature"
        return "eligible"


def load_signals(path: Path, expected: str) -> list[FrozenSignal]:
    if digest(path) != expected:
        raise ValueError("Signal input checksum mismatch")
    rows = TypeAdapter(list[FrozenSignal]).validate_json(path.read_bytes())
    if len({row.identity for row in rows}) != len(rows):
        raise ValueError("Duplicate frozen signal identity")
    return rows


def history(path: Path) -> list[Opportunity]:
    result = old_signals(FrozenAudit.model_validate_json(path.read_bytes()))
    if len({row.candidate.identity for row in result}) != len(result):
        raise ValueError("Duplicate historical signal identity")
    return sorted(result, key=lambda row: order(row.candidate))


def load_index(
    root: Path,
    start: int,
    end: int,
    interval: Literal["1m", "5m"] = "1m",
    symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT"),
) -> tuple[dict[str, dict[int, Candle]], list[dict[str, object]]]:
    step = MINUTE if interval == "1m" else 5 * MINUTE
    prices: dict[str, dict[int, Candle]] = {}
    manifest: list[dict[str, object]] = []
    for symbol in symbols:
        rows: dict[int, Candle] = {}

        def add(
            period: str, daily: bool, symbol: str = symbol, rows: dict[int, Candle] = rows
        ) -> bool:
            filename = f"{symbol}-{interval}-{period}.zip"
            relative = Path("indexPriceKlines", symbol, interval, filename)
            if daily:
                relative = Path("daily") / relative
            path = root / relative
            checksum = path.with_suffix(".zip.CHECKSUM")
            if not path.exists() and not checksum.exists():
                return False
            if checksum.read_text("ascii").split() != [digest(path), filename]:
                raise ValueError(f"Official index checksum mismatch: {relative}")
            bars = read_zip(path.read_bytes(), interval, volume=False)
            if any(
                not datetime.fromtimestamp(bar.start / 1000, UTC).isoformat().startswith(period)
                for bar in bars
            ):
                raise ValueError("Archive timestamp outside declared period")
            if any(a.start >= b.start for a, b in zip(bars, bars[1:], strict=False)):
                raise ValueError("Duplicate or unordered archive candles")
            for bar in bars:
                if start <= bar.start and bar.end <= end:
                    if rows.setdefault(bar.start, bar) != bar:
                        raise ValueError("Conflicting native index candles")
            manifest.append({"path": str(relative), "sha256": digest(path), "rows": len(bars)})
            return True

        day = datetime.fromtimestamp(start / 1000, UTC).replace(hour=0, minute=0, second=0)
        loaded_months: set[str] = set()
        while int(day.timestamp() * 1000) < end:
            month = day.strftime("%Y-%m")
            if month not in loaded_months:
                add(month, False)
                loaded_months.add(month)
            left = max((start + step - 1) // step * step, int(day.timestamp() * 1000))
            right = min(end // step * step, int((day + timedelta(days=1)).timestamp() * 1000))
            if any(at not in rows for at in range(left, right, step)):
                add(day.strftime("%Y-%m-%d"), True)
            day += timedelta(days=1)
        prices[symbol] = dict(sorted(rows.items()))
        manifest.append(
            {
                "symbol": symbol,
                "expected_closed_minutes": max(0, end // step - (start + step - 1) // step),
                "loaded_closed_minutes": len(rows),
            }
        )
    return prices, manifest


def proxy(item: Opportunity, prices: dict[int, Candle], end: int, delay: int = 0) -> Opportunity:
    if delay == 0:
        return common_label(item.candidate, prices, end)
    label = proxy_label(
        prices, item.candidate.request + delay * MINUTE, item.candidate.horizon, item.candidate.side
    )
    return Opportunity(item.candidate, label).observed_by(end)


def unique(items: list[Opportunity]) -> tuple[list[Opportunity], dict[str, str]]:
    accepted: list[Opportunity] = []
    reasons: dict[str, str] = {}
    previous: dict[tuple[str, int], Candidate] = {}
    for item in sorted(items, key=lambda row: order(row.candidate)):
        c = item.candidate
        prior = previous.get((c.symbol, c.horizon))
        reason = "accepted"
        if not c.confirmed <= c.request < c.valid_until or item.expired_proxy_entry:
            reason = "expired"
        elif prior and c.request < prior.valid_until:
            reason = "duplicate" if c.side == prior.side else "direction_conflict"
        if reason == "accepted":
            accepted.append(item)
            previous[c.symbol, c.horizon] = c
        reasons[c.identity] = reason
    return accepted, reasons


def core(path: Path, prices: dict[int, Candle], start: int, end: int) -> list[Opportunity]:
    from alpha_radar.event_adaptive.study import CoreRecord

    output: list[Opportunity] = []
    with gzip.open(path, "rt") as stream:
        for line in stream:
            row = CoreRecord.model_validate_json(line)
            t = row.times
            if row.qualification == "eligible" and start <= t.request < end:
                c = Candidate(
                    row.identity,
                    "core",
                    "BTCUSDT",
                    30,
                    row.direction,
                    t.confirmed,
                    t.request,
                    t.reference_expiry,
                    "binance_usdm_index",
                )
                output.append(common_label(c, prices, end))
    return output


def signal_export(c: Candidate) -> dict[str, object]:
    return {
        "identity": c.identity,
        "symbol": c.symbol,
        "horizon": c.horizon,
        "side": c.side,
        "score": c.score,
        "state": ("STRONG_" if c.evidence.get("strong") else "") + c.side.upper(),
        "confirmed": c.confirmed,
        "available": c.generated if c.generated is not None else c.confirmed,
        "request": c.request,
        "valid_until": c.valid_until,
        "regime": c.regime,
        "evidence": {key: value for key, value in c.evidence.items() if key in EVIDENCE},
        "features": {key: value for key, value in c.features.items() if key in CONTINUOUS},
    }


def pair_row(old: Opportunity, new: Opportunity, end: int) -> dict[str, object]:
    a, b = old.observed_by(end).label, new.observed_by(end).label
    if a.result in ("win", "loss") and b.result in ("win", "loss"):
        transition = "unchanged" if a.result == b.result else f"{a.result}_to_{b.result}"
    else:
        transition = "not_directionally_pairable"
    return {
        "identity": old.candidate.identity,
        "symbol": old.candidate.symbol,
        "horizon": old.candidate.horizon,
        "side": old.candidate.side,
        "confirmed": old.candidate.confirmed,
        "request": old.candidate.request,
        "next_second_target_open": (old.candidate.request // 1000 + 1) * 1000,
        "next_second_target_expiry": (
            (old.candidate.request // 1000 + 1) * 1000 + old.candidate.horizon * MINUTE
        ),
        "original": asdict(a),
        "proxy": asdict(b),
        "transition": transition,
        "opening_delta": b.opening - a.opening if a.opening and b.opening else None,
        "ending_delta": b.ending - a.ending if a.ending and b.ending else None,
        "opening_delay_ms": b.opened - a.opened,
        "expiry_delay_ms": b.expires - a.expires,
        "request_within_reference": old.candidate.request < old.candidate.valid_until,
        "proxy_within_reference": b.opened < old.candidate.valid_until,
        "original_resolution": old.resolution(end),
        "proxy_resolution": new.resolution(end),
    }

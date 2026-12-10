from __future__ import annotations

import fcntl
import json
import os
from collections import Counter
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, TextIO

from .protection import POLICY, DailyProtection, Ticket
from .rules import VERSION, Alert, M, Snapshot, Tick


@dataclass
class Pending:
    alert: Alert
    target: int
    expiry: int
    opening: Decimal | None = None
    ticket: Ticket | None = None


class Journal:
    """One local append-only research ledger. A request also reserves its exposure."""

    def __init__(self, file: TextIO) -> None:
        self.file = file
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.last_bucket: dict[tuple[str, int], int] = {}
        self.busy_until: dict[tuple[str, int], int] = {}
        self.pending: dict[str, Pending] = {}
        self.stats: Counter[tuple[int, str]] = Counter()
        self.account = DailyProtection()
        self.has_policy = False
        self.route_stats: dict[str, Counter[str]] = {}
        file.seek(0)
        for line in file:
            record = json.loads(line)
            if record["version"] != VERSION or not line.endswith("\n"):
                raise ValueError("incompatible_or_incomplete_ledger")
            self.apply(record)
        if not self.has_policy:
            self.write("paper_policy", policy=POLICY)

    def apply(self, row: dict[str, Any]) -> None:
        kind = row["kind"]
        if kind == "paper_policy":
            if self.has_policy or row["policy"] != POLICY:
                raise ValueError("incompatible_paper_policy")
            self.has_policy = True
        elif self.has_policy and kind in ("started", "stopped", "minute"):
            self.account = self.account.on_date(row.get("read_completed", row["at"]))
        if kind == "decision":
            a = Alert(**row["alert"])
            if self.has_policy:
                self.account = self.account.on_date(row["observed_at"])
            self.last_bucket[(a.symbol, a.horizon)] = a.bucket
            self.stats[a.horizon, "alerts"] += 1
            self.stats[a.horizon, row["reason"]] += 1
            if row["reason"] == "requested":
                self.busy_until[(a.symbol, a.horizon)] = row["expiry"]
                ticket = Ticket.model_validate(row["ticket"]) if self.has_policy else None
                if ticket and ticket != self.account.ticket(a.horizon):
                    raise ValueError("paper_ticket_does_not_match_routing")
                self.pending[a.key] = Pending(a, row["target"], row["expiry"], ticket=ticket)
                route = ticket.route if ticket else "legacy_shadow"
                self.route_stats.setdefault(route, Counter())["requested"] += 1
        elif kind in ("opening", "finished"):
            order = self.pending[row["key"]]
            if kind == "opening":
                order.opening = Decimal(row["quote"]["price"])
                self.stats[order.alert.horizon, "opened"] += 1
                if row["entry_near"] is not None:
                    self.stats[order.alert.horizon, "entry_pair_observed"] += 1
                    self.stats[order.alert.horizon, "entry_near"] += int(row["entry_near"])
            else:
                self.stats[order.alert.horizon, row["outcome"]] += 1
                ticket = order.ticket
                route = ticket.route if ticket else "legacy_shadow"
                self.route_stats[route][row["outcome"]] += 1
                if ticket:
                    state = self.account.on_date(row["at"]).settle(ticket, row["outcome"])
                    if state.report() != row["account_after"]:
                        raise ValueError("paper_ledger_state_mismatch")
                    self.account = state
                del self.pending[row["key"]]

    def write(self, kind: str, **fields: Any) -> None:
        row = dict(version=VERSION, kind=kind, **fields)
        # Check date ordering before fsync, so a clock rollback cannot poison replay.
        if self.has_policy and kind in ("started", "stopped", "minute", "decision"):
            date_field = {"minute": "read_completed", "decision": "observed_at"}.get(kind, "at")
            self.account.on_date(fields[date_field])
        self.file.write(json.dumps(row, default=str, allow_nan=False) + "\n")
        self.file.flush()
        os.fsync(self.file.fileno())
        self.apply(row)

    def decide(self, a: Alert, snapshot: Snapshot | None, now: int) -> None:
        if self.last_bucket.get((a.symbol, a.horizon), -1) >= a.bucket:
            return
        reason = snapshot.reason(a, now) if snapshot else "quote_gap"
        if not a.near(a.close, a.index_close):
            reason = "alert_outside_band"
        if reason == "requested" and now < self.busy_until.get((a.symbol, a.horizon), 0):
            reason = "overlap"
        ticket = None
        if reason == "requested":
            ticket = self.account.on_date(now).ticket(a.horizon)
            reserved = sum((p.ticket.stake for p in self.pending.values() if p.ticket), Decimal(0))
            if ticket.route == "paper" and not 0 < ticket.stake <= self.account.equity - reserved:
                reason, ticket = "insufficient_paper_funds", None
        target = (now // 1000 + 1) * 1000
        self.write(
            "decision",
            alert=asdict(a),
            key=a.key,
            reason=reason,
            observed_at=now,
            request_at=now if reason == "requested" else None,
            target=target if reason == "requested" else None,
            expiry=target + a.horizon * M if reason == "requested" else None,
            ticket=ticket.model_dump(mode="json") if ticket else None,
            snapshot=asdict(snapshot) if snapshot else None,
        )

    def finish(self, key: str, at: int, outcome: str, quote: Tick | None = None) -> None:
        ticket = self.pending[key].ticket
        fields: dict[str, Any] = {"quote": asdict(quote)} if quote else {}
        if ticket:
            state = self.account.on_date(at).settle(ticket, outcome)
            fields["account_after"] = state.report()
            fields["realized_pnl"] = str(state.equity - self.account.equity)
        self.write("finished", key=key, at=at, outcome=outcome, **fields)

    def expire_missing(self, now: int) -> None:
        for key, order in list(self.pending.items()):
            target = order.target if order.opening is None else order.expiry
            if now >= target + 1000:
                self.finish(key, now, "missing_open" if order.opening is None else "missing_expiry")

    def price(self, symbol: str, index: Tick, perp: Tick | None) -> None:
        self.expire_missing(index.received)
        if not index.fresh(index.received):
            return
        for key, order in list(self.pending.items()):
            target = order.target if order.opening is None else order.expiry
            if (
                order.alert.symbol != symbol
                or not target <= index.received < target + 1000
                or not target <= index.event < target + 1000
            ):
                continue
            if order.opening is None:
                paired = (
                    perp
                    if perp
                    and perp.fresh(index.received)
                    and min(perp.event, perp.received) >= target
                    else None
                )
                near = order.alert.near(float(paired.price), float(index.price)) if paired else None
                self.write(
                    "opening",
                    key=key,
                    quote=asdict(index),
                    perp=asdict(paired) if paired else None,
                    entry_near=near,
                )
            else:
                delta = index.price - order.opening
                if order.alert.direction == "lower":
                    delta = -delta
                outcome = "win" if delta > 0 else "loss" if delta < 0 else "tie"
                self.finish(key, index.received, outcome, index)

    def summary(self) -> dict[int, dict[str, int | float | None]]:
        result: dict[int, dict[str, int | float | None]] = {}
        for horizon in (10, 30):
            wins, losses = self.stats[horizon, "win"], self.stats[horizon, "loss"]
            valid = wins + losses
            result[horizon] = {
                **{name: n for (period, name), n in self.stats.items() if period == horizon},
                "valid": valid,
                "hit_rate": wins / valid if valid else None,
                "unit_return_at_1_80": (0.8 * wins - losses) / valid if valid else None,
            }
        return result


def open_journal(path: Path) -> TextIO:
    return path.open("a+", encoding="utf-8")

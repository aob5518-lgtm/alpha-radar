from __future__ import annotations

import hashlib
import json
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from .protocol import MAX_INDEX, MAX_TARGETS, NS, Clock, Stamp, sha
from .storage import StorageFull, Store


@dataclass
class Target:
    identity: str
    symbol: str
    at: int
    candidate: dict[str, Any] | None = None
    references: list[str] = field(default_factory=lambda: list[str]())
    interrupted: bool = False
    conflict: bool = False


class Prices:
    def __init__(self, store: Store, clock: Clock) -> None:
        self.store, self.clock = store, clock
        self.sequence = 0
        self.recent: deque[dict[str, Any]] = deque(maxlen=64)
        self.saved: OrderedDict[str, None] = OrderedDict()
        self.events: dict[str, OrderedDict[int, tuple[str, str]]] = {
            symbol: OrderedDict() for symbol in ("BTCUSDT", "ETHUSDT")
        }
        self.latest: dict[str, int] = {}
        self.intervals: dict[str, deque[int]] = {
            symbol: deque(maxlen=1024) for symbol in self.events
        }
        self.received: dict[str, int] = {}
        self.counts = dict.fromkeys(self.events, 0)
        self.first_forward: dict[str, int] = {}
        self.last_forward: dict[str, int] = {}
        self.max_forward_gap = dict.fromkeys(self.events, 0)
        self.targets: dict[str, Target] = {}
        self.finished: set[str] = set()
        self.disconnected_at: int | None = None
        for _, record in store.records("key"):
            if record["type"] == "target_result":
                self.finished.add(record["identity"])
                if len(self.finished) > MAX_INDEX * 2:
                    raise StorageFull("target_result_index")
        now = clock.read().utc_ns
        for entry in store.entries.values():
            if entry.decision is None:
                continue
            decision = store.read(entry.decision)
            if decision["reason"] == "eligible":
                self.add(decision, restarting=True, now=now)

    def add(self, decision: dict[str, Any], *, restarting: bool = False, now: int = 0) -> None:
        entry = self.store.entries[decision["key"]]
        source = self.store.read(entry.pointer)["source"]
        for label in ("open", "expiry"):
            identity = decision["key"] + ":" + label
            if identity in self.finished or identity in self.targets:
                continue
            target = Target(identity, source["symbol"], decision["target_" + label])
            if restarting and now >= target.at - 5 * NS:
                # Never reconstruct a received-time match after a crash from historical quotes.
                target.interrupted = True
            if len(self.targets) >= MAX_TARGETS:
                raise StorageFull("pending_targets")
            self.targets[identity] = target
            if not restarting:
                for message in self.recent:
                    self._associate(target, message)
        if restarting:
            self.finish(now)

    def _associate(self, target: Target, message: dict[str, Any]) -> None:
        if message["symbol"] != target.symbol:
            return
        received = message["received"]["utc_ns"]
        # Freeze evidence collection at target+5s of receiver time; late E is raw-only.
        if received > target.at + 5 * NS:
            return
        receipt_near = abs(received - target.at) <= 5 * NS
        event_near = abs(message["event_ms"] * 1_000_000 - target.at) <= 5 * NS
        if not receipt_near and not event_near:
            return
        identity = message["identity"]
        if identity not in self.saved:
            self.store.append("key", {"type": "price_message", **message})
            self.saved[identity] = None
            if len(self.saved) > 256:
                self.saved.popitem(last=False)
        if identity not in target.references:
            if len(target.references) >= 256:
                raise StorageFull("target_message_references")
            target.references.append(identity)
            self.store.append(
                "key",
                {
                    "type": "target_link",
                    "identity": target.identity,
                    "message": identity,
                    "receipt_near": receipt_near,
                    "event_near": event_near,
                },
            )
        if message["event_conflict"]:
            target.conflict = True
        if target.at <= received < target.at + NS and target.candidate is None:
            target.candidate = {
                "message": identity,
                "index": message["index"],
                "received": message["received"],
                "event_ms": message["event_ms"],
            }

    def consume(self, raw: str, connection: str, received: Stamp | None = None) -> None:
        received = received or self.clock.read()
        if len(raw.encode()) > 8192:
            raise ValueError("oversize_public_message")
        value = json.loads(raw)
        data = value["data"]
        symbol, event = data["s"], data["E"]
        if (
            symbol not in self.events
            or type(event) is not int
            or event < 0
            or data.get("e") != "markPriceUpdate"
        ):
            raise ValueError("invalid_public_message_identity")
        if value.get("stream") != symbol.lower() + "@markPrice@1s":
            raise ValueError("wrong_public_stream")
        try:
            for price in (data["i"], data["p"]):
                if not isinstance(price, str):
                    raise ValueError("public_price_decimal_string_required")
                parsed = Decimal(price)
                if not parsed.is_finite() or parsed <= 0:
                    raise ValueError("invalid_public_price")
        except (InvalidOperation, TypeError) as exc:
            raise ValueError("invalid_public_price") from exc
        if self.disconnected_at is not None:
            for target in self.targets.values():
                if (
                    self.disconnected_at <= target.at + 5 * NS
                    and received.utc_ns >= target.at - 5 * NS
                ):
                    target.interrupted = True
            self.store.append(
                "audit",
                {
                    "type": "price_gap_closed",
                    "start_ns": self.disconnected_at,
                    "first_received": received.record(),
                },
            )
            self.disconnected_at = None
        self.sequence += 1
        history = self.events[symbol]
        prior = history.get(event)
        duplicate = prior == (data["i"], data["p"])
        conflict = prior is not None and not duplicate
        last = self.latest.get(symbol)
        out_of_order = last is not None and event < last
        missing_seconds = max(0, (event - last) // 1000 - 1) if last is not None else 0
        message = {
            "identity": f"{received.session}:{self.sequence}",
            "symbol": symbol,
            "index": data["i"],
            "mark": data["p"],
            "event_ms": event,
            "received": received.record(),
            "connection": connection,
            "raw": raw,
            "payload_sha256": hashlib.sha256(raw.encode()).hexdigest(),
            "canonical_sha256": sha(value),
            "duplicate": duplicate,
            "event_conflict": conflict,
            "out_of_order": out_of_order,
            "estimated_missing_event_seconds": missing_seconds,
            "clock_healthy": self.clock.healthy,
        }
        if duplicate or conflict or out_of_order or missing_seconds:
            self.store.append(
                "audit",
                {
                    "type": "price_anomaly",
                    "message": message["identity"],
                    "symbol": symbol,
                    "duplicate": duplicate,
                    "conflict": conflict,
                    "out_of_order": out_of_order,
                    "estimated_missing_event_seconds": missing_seconds,
                    "received": received.record(),
                },
            )
        for target in self.targets.values():
            self._associate(target, message)  # Key evidence fsync happens BEFORE raw rotation.
        self.store.rotate_raw(received.utc_ns - 10 * NS, received.utc_ns)
        self.store.append("raw", {"type": "price_message", **message})
        self.recent.append(message)
        while self.recent and self.recent[0]["received"]["utc_ns"] < received.utc_ns - 10 * NS:
            self.recent.popleft()
        history[event] = (data["i"], data["p"])
        if len(history) > 512:
            history.popitem(last=False)
        self.latest[symbol] = max(event, last or event)
        if symbol in self.received:
            self.intervals[symbol].append(received.mono_ns - self.received[symbol])
        self.received[symbol] = received.mono_ns
        self.counts[symbol] += 1
        if last is None or event > last:
            previous = self.last_forward.get(symbol, received.mono_ns)
            self.first_forward.setdefault(symbol, received.mono_ns)
            self.last_forward[symbol] = received.mono_ns
            self.max_forward_gap[symbol] = max(
                self.max_forward_gap[symbol], received.mono_ns - previous
            )
        self.finish(received.utc_ns)

    def interrupt(self, reason: str) -> None:
        now = self.clock.read()
        if self.disconnected_at is None:
            self.disconnected_at = now.utc_ns
        self.store.append(
            "audit", {"type": "price_coverage_gap", "reason": reason, "clock": now.record()}
        )
        for target in self.targets.values():
            if target.at - 5 * NS <= now.utc_ns <= target.at + 5 * NS:
                target.interrupted = True

    def finish(self, now: int) -> None:
        for identity, target in list(self.targets.items()):
            if now <= target.at + 5 * NS:
                continue
            status = "public_index_observation_only"
            if target.interrupted or not self.clock.healthy:
                status = "coverage_or_clock_interruption"
            elif target.conflict:
                status = "conflicting_event_prices"
            elif target.candidate is None:
                status = "missing_target_second"
            self.store.append(
                "key",
                {
                    "type": "target_result",
                    "identity": identity,
                    "target": target.at,
                    "status": status,
                    "candidate": target.candidate,
                    "references": target.references,
                    "platform_price_verified": False,
                    "collection_end_receiver_ns": target.at + 5 * NS,
                },
            )
            self.finished.add(identity)
            if len(self.finished) > MAX_INDEX * 2:
                raise StorageFull("target_result_index")
            del self.targets[identity]

    def summary(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "type": "price_summary",
            "counts": dict(self.counts),
            "recent_interval_window": 1024,
        }
        for symbol, samples in self.intervals.items():
            ordered = sorted(samples)
            result[symbol] = {
                "first_progressing_receipt_mono_ns": self.first_forward.get(symbol),
                "last_progressing_receipt_mono_ns": self.last_forward.get(symbol),
                "max_progressing_receipt_gap_ns": self.max_forward_gap[symbol],
                "samples": len(ordered),
                "p50_ns": ordered[len(ordered) // 2] if ordered else None,
                "p95_ns": ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]
                if ordered
                else None,
                "max_ns": max(ordered) if ordered else None,
            }
        return result

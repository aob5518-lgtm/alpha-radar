from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable
from typing import Any

from sqlalchemy import text

from .protocol import MAX_INDEX, NS, VERSION, Clock, qualification, sha, source_key, timestamp
from .source import CENSUS_SQL, Source
from .storage import StorageFull, Store


def group(row: dict[str, Any]) -> str:
    return str(
        (
            timestamp(row["generated_at"]) // (86400 * NS),
            row["symbol"],
            row["horizon_minutes"],
            row["version"],
            row["assessment"].get("state"),
        )
    )


class Observer:
    def __init__(
        self,
        store: Store,
        clock: Clock,
        start: int,
        end: int,
        on_request: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        if not 0 < start < end:
            raise ValueError("invalid_observation_window")
        self.store, self.clock, self.start, self.end = store, clock, start, end
        self.on_request = on_request
        checkpoint = store.load_checkpoint()
        if checkpoint and (checkpoint["start"], checkpoint["end"]) != (start, end):
            raise ValueError("cannot_change_registered_window")
        now = clock.read()
        if checkpoint is None:
            if store.entries:
                raise ValueError("registration_checkpoint_missing")
            store.checkpoint(
                {
                    "protocol": VERSION,
                    "start": start,
                    "end": end,
                    "upper": start - 90 * NS,
                    "completed": now.record(),
                }
            )
        store.append(
            "audit",
            {
                "type": "session_started",
                "clock": now.record(),
                "start": start,
                "end": end,
                "previous": checkpoint,
                "coverage_before_startup_unknown": True,
            },
        )
        self.last_upper = checkpoint["upper"] if checkpoint else start - 90 * NS
        self.last_full = 0  # Every restart performs a full snapshot reconciliation.
        for key, entry in store.entries.items():
            if entry.decision is None:
                store.append(
                    "signals",
                    {
                        "type": "decision",
                        "key": key,
                        "reason": "request_interrupted",
                        "research_request": None,
                        "platform_request_at": None,
                        "recorded": clock.read().record(),
                        "protocol": VERSION,
                    },
                )

    def ingest(
        self, row: dict[str, Any], started: dict[str, Any], completed: dict[str, Any]
    ) -> dict[str, Any] | None:
        key, digest = source_key(row), sha(row)
        prior = self.store.entries.get(key)
        if prior:
            if prior.digest != digest:
                self.store.append(
                    "audit",
                    {
                        "type": "source_evidence_conflict",
                        "key": key,
                        "old_sha256": prior.digest,
                        "new_sha256": digest,
                        "source": row,
                        "read_completed": completed,
                    },
                )
                raise ValueError("immutable_source_changed")
            return None
        if len(self.store.entries) >= MAX_INDEX:
            raise StorageFull("signal_index")
        observed = self.clock.read()
        self.store.append(
            "signals",
            {
                "type": "discovery",
                "key": key,
                "source": row,
                "source_sha256": digest,
                "generated_ns": timestamp(row["generated_at"]),
                "read_started": started,
                "read_completed": completed,
                "first_observed": observed.record(),
                "database_committed_at": None,
                "source_available_at": None,
                "protocol": VERSION,
            },
        )
        # This clock reading occurs after discovery fsync. It is a real research event,
        # never inferred from generated_at, expiry, source timestamps or a checkpoint.
        request = self.clock.read()
        reason = qualification(row)
        confirmed = timestamp(row["confirmed_at"])
        if not self.clock.healthy:
            reason = "clock_anomaly"
        elif reason == "eligible" and not self.start <= request.utc_ns < self.end:
            reason = "outside_registered_window"
        elif reason == "eligible" and not (
            confirmed
            <= timestamp(row["generated_at"])
            <= completed["utc_ns"]
            <= observed.utc_ns
            <= request.utc_ns
            < confirmed + 90 * NS
        ):
            reason = "unavailable_or_expired"
        decision: dict[str, Any] = {
            "type": "decision",
            "key": key,
            "reason": reason,
            "research_request": request.record() if reason == "eligible" else None,
            "platform_request_at": None,
            "recorded": request.record(),
            "protocol": VERSION,
        }
        if reason == "eligible":
            opened = (request.utc_ns // NS + 1) * NS
            decision.update(
                {
                    "target_open": opened,
                    "target_expiry": opened + row["horizon_minutes"] * 60 * NS,
                    "target_open_outside_reference": opened >= confirmed + 90 * NS,
                }
            )
        self.store.append("signals", decision)
        if reason == "eligible" and self.on_request is not None:
            self.on_request(decision)
        return decision

    async def scan(self, source: Source) -> list[dict[str, Any]]:
        scan_started = self.clock.read()
        upper = min(scan_started.utc_ns, self.end)
        full = self.last_full == 0 or scan_started.mono_ns - self.last_full >= 6 * 3600 * NS
        lower = (
            self.start - 90 * NS if full else max(self.start - 90 * NS, self.last_upper - 600 * NS)
        )
        if upper <= lower:
            return []
        seen: set[str] = set()
        groups: Counter[str] = Counter()
        content_hash = hashlib.sha256()
        requests: list[dict[str, Any]] = []
        max_query_ns = 0
        query_ns: list[int] = []
        async with source.snapshot() as conn:
            snapshot = (
                await conn.execute(
                    text("SELECT transaction_timestamp()::text,pg_current_snapshot()::text")
                )
            ).one()
            async for page in source.pages(conn, lower, upper):
                max_query_ns = max(
                    max_query_ns,
                    page["read_completed"]["mono_ns"] - page["read_started"]["mono_ns"],
                )
                query_ns.append(page["read_completed"]["mono_ns"] - page["read_started"]["mono_ns"])
                if len(query_ns) > MAX_INDEX + 1:
                    raise ValueError("excessive_snapshot_pages")
                for row in page["rows"]:
                    key = source_key(row)
                    if key in seen or len(seen) >= MAX_INDEX:
                        raise ValueError("duplicate_or_excessive_snapshot_population")
                    seen.add(key)
                    groups[group(row)] += 1
                    content_hash.update((key + sha(row)).encode())
                    decision = self.ingest(row, page["read_started"], page["read_completed"])
                    if decision and decision["reason"] == "eligible":
                        requests.append(decision)
                # Let the single WS task drain while bounded pages are durably committed.
                import asyncio

                await asyncio.sleep(0)
            from .protocol import utc

            census = (
                (await conn.execute(text(CENSUS_SQL), {"lower": utc(lower), "upper": utc(upper)}))
                .mappings()
                .all()
            )
            expected: Counter[str] = Counter()
            for c in census:
                key = str(
                    (
                        timestamp(c["day"] + "T00:00:00+00:00") // (86400 * NS),
                        c["symbol"],
                        c["horizon_minutes"],
                        c["version"],
                        c["state"],
                    )
                )
                if c["count"] != c["unique_count"]:
                    raise ValueError("source_duplicate_id")
                expected[key] = c["count"]
            if groups != expected:
                raise ValueError("snapshot_census_mismatch")
        for key, entry in self.store.entries.items():
            if lower <= entry.generated < upper and key not in seen:
                self.store.append(
                    "audit",
                    {"type": "source_record_missing", "key": key, "lower": lower, "upper": upper},
                )
                raise ValueError("source_record_disappeared")
        done = self.clock.read()
        self.store.append(
            "audit",
            {
                "type": "scan_complete",
                "full": full,
                "lower": lower,
                "upper": upper,
                "started": scan_started.record(),
                "completed": done.record(),
                "rows": len(seen),
                "new_requests": len(requests),
                "groups": dict(groups),
                "population_sha256": content_hash.hexdigest(),
                "snapshot": list(snapshot),
                "max_query_ns": max_query_ns,
                "query_ns": query_ns,
                "local_ids": len(self.store.entries),
            },
        )
        self.store.checkpoint(
            {
                "protocol": VERSION,
                "start": self.start,
                "end": self.end,
                "upper": upper,
                "completed": done.record(),
                "population_sha256": content_hash.hexdigest(),
            }
        )
        self.last_upper = upper
        if full:
            self.last_full = done.mono_ns
        return requests

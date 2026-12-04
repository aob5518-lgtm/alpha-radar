"""Offline verifier/converter for the read-only SQL export; never connects to production."""

from __future__ import annotations

import argparse
import json
import shutil
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter

from .config import CONTINUOUS, EVIDENCE, instant
from .data import FrozenSignal, digest, write_json
from .study import seal


def verify(payload: dict[str, Any]) -> tuple[list[dict[str, object]], dict[str, object]]:
    if (
        payload.get("format") != "calibration-production-export.1"
        or payload.get("transaction_read_only") != "on"
        or payload.get("isolation") != "repeatable read"
    ):
        raise ValueError("Expected repeatable-read, read-only production snapshot")
    start, end, snapshot = (instant(payload[key]) for key in ("start", "end", "snapshot_at"))
    if not 0 <= start < end <= snapshot:
        raise ValueError("Export requires a completed, non-empty window")
    rows = TypeAdapter(list[dict[str, Any]]).validate_python(payload["rows"])
    census = TypeAdapter(list[dict[str, Any]]).validate_python(payload["census"])
    ids = [str(UUID(row["id"])) for row in rows]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate original signal ID")
    if len(ids) != payload["scope_count"] or len(ids) != payload["scope_unique_ids"]:
        raise ValueError("Export differs from database row/unique-ID census")
    actual: Counter[tuple[str, str, int, str, str]] = Counter()
    daily: Counter[str] = Counter()
    normalized: list[dict[str, object]] = []
    invalid: list[dict[str, str]] = []
    missing_evidence: Counter[str] = Counter()
    missing_features: Counter[str] = Counter()
    for row in rows:
        generated = instant(row["generated_at"])
        if not start <= generated < end:
            raise ValueError("Signal timestamp outside requested range")
        assessment = row["assessment"]
        day = datetime.fromtimestamp(generated / 1000, UTC).date().isoformat()
        actual[
            (day, row["symbol"], row["horizon_minutes"], row["version"], assessment.get("state"))
        ] += 1
        daily[day] += 1
        evidence, features = assessment.get("evidence", {}), assessment.get("features", {})
        missing_evidence.update(set(EVIDENCE) - set(evidence))
        missing_features.update(set(CONTINUOUS) - set(features))
        try:
            if row["version"] != "event-signal-v1":
                raise ValueError("unsupported_strategy_version")
            if (
                assessment.get("direction") != row["direction"]
                or assessment.get("score") != row["score"]
                or instant(assessment["as_of"]) != instant(row["confirmed_at"])
            ):
                raise ValueError("frozen_assessment_identity_mismatch")
            confirmed = instant(row["confirmed_at"])
            signal = FrozenSignal(
                identity=row["id"],
                symbol=row["symbol"],
                horizon=row["horizon_minutes"],
                side=row["direction"],
                score=row["score"],
                state=assessment["state"],
                confirmed=confirmed,
                generated=generated,
                available=None,
                available_basis="unknown",
                request=generated,
                request_basis="generation_time_proxy",
                valid_until=confirmed + 90_000,
                evidence={key: value for key, value in evidence.items() if key in EVIDENCE},
                features={key: value for key, value in features.items() if key in CONTINUOUS},
                regime=assessment.get("regime"),
            )
            normalized.append(signal.model_dump())
        except (ValueError, KeyError, TypeError) as exc:
            invalid.append({"identity": row["id"], "reason": str(exc)})
    expected = Counter(
        {
            (
                str(row["day_utc"])[:10],
                row["symbol"],
                row["horizon_minutes"],
                row["version"],
                row["state"],
            ): row["count"]
            for row in census
        }
    )
    if len(expected) != len(census):
        raise ValueError("Duplicate database census group")
    if expected != actual:
        raise ValueError("Export differs from database per-day/market/state/version census")
    days: dict[str, int] = {}
    at = datetime.fromtimestamp(start / 1000, UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    while at.timestamp() * 1000 < end:
        day = at.date().isoformat()
        days[day] = daily[day]
        at += timedelta(days=1)
    return normalized, {
        "format": payload["format"],
        "start": start,
        "end": end,
        "snapshot_at": snapshot,
        "scope_count": len(rows),
        "unique_ids": len(set(ids)),
        "normalized_count": len(normalized),
        "database_census_matches": True,
        "daily_utc": days,
        "zero_signal_days": [day for day, count in days.items() if not count],
        "table_count": payload["table_count"],
        "table_oldest_generated_at": payload["table_oldest_generated_at"],
        "table_newest_generated_at": payload["table_newest_generated_at"],
        "database_revision": payload["database_revision"],
        "available_timestamp_column_exists": payload["available_timestamp_column_exists"],
        "missing_boolean_counts": dict(missing_evidence),
        "missing_continuous_counts": dict(missing_features),
        "normalization_rejections": invalid,
        "available_unknown_count": len(normalized),
        "request_time_is_generation_proxy": True,
        "reference_period": (
            "confirmed_at + frozen 90s; derived, not an independently stored timestamp"
        ),
        "full_market_opportunity_population_proven": False,
        "limits": [
            "SHA256 proves file identity, not total population completeness",
            "census proves persisted snapshot transfer; missing evaluations remain unknown",
            "WAIT/rejected and duplicate episode evaluations are not separately persisted",
            "generated_at is evaluation clock, not database commit/public availability time",
            "unknown available stays null; strict validation rejects unverified timing",
            "zero-signal days alone neither prove a collection outage nor prove full coverage",
        ],
    }


def execute(source: Path, source_sha: str, output: Path, previous: Path | None = None) -> None:
    if digest(source) != source_sha:
        raise ValueError("Source export checksum mismatch")
    payload = json.loads(source.read_bytes())
    rows, manifest = verify(payload)
    if previous is not None:
        prior = json.loads(previous.read_bytes())
        verify(prior)
        present = {row["id"]: row for row in payload["rows"]}
        overlap = [
            row
            for row in prior["rows"]
            if instant(payload["start"]) <= instant(row["generated_at"]) < instant(payload["end"])
        ]
        manifest["previous_comparison"] = {
            "source_sha256": digest(previous),
            "overlap_rows": len(overlap),
            "missing_ids": [row["id"] for row in overlap if row["id"] not in present],
            "changed_frozen_ids": [
                row["id"] for row in overlap if row["id"] in present and row != present[row["id"]]
            ],
        }
    manifest["source_sha256"] = source_sha
    output.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(source, output / "source.json")
    write_json(output / "signals.json", rows)
    write_json(output / "manifest.json", manifest)
    seal(output)


def main() -> None:
    parser = argparse.ArgumentParser(description="核验只读生产导出；未知 available 保持未知")
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    execute(args.source, args.source_sha, args.output, args.previous)


if __name__ == "__main__":
    main()

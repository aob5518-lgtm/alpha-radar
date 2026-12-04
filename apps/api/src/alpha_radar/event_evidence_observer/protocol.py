from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from alpha_radar.event_signal_calibration.config import CONTINUOUS, EVIDENCE

VERSION = "event-evidence-observer-v1.1"
WS_URL = "wss://fstream.binance.com/market/stream?streams=btcusdt@markPrice@1s/ethusdt@markPrice@1s"
TIME_URL = "https://fapi.binance.com/fapi/v1/time"
NS = 1_000_000_000
MIB = 1024 * 1024
MAX_INDEX = 20_000
MAX_TARGETS = 4096
MAX_PAGE_BYTES = 2 * MIB
COLUMNS = (
    "id",
    "asset_id",
    "market_instrument_id",
    "reference_instrument_id",
    "symbol",
    "horizon_minutes",
    "version",
    "settlement_version",
    "direction",
    "score",
    "episode_at",
    "confirmed_at",
    "generated_at",
    "expires_at",
    "reference_price",
    "reference_source",
    "assessment",
)


def encoded(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def sha(value: object) -> str:
    return hashlib.sha256(encoded(value)).hexdigest()


def timestamp(value: str) -> int:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timezone_required")
    # Preserve PostgreSQL microseconds for composite cursor and time qualification.
    delta = parsed.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86400 + delta.seconds) * NS + delta.microseconds * 1000


def utc(value: int) -> str:
    return (
        datetime.fromtimestamp(value // NS, UTC)
        .replace(microsecond=(value % NS) // 1000)
        .isoformat()
    )


@dataclass(frozen=True)
class Stamp:
    utc_ns: int
    mono_ns: int
    session: str

    def record(self) -> dict[str, Any]:
        return asdict(self)


class Clock:
    def __init__(self) -> None:
        self.session = str(uuid4())
        self.previous: Stamp | None = None
        self.healthy = True

    def read(self) -> Stamp:
        stamp = Stamp(time.time_ns(), time.monotonic_ns(), self.session)
        self.check(stamp)
        return stamp

    def check(self, stamp: Stamp) -> None:
        if self.previous is not None:
            wall = stamp.utc_ns - self.previous.utc_ns
            mono = stamp.mono_ns - self.previous.mono_ns
            if mono < 0 or abs(wall - mono) > NS // 10:
                self.healthy = False  # Latched for the entire session; never rewrite old times.
        self.previous = stamp


def source_key(row: dict[str, Any]) -> str:
    return f"event_shadow_signals:{row['version']}:{UUID(row['id'])}"


def qualification(row: dict[str, Any]) -> str:
    """Only frozen, decision-time fields. No outcomes or recomputed features."""
    try:
        for name in ("id", "asset_id", "market_instrument_id", "reference_instrument_id"):
            UUID(row[name])
        if set(row) != set(COLUMNS):
            return "source_columns_mismatch"
        a = row["assessment"]
        if row["version"] != "event-signal-v1" or row["settlement_version"] != "event-shadow-v1":
            return "strategy_version_mismatch"
        if row["symbol"] not in ("BTCUSDT", "ETHUSDT") or row["horizon_minutes"] not in (10, 30):
            return "unsupported_market"
        if a["state"] not in ("HIGHER", "LOWER", "STRONG_HIGHER", "STRONG_LOWER"):
            return "unsupported_original_identity"
        if (
            a["direction"] != row["direction"]
            or a["score"] != row["score"]
            or timestamp(a["as_of"]) != timestamp(row["confirmed_at"])
            or (row["direction"] == "higher") != a["state"].endswith("HIGHER")
        ):
            return "assessment_identity_mismatch"
        if row["direction"] not in ("higher", "lower") or not 75 <= row["score"] <= 100:
            return "invalid_score_or_direction"
        if a["state"].startswith("STRONG_") and row["score"] < 85:
            return "invalid_strong_score"
        if set(EVIDENCE) - set(a["evidence"]) or set(CONTINUOUS) - set(a["features"]):
            return "incomplete_frozen_evidence"
        if any(type(a["evidence"][key]) is not bool for key in EVIDENCE):
            return "invalid_boolean_evidence"
        for key in CONTINUOUS:
            value = a["features"][key]
            if isinstance(value, bool) or not isinstance(value, int | float):
                return "invalid_continuous_evidence"
        encoded(a)  # Reject NaN/Infinity, preserve every original assessment field.
        if not isinstance(a.get("regime"), str):
            return "missing_regime"
        if timestamp(row["generated_at"]) < timestamp(row["confirmed_at"]):
            return "generation_before_confirmation"
    except (ValueError, KeyError, TypeError):
        return "invalid_frozen_record"
    return "eligible"

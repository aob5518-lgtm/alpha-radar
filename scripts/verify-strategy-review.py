"""Verify the public review API against the disposable Compose ledger."""

import json
import os
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.error import HTTPError
from urllib.request import urlopen
from zoneinfo import ZoneInfo

BASE = os.environ.get("WEB_URL", "http://localhost:3000").rstrip("/")


def get(path):
    with urlopen(BASE + path, timeout=10) as response:
        assert response.headers["Cache-Control"] == "no-store"
        return json.load(response), response.headers.get("X-Review-Cache")


simulator, _ = get("/api/v1/event-simulator")
active = simulator["session"]
archived = next(row for row in simulator["sessions"] if row["status"] == "archived")
anchor = (
    datetime.fromisoformat(archived["started_at"]).astimezone(ZoneInfo("Asia/Kuala_Lumpur")).date()
)
prefix = "/api/v1/event-reviews"
for period in ("daily", "weekly", "monthly"):
    path = f"{prefix}?session_id={archived['id']}&period={period}&date={anchor}"
    review, _ = get(path)
    assert review["session"]["id"] == archived["id"]
    assert review["timezone"] == "Asia/Kuala_Lumpur"
    assert review["warnings"]["count"] is None
    performance = review["performance"]
    assert performance["opened"] == performance["settled"] == 2
    assert performance["valid"]["wins"] == performance["valid"]["losses"] == 1
    assert Decimal(performance["opening"]) == 10000
    assert Decimal(performance["closing"]) == 9980
    assert Decimal(performance["net_pnl"]) == -20
    assert len(review["groups"]["combinations"]) == 4
    repeated, cached = get(path)
    assert repeated["fingerprint"] == review["fingerprint"] and cached in (
        "HIT",
        "MISS",
    )
    fresh, cached = get(path + "&refresh=true")
    assert cached == "MISS" and fresh["fingerprint"] == review["fingerprint"]
    assert fresh["observed_through"] >= repeated["observed_through"]
    assert fresh["signal_scope_until"] == fresh["warnings"]["observed_through"]
    assert fresh["signal_scope_until"] < fresh["observed_through"]
    assert fresh["signal_quality"]["resolved"] == 2

current, _ = get(f"{prefix}?period=monthly&date={anchor}")
assert current["session"]["id"] == active["id"]
assert current["performance"]["settled"] == 0
assert Decimal(current["performance"]["opening"]) == 2000
assert current["performance"]["valid"]["win_rate"] is None
future = (datetime.now(ZoneInfo("Asia/Kuala_Lumpur")).date() + timedelta(days=1)).isoformat()
for params in ("period=yearly", "session_id=not-a-uuid", f"date={future}"):
    try:
        get(f"{prefix}?{params}")
    except HTTPError as error:
        assert error.code == 422, error.code
    else:
        raise AssertionError("Invalid review input was accepted")
print(
    "Review HTTP contract, complete settlements, calendar periods and session isolation verified."
)

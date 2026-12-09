"""Verify the bilingual paper deployment and its read-only public contract."""

import json
import os
from decimal import Decimal
from urllib.error import HTTPError
from urllib.request import Request, urlopen

base = os.environ.get("WEB_URL", "http://localhost:3000").rstrip("/")
for locale, headline, badge in (
    ("en", "Event Contracts · Automated Paper Betting", "PAPER MODE"),
    ("zh-CN", "事件合约 · 模拟自动下注", "模拟模式"),
):
    page = Request(
        base + "/event-contracts?mode=paper",
        headers={"Cookie": f"alpha_radar_locale={locale}"},
    )
    with urlopen(page, timeout=20) as response:
        source = response.read().decode()
        assert headline in source and badge in source and "Binance Index" in source
        assert 'href="/event-contracts"' in source
        assert all(f'href="{route}"' in source for route in ("/events", "/analyst"))

path = base + "/api/v1/event-simulator"
with urlopen(path, timeout=15) as response:
    state = json.load(response)
    assert response.status == 200 and "no-store" in response.headers["Cache-Control"]
assert {(signal["symbol"], signal["horizon_minutes"]) for signal in state["signals"]} == {
    (symbol, horizon) for symbol in ("BTCUSDT", "ETHUSDT") for horizon in (10, 30, 60, 1440)
}
assert Decimal(state["defaults"]["starting_bankroll"]) == 10000
assert Decimal(state["defaults"]["payout_10m"]) == Decimal("1.80")
assert state["defaults"]["allow_regular_signals"] is False
for method in ("POST", "PATCH"):
    request = Request(path, method=method, data=b"{}", headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=10):
            raise AssertionError("Unauthenticated change was allowed")
    except HTTPError as exc:
        assert exc.code == 401, exc.code
if os.environ.get("EVENT_SIMULATOR_ADMIN_TOKEN") == "disposable-compose-test-operator-token":
    session_id = state["current_session_id"]
    assert session_id and state["session"]["status"] == "running"
    for action, status, manual in (
        ("pause", "paused", False),
        ("shadow", "paused", True),
        ("start", "running", False),
    ):
        request = Request(
            path,
            method="PATCH",
            data=json.dumps({"session_id": session_id, "action": action}).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer disposable-compose-test-operator-token",
            },
        )
        with urlopen(request, timeout=10) as response:
            patched = json.load(response)
        with urlopen(path, timeout=10) as response:
            reloaded = json.load(response)["session"]
        for session in (patched, reloaded):
            assert session["id"] == session_id and session["status"] == status
            assert (session["manual_shadow_at"] is not None) == manual
    print("Authenticated paper controls persisted across independent HTTP requests.")
print("Bilingual simulator route, protected controls, and four live card identities verified.")

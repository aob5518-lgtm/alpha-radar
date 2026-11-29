"""Verify Semi-Auto defaults and browser authorization on the integration stack."""

import json
import os
import sys
from decimal import Decimal
from http.cookies import SimpleCookie
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

base = os.environ.get("WEB_URL", "http://127.0.0.1:3000").rstrip("/")
path = base + "/api/v1/event-semi-auto"
pairing_link = sys.stdin.read().strip()
pairing = parse_qs(urlsplit(pairing_link).fragment)["pair"][0]

for method, target in (("GET", path), ("PATCH", path + "/settings")):
    request = Request(target, method=method, headers={"Content-Type": "application/json"},
                      data=b"{}" if method == "PATCH" else None)
    try:
        with urlopen(request, timeout=20):
            raise AssertionError("Operator authorization was bypassed.")
    except HTTPError as exc:
        assert exc.code == 401, exc.code
        assert "no-store" in exc.headers["Cache-Control"]

session = path + "/session"
same_origin = {"Origin": base, "Content-Type": "application/json"}
pairing_data = json.dumps({"code": pairing}).encode()


def session_request(method, url=session, headers=None, expected=204, data=None):
    req = Request(url, method=method, headers=headers or {}, data=data)
    try:
        with urlopen(req, timeout=20) as response:
            assert response.status == expected, response.status
            assert "no-store" in response.headers["Cache-Control"]
            return response.headers
    except HTTPError as exc:
        assert exc.code == expected, exc.code


session_request("GET", expected=401)
session_request("POST", headers=same_origin, data=b'{"code":"wrong"}', expected=401)
session_request("POST", headers={"Content-Type": "application/json"}, data=pairing_data, expected=403)
granted = session_request("POST", headers=same_origin, data=pairing_data)
session_request("POST", headers=same_origin, data=pairing_data, expected=401)
cookies = SimpleCookie(granted["Set-Cookie"])
name, = cookies.keys()
cookie = cookies[name]
assert name == "__Secure-alpha_radar_operator"
assert cookie["httponly"] and cookie["secure"] and cookie["samesite"] == "strict"
assert cookie["domain"] == "" and cookie["path"] == "/api/v1/event-semi-auto"
assert cookie["max-age"] == "2592000" and cookie.value != pairing
credential = {"Cookie": f"{name}={cookie.value}"}
session_request("GET", headers=credential)
request = Request(path, headers=credential)
with urlopen(request, timeout=20) as response:
    state = json.load(response)
    assert "no-store" in response.headers["Cache-Control"]
assert state["enabled"] is False and state["acknowledged"] is False
assert state["live_execution_enabled"] is False
health = {adapter["adapter"]: adapter for adapter in state["execution_adapters"]}
assert set(health) == {"MANUAL", "MOBILE_HANDOFF", "RESEARCH_DISABLED"}
assert health["MANUAL"]["healthy"] and health["MOBILE_HANDOFF"]["healthy"]
assert not health["RESEARCH_DISABLED"]["available"]
assert not state["intents"] and not state["active"] and not state["history"]
assert state["real"]["bets"] == 0
settings = state["settings"]
assert settings["markets"] == ["BTCUSDT", "ETHUSDT"] and settings["horizons"] == [10, 30]
assert settings["minimum_score"] == 85 and Decimal(settings["max_drift_atr"]) == Decimal(".25")
assert Decimal(settings["minimum_payout_10m"]) == Decimal("1.80")
assert Decimal(settings["minimum_payout_30m"]) == Decimal("1.80")
assert Decimal(settings["fixed_stake"]) == 10 and Decimal(settings["max_stake"]) == 25
assert Decimal(settings["max_daily_loss"]) == 50
assert settings["max_active_real_bets"] == 1 and settings["max_consecutive_losses"] == 3
assert settings["cooldown_minutes"] == 120
assert len(state["signals"]) == 4

session_request("GET", path + "/alerts", headers=credential, expected=200)
session_request("GET", path + "/mac-executor/observation", headers=credential, expected=401)
session_request("GET", headers={"X-Alpha-Radar-Operator-Session": cookie.value}, expected=401)
session_request("DELETE", headers={**credential, "Origin": "https://other.invalid"}, expected=403)
session_request("DELETE", headers=credential, expected=403)
session_request("GET", headers=credential)
cleared = session_request("DELETE", headers={**same_origin, **credential})
assert SimpleCookie(cleared["Set-Cookie"])[name]["max-age"] == "0"
session_request("GET", headers=credential, expected=401)
print("Verified single-use pairing, private ledger and alerts, same-origin writes, and revocation.")

for locale, modes, paper_title in (
    ("en", ("Shadow", "Paper", "Semi-Auto"), "Event Contracts · Automated Paper Betting"),
    ("zh-CN", ("影子观察", "模拟下注", "半自动"), "事件合约 · 模拟自动下注"),
):
    with urlopen(Request(base + "/event-contracts", headers={
        "Cookie": f"alpha_radar_locale={locale}",
    }), timeout=20) as response:
        body = response.read().decode()
        assert paper_title in body and all(mode in body for mode in modes)
print("Bilingual Paper default, private ledger, four cards and disabled Semi-Auto defaults verified.")

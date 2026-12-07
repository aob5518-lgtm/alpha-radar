"""Verify browser authorization and retired endpoints without exposing the pairing code."""

import json
import os
import sys
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

base = os.environ.get("WEB_URL", "http://localhost:3000").rstrip("/")
code = parse_qs(urlsplit(sys.stdin.readline().strip()).fragment)["pair"][0]
api = "/api/event-semi-auto"


def request(path, expected, method="GET", cookie="", body=None, origin=None):
    headers = {"Cookie": cookie, "Content-Type": "application/json"}
    if origin:
        headers["Origin"] = origin
    payload = json.dumps(body).encode() if body is not None else None
    req = Request(base + path, data=payload, method=method, headers=headers)
    try:
        with urlopen(req, timeout=20) as response:
            assert response.status == expected, response.status
            return response.read().decode(), response.headers
    except HTTPError as exc:
        assert exc.code == expected, (path, exc.code, expected)
        return "", exc.headers


content, _ = request("/event-contracts", 200, cookie="alpha_radar_locale=zh-CN")
assert "实时信号" in content and "模拟下注" in content and "半自动" not in content
content, _ = request("/event-contracts?mode=semi-auto", 200, cookie="alpha_radar_locale=zh-CN")
assert "旧半自动通知已归档" in content
request("/api/v1/event-alerts/live", 200)
monitor, _ = request("/api/v1/event-alerts/monitor", 200)
assert [(row["symbol"], row["horizon_minutes"]) for row in json.loads(monitor)["signals"]] == [
    (symbol, horizon) for symbol in ("BTCUSDT", "ETHUSDT") for horizon in (10, 30, 60, 1440)
]
request("/api/v1/event-semi-auto/mac-executor/observation", 404)
request(api + "/settings", 404, method="POST", body={}, origin=base)
request(api + "/alerts/devices", 401)
request(api + "/session", 403, method="POST", body={"code": code}, origin="https://example.org")
_, headers = request(api + "/session", 204, method="POST", body={"code": code}, origin=base)
cookie = headers["Set-Cookie"].split(";", 1)[0]
assert "HttpOnly" in headers["Set-Cookie"] and "Secure" in headers["Set-Cookie"]
request(api + "/session", 204, cookie=cookie)
request(api + "/alerts/devices", 200, cookie=cookie)
model_path = api + "/simulator/review-model"
request(model_path, 401)
model, _ = request(model_path, 200, cookie=cookie)
assert not json.loads(model)["has_key"]
review_model = {
    "base_url": "https://api.example.com/v1",
    "model_id": "disposable-test-model",
    "api_key": "disposable-test-key",
    "automatic": False,
}
request(model_path, 403, method="PUT", cookie=cookie, body=review_model, origin="https://example.org")
saved, _ = request(model_path, 200, method="PUT", cookie=cookie, body=review_model, origin=base)
assert "disposable-test-key" not in saved
assert json.loads(saved) == {
    "base_url": review_model["base_url"], "model_id": review_model["model_id"],
    "has_key": True, "automatic": False,
}
readback, _ = request(model_path, 200, cookie=cookie)
assert json.loads(saved) == json.loads(readback)
request(
    model_path, 422, method="PUT", cookie=cookie, origin=base,
    body={**review_model, "api_key": "", "base_url": "https://other.example.com/v1"},
)
request("/api/v1/event-reviews/internal-model", 404)
state, _ = request("/api/v1/event-simulator", 200)
session = json.loads(state)["session"]
session_id = session["id"]
settings = {"enabled": False, "loss_limit": 10, "win_target": 1}
settings_path = api + "/simulator/recovery-settings"
payload = {"session_id": session_id, "settings": settings}
request(settings_path, 401, method="PUT", body=payload, origin=base)
request(settings_path, 403, method="PUT", cookie=cookie, body=payload, origin="https://example.org")
request(
    settings_path, 422, method="PUT", cookie=cookie, origin=base,
    body={"session_id": session_id, "settings": {**settings, "loss_limit": 11}},
)
controls = api + "/simulator"
for action in ("pause", "shadow", "start"):
    control, _ = request(
        controls, 200, method="PATCH", cookie=cookie,
        body={"session_id": session_id, "action": action}, origin=base,
    )
    changed = json.loads(control)
    assert changed["status"] == ("running" if action == "start" else "paused")
    assert bool(changed["manual_shadow_at"]) == (action == "shadow")
    if action == "shadow":
        saved, _ = request(settings_path, 200, method="PUT", cookie=cookie, body=payload, origin=base)
        assert json.loads(saved) == settings
        state, _ = request("/api/v1/event-simulator", 200)
        readback = json.loads(state)
        assert readback["recovery_settings"] == settings
        assert readback["session"]["manual_shadow_at"] == changed["manual_shadow_at"]
        assert readback["session"]["current_bankroll"] == session["current_bankroll"]
        horizons = {
            "horizons": [10, 30, 60, 1440], "payout_10m": "1.80",
            "payout_30m": "1.80", "payout_60m": "1.75", "payout_1440m": "1.85",
        }
        horizon_path = api + "/simulator/horizon-settings"
        horizon_payload = {"session_id": session_id, "settings": horizons}
        request(horizon_path, 401, method="PUT", body=horizon_payload, origin=base)
        request(horizon_path, 200, method="PUT", cookie=cookie, body=horizon_payload, origin=base)
        state, _ = request("/api/v1/event-simulator", 200)
        expanded = json.loads(state)
        assert len(expanded["signals"]) == 8
        assert expanded["session"]["manual_shadow_at"] == changed["manual_shadow_at"]
        assert expanded["session"]["current_bankroll"] == session["current_bankroll"]
request(api + "/session", 401, method="POST", body={"code": code}, origin=base)
request(api + "/session", 204, method="DELETE", cookie=cookie, origin=base)
request(api + "/alerts/devices", 401, cookie=cookie)
request(settings_path, 401, method="PUT", cookie=cookie, body=payload, origin=base)
print("Browser authorization, revocation, simulator controls and recovery settings verified.")

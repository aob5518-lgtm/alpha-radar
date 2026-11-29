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
request("/api/v1/event-semi-auto/mac-executor/observation", 404)
request(api + "/settings", 404, method="POST", body={}, origin=base)
request(api + "/alerts/devices", 401)
request(api + "/session", 403, method="POST", body={"code": code}, origin="https://example.org")
_, headers = request(api + "/session", 204, method="POST", body={"code": code}, origin=base)
cookie = headers["Set-Cookie"].split(";", 1)[0]
assert "HttpOnly" in headers["Set-Cookie"] and "Secure" in headers["Set-Cookie"]
request(api + "/session", 204, cookie=cookie)
request(api + "/alerts/devices", 200, cookie=cookie)
request(api + "/session", 401, method="POST", body={"code": code}, origin=base)
request(api + "/session", 204, method="DELETE", cookie=cookie, origin=base)
request(api + "/alerts/devices", 401, cookie=cookie)
print("Live default, archive compatibility, retired routes and private notification session verified.")

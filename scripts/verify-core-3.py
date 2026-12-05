"""Read-only bilingual product SSR and legacy-route verification."""

import json
import os
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


class Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []
        self.parts: list[str] = []
        self.hidden = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.hidden = True
        values = dict(attrs)
        if tag == "a" and (href := values.get("href")):
            self.links.append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self.hidden = False

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)

    @property
    def text(self) -> str:
        return " ".join(" ".join(self.parts).split())


def fetch(path: str, locale: str = "en") -> tuple[Page, str]:
    base = os.environ.get("WEB_URL", "http://localhost:3000").rstrip("/")
    request = Request(base + path, headers={"Cookie": f"alpha_radar_locale={locale}"})
    with urlopen(request, timeout=30) as response:
        if response.status != 200:
            raise RuntimeError(f"{path}: HTTP {response.status}")
        page = Page()
        page.feed(response.read().decode("utf-8"))
        return page, urlparse(response.geturl()).path


def bitcoin_instrument_id() -> str:
    base = os.environ.get("API_URL", "http://localhost:8000").rstrip("/")
    with urlopen(
        f"{base}/api/v1/market-instruments?provider=bybit&instrument_type=perpetual",
        timeout=30,
    ) as response:
        payload = json.load(response)
    return next(
        item["id"] for item in payload["items"] if item["provider_instrument_id"] == "BTCUSDT"
    )


def verify_market_history_and_chart_removal(bybit_instrument_id: str) -> None:
    api = os.environ.get("API_URL", "http://localhost:8000").rstrip("/")
    web = os.environ.get("WEB_URL", "http://localhost:3000").rstrip("/")
    # The Compose seed writes deterministic candles for the mock Bitcoin instrument.
    with urlopen(
        f"{api}/api/v1/market-instruments?provider=mock&instrument_type=spot", timeout=30
    ) as response:
        instrument_id = next(
            item["id"]
            for item in json.load(response)["items"]
            if item["provider_instrument_id"] == "BTC-USD-SAMPLE"
        )
    history = f"/api/v1/market-instruments/{instrument_id}/history?interval=1h&limit=2"
    with urlopen(api + history, timeout=30) as response:
        payload = json.load(response)
    assert payload["market_instrument_id"] == instrument_id
    assert payload["interval"] == "1h" and len(payload["items"]) == 2
    for path in ("/chart", f"/chart?instrument={bybit_instrument_id}", history):
        try:
            with urlopen(web + path, timeout=30) as response:
                raise RuntimeError(f"Retired {path} returned HTTP {response.status}")
        except HTTPError as error:
            if error.code != 404:
                raise


def require(page: Page, *values: str) -> None:
    for value in values:
        if value not in page.text:
            raise RuntimeError(f"Missing rendered Core 3 contract: {value}")


def verify_locale(locale: str, instrument_id: str) -> None:
    expected = (
        {
            "events": "Market-moving events",
            "analyst": "AI Analyst",
            "event_columns": (
                "Importance",
                "Actual",
                "Forecast",
                "Previous",
                "Affected assets",
            ),
            "disabled": "AI integration is not enabled",
        }
        if locale == "en"
        else {
            "events": "影响市场的事件",
            "analyst": "AI 分析师",
            "event_columns": (
                "重要性",
                "实际值",
                "预测值",
                "前值",
                "受影响资产",
            ),
            "disabled": "AI 集成尚未启用",
        }
    )
    events, _ = fetch("/events", locale)
    require(events, expected["events"], *expected["event_columns"])
    analyst, _ = fetch(f"/analyst?instrument={instrument_id}&interval=1h", locale)
    require(analyst, expected["analyst"], expected["disabled"], "BTCUSDT", "1h")
    default_analyst, _ = fetch("/analyst", locale)
    require(default_analyst, "BTCUSDT", "1h")
    for page in (events, analyst, default_analyst):
        if any(link.partition("?")[0] == "/chart" for link in page.links):
            raise RuntimeError("Retired chart still has a navigation link")
        if "Demo Data" in page.text or "演示数据" in page.text:
            raise RuntimeError("Core 3 rendered archived demo intelligence")


def verify_redirects() -> None:
    destinations = {
        "/": "/events",
        "/radar": "/events",
        "/discover": "/events",
        "/discover/themes": "/events",
        "/strategy": "/analyst",
        "/strategy/cycle": "/analyst",
        "/watchlist": "/events",
        "/alerts": "/events",
        "/assets": "/events",
    }
    for source, expected in destinations.items():
        _, final_path = fetch(source)
        if final_path != expected:
            raise RuntimeError(f"{source} redirected to {final_path}, expected {expected}")
    _, source_path = fetch("/radar/sources?source=mock-source")
    if source_path != "/radar/sources":
        raise RuntimeError("Internal Source audit route was unexpectedly redirected")


if __name__ == "__main__":
    instrument_id = bitcoin_instrument_id()
    verify_locale("en", instrument_id)
    verify_locale("zh-CN", instrument_id)
    verify_market_history_and_chart_removal(instrument_id)
    verify_redirects()
    print("Bilingual pages, Analyst context, shared history and chart removal passed.")

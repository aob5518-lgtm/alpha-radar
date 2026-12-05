from typing import cast

from fastapi.routing import APIRoute, APIWebSocketRoute

from alpha_radar.api.v1.market_data import instruments_router
from alpha_radar.market_data.providers.bybit import BybitMarketDataProvider
from alpha_radar.worker import app


def test_chart_stream_removed_but_shared_market_collection_is_retained() -> None:
    paths = {
        route.path
        for route in instruments_router.routes
        if isinstance(route, APIRoute | APIWebSocketRoute)
    }
    assert "/market-instruments/{instrument_id}/stream" not in paths
    assert "/market-instruments/{instrument_id}/history" in paths
    assert "/market-instruments/{instrument_id}/quote" in paths
    assert not hasattr(BybitMarketDataProvider, "stream_market")
    schedule = cast(
        dict[str, object],
        app.conf.beat_schedule,  # pyright: ignore[reportUnknownMemberType]
    )
    assert "market-data-quotes-every-45-seconds" in schedule
    assert {
        f"market-data-candles-{interval}"
        for interval in ("1m", "5m", "15m", "1h", "4h", "1d", "1w")
    } <= schedule.keys()

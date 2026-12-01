-- psql -XqAt -v ON_ERROR_STOP=1 -v start=... -v end=... -f <this file>
BEGIN READ ONLY ISOLATION LEVEL REPEATABLE READ;
SET LOCAL statement_timeout = '20s';
SET LOCAL TIME ZONE 'UTC';

SELECT json_build_array('candle', i.provider_instrument_id, c.provider, c.interval,
                        c.open_time, c.close_time, c.open, c.high, c.low, c.close,
                        c.volume, c.ingested_at)
FROM market_candles AS c
JOIN market_instruments AS i ON i.id = c.market_instrument_id AND i.asset_id = c.asset_id
WHERE i.provider_instrument_id IN ('BTCUSDT', 'ETHUSDT')
  AND i.provider = c.provider AND i.status = 'active' AND c.is_closed
  AND (c.provider = 'bybit' AND i.instrument_type = 'perpetual' AND c.interval IN ('1m', '5m', '15m')
       OR c.provider = 'binance_index' AND i.instrument_type = 'index' AND c.interval = '1m')
  AND c.open_time >= :'start'::timestamptz - INTERVAL '21 hours'
  AND c.open_time < :'end'::timestamptz AND c.close_time <= :'end'::timestamptz
ORDER BY i.provider_instrument_id, c.provider, c.interval, c.open_time;

SELECT json_build_array('quote', i.provider_instrument_id, q.observed_at,
                        q.provider_timestamp, q.ingested_at)
FROM market_quotes AS q JOIN market_instruments AS i ON i.id = q.market_instrument_id
WHERE i.provider_instrument_id IN ('BTCUSDT', 'ETHUSDT')
  AND i.provider = 'bybit' AND i.instrument_type = 'perpetual' AND i.status = 'active'
  AND q.provider = 'bybit' AND q.price > 0
  AND q.observed_at >= :'start'::timestamptz - INTERVAL '2 minutes'
  AND q.observed_at < :'end'::timestamptz
ORDER BY i.provider_instrument_id, q.observed_at;

SELECT json_build_array('macro', created_at, detected_at, updated_at,
                        scheduled_at, actual_release_at, scheduled_date)
FROM events
WHERE category = 'macro' AND importance IN ('critical', 'high')
  AND status NOT IN ('cancelled', 'superseded', 'rumored')
  AND (scheduled_at BETWEEN :'start'::timestamptz - INTERVAL '30 minutes'
                        AND :'end'::timestamptz + INTERVAL '30 minutes'
       OR actual_release_at BETWEEN :'start'::timestamptz - INTERVAL '30 minutes'
                                AND :'end'::timestamptz + INTERVAL '30 minutes'
       OR scheduled_date BETWEEN (:'start'::timestamptz - INTERVAL '2 days')::date
                             AND (:'end'::timestamptz + INTERVAL '1 day')::date)
ORDER BY detected_at;
COMMIT;

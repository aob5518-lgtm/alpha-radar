-- Exports closed index candles for post-hoc diagnostics only.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '20s';
SET LOCAL TIME ZONE 'UTC';
WITH bounds AS (
    SELECT min(confirmed_at) - interval '30 minutes' AS starts,
           max(expires_at) AS ends
    FROM event_shadow_signals
    WHERE version = 'event-signal-v1'
)
SELECT coalesce(jsonb_agg(jsonb_build_object(
    'symbol', i.provider_instrument_id, 'open_time', c.open_time, 'close_time', c.close_time,
    'open', c.open, 'high', c.high, 'low', c.low, 'close', c.close
) ORDER BY i.provider_instrument_id, c.open_time), '[]')
FROM market_candles c
JOIN market_instruments i ON i.id = c.market_instrument_id
CROSS JOIN bounds b
WHERE c.provider = 'binance_index' AND i.provider = 'binance_index'
  AND i.provider_instrument_id IN ('BTCUSDT', 'ETHUSDT') AND c.interval = '1m'
  AND c.is_closed AND c.open_time >= b.starts AND c.close_time <= b.ends;
COMMIT;

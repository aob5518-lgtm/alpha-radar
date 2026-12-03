-- Run with psql -XqAt -v ON_ERROR_STOP=1. Contains production research data.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '20s';
SET LOCAL TIME ZONE 'UTC';

WITH run AS (
    SELECT * FROM event_simulation_sessions WHERE status <> 'archived'
)
SELECT jsonb_build_object(
    'as_of', transaction_timestamp(),
    'run', to_jsonb(run),
    'signals', (
        SELECT coalesce(jsonb_agg(
            to_jsonb(s) || jsonb_build_object(
                'decided_at', d.decided_at,
                'reason', d.reason,
                'closed_trigger_ingested_at', (
                    SELECT c.ingested_at
                    FROM market_candles c
                    JOIN market_instruments i ON i.id = c.market_instrument_id
                    WHERE i.provider = 'bybit' AND i.provider_instrument_id = s.symbol
                      AND c.provider = 'bybit' AND c.market_instrument_id = s.market_instrument_id
                      AND c.asset_id = s.asset_id AND c.is_closed AND c.close_time = s.confirmed_at
                      AND c.interval = (CASE s.horizon_minutes WHEN 10 THEN '1m' ELSE '5m' END)::market_interval
                      AND c.open_time = s.confirmed_at - CASE s.horizon_minutes
                          WHEN 10 THEN interval '1 minute' ELSE interval '5 minutes' END
                )
            ) ORDER BY s.generated_at, s.id
        ), '[]'::jsonb)
        FROM event_shadow_signals s
        LEFT JOIN event_simulation_decisions d
          ON d.event_signal_id = s.id AND d.simulation_session_id = run.id
        WHERE s.confirmed_at >= run.created_at
          AND s.generated_at <= transaction_timestamp() AND s.version = run.signal_version
          AND (s.assessment->>'state' IN ('STRONG_HIGHER', 'STRONG_LOWER') OR d.decided_at IS NOT NULL)
    ),
    'bets', (
        SELECT coalesce(jsonb_agg(to_jsonb(b) ORDER BY b.settlement_sequence, b.id), '[]'::jsonb)
        FROM event_paper_bets b WHERE b.simulation_session_id = run.id
    )
)
FROM run;
COMMIT;

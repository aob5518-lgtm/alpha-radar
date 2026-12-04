-- Read-only, complete persisted signal population by generated_at, [start, end).
-- No joins to bets, outcomes, alerts or accounts. No eligibility/result filters.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '20s';
SET LOCAL lock_timeout = '2s';
SET LOCAL TIME ZONE 'UTC';
WITH selected AS MATERIALIZED (
    SELECT id, asset_id, market_instrument_id, reference_instrument_id,
           symbol, horizon_minutes, version, settlement_version, direction, score,
           episode_at, confirmed_at, generated_at, expires_at, reference_price,
           reference_source, assessment
    FROM event_shadow_signals
    WHERE generated_at >= :'start'::timestamptz AND generated_at < :'end'::timestamptz
), census AS (
    SELECT date_trunc('day', generated_at) AS day_utc, symbol, horizon_minutes,
           version, assessment->>'state' AS state, count(*) AS count
    FROM selected
    GROUP BY 1, 2, 3, 4, 5
)
SELECT jsonb_build_object(
    'format', 'calibration-production-export.1',
    'start', :'start'::timestamptz, 'end', :'end'::timestamptz,
    'snapshot_at', transaction_timestamp(),
    'transaction_read_only', current_setting('transaction_read_only'),
    'isolation', current_setting('transaction_isolation'),
    'database_revision', (SELECT version_num FROM alembic_version),
    'scope_count', (SELECT count(*) FROM selected),
    'scope_unique_ids', (SELECT count(DISTINCT id) FROM selected),
    'table_count', (SELECT count(*) FROM event_shadow_signals),
    'table_oldest_generated_at', (SELECT min(generated_at) FROM event_shadow_signals),
    'table_newest_generated_at', (SELECT max(generated_at) FROM event_shadow_signals),
    'available_timestamp_column_exists', EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'event_shadow_signals'
          AND column_name IN ('available_at', 'committed_at', 'inserted_at')
    ),
    'census', (SELECT coalesce(jsonb_agg(to_jsonb(census) ORDER BY day_utc, symbol,
                                         horizon_minutes, version, state), '[]') FROM census),
    'rows', (SELECT coalesce(jsonb_agg(to_jsonb(selected) ORDER BY generated_at, id), '[]')
             FROM selected)
);
COMMIT;

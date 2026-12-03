-- psql -XqAt -v ON_ERROR_STOP=1, redirect stdout to a private research location.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '20s';
SET LOCAL TIME ZONE 'UTC';

SELECT jsonb_build_object(
    'as_of', transaction_timestamp(),
    'sessions', coalesce((SELECT jsonb_agg(to_jsonb(r) ORDER BY created_at, id)
        FROM event_simulation_sessions r), '[]'),
    'signals', coalesce((SELECT jsonb_agg(to_jsonb(s) ORDER BY generated_at, id)
        FROM event_shadow_signals s WHERE version = 'event-signal-v1'), '[]'),
    'decisions', coalesce((SELECT jsonb_agg(to_jsonb(d) ORDER BY decided_at, event_signal_id)
        FROM event_simulation_decisions d), '[]'),
    'bets', coalesce((SELECT jsonb_agg(to_jsonb(b) ORDER BY simulation_session_id, settlement_sequence, id)
        FROM event_paper_bets b), '[]'),
    'switches', coalesce((SELECT jsonb_agg(to_jsonb(s) ORDER BY activated_at, simulation_session_id)
        FROM event_simulation_risk_switches s), '[]'),
    'episodes', coalesce((SELECT jsonb_agg(to_jsonb(e) ORDER BY triggered_at, id)
        FROM event_shadow_recovery_episodes e), '[]'),
    'shadows', coalesce((SELECT jsonb_agg(to_jsonb(b) ORDER BY created_at, id)
        FROM event_recovery_shadow_bets b), '[]')
);
COMMIT;

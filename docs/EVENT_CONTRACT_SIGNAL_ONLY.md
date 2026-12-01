# Event Contracts · Live Signals

`/event-contracts` defaults to Live Signals. The Paper tab continues using the existing
simulation session, statistics, ledger and controls. The Chart uses the same Event Signal
V1 research inputs as before. See [Event Signal Early Warning V1](EVENT_SIGNAL_EARLY_WARNING_V1.md)
for closed-candle scores and preparation reminders.

## Reminder flow

The existing Celery worker scans committed Event Signal V1 rows every five seconds. The first
enabled scan records the activation time. Only matching frozen STRONG_HIGHER or STRONG_LOWER
rows at or above the existing strong threshold can enter the outbox after activation.
Existing upstream freshness and macro filtering are part of the frozen assessment.
The reference deadline is the earlier of the frozen signal's expiry or 60 seconds (10-minute
contract) / 120 seconds (30-minute contract) after generation. Server time anchors the UI
countdown. The signal UUID and device UUID uniquely identify a push delivery.

The shared Service Worker retains existing subscriptions, notification settings and deduplication.
Existing VAPID credentials must remain the same for the installed subscriptions to work.
Push status describes provider acceptance. Open a test notification on the target phone to
confirm actual receipt and navigation. Background vibration depends on the OS. The reminder
settings display whether the foreground browser supports vibration and has unlocked sound.

## Browser access

`EVENT_ALERTS_ENABLED=true` and `EVENT_SIGNAL_SHADOW_ENABLED=true` activate the reminder
feed. Research cards are public, and installed browser sessions authorize foreground reminders
and push-device management. The internal `/api/event-semi-auto/` cookie path remains solely
for session and reminder requests so existing browsers keep their authorization.

Issue a one-time reminder authorization link in a trusted server terminal:

```sh
docker compose exec -T api python -m alpha_radar.event_alerts.pair_browser https://radar.example.com
```

Use the actual HTTPS origin. The link expires in ten minutes and the session lasts 30 days.
Keep the link out of issue reports, analytics and proxy logs. Old intent links open the
Live Signals page with an archive status when the UUID has no matching research alert.
Use the settings' test reminder for device checks. It never creates a research or Paper record.

## Release and rollback

1. Record current release and images, verify service health, and record current Paper row counts.
2. Before replacing the legacy services, check the pending real ledger for manual follow-up:

   ```sql
   SELECT id, intent_id, status
   FROM event_real_bets
   WHERE status = 'OPEN';
   ```

   Review any unresolved handoffs or reconciliation-required intents with the operator. Preserve
   the original rows and provide the operator a restricted export for manual reconciliation.
3. Take a production database dump and restore it on an isolated PostgreSQL/TimescaleDB instance
   with the required extensions. Record the restore result and the retained Paper and live counts.
4. Roll out the merged release with its additive Alembic migration. Confirm old API paths return
   404 and the Beat schedule has `event-signal-alerts`, the shadow evaluation and Paper jobs.
   Compare retained row counts and perform browser and phone smoke checks.
5. Retire legacy environment entries and rotate or revoke execution-only credentials after the
   release has been verified. Keep the alert subscriptions and VAPID configuration.

Rollback by selecting the previous release and images. The additive migration can remain in place.
Keep execution and device-observation environment flags off if the previous release is restored.
Legacy live tables and previous notification records remain available for authorized archival review.

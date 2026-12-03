#!/usr/bin/env bash
# Run on the production Docker host for rehearsal only. All writes target the
# private clone created below. Pass the relocated candidate source tree as argument.
set -euo pipefail
umask 077
test "$(readlink -f /opt/alpha-radar/current)" = /opt/alpha-radar/releases/9bcdf83
test "$(df --output=avail /var/lib/docker | tail -1)" -gt 4000000
source_root=$(realpath "${1:?pass the candidate source tree}")
test -f "$source_root/apps/api/alembic/versions/20261203_0018_shadow_recovery.py"
test -f "$source_root/scripts/shadow-recovery-rollback-fixture.py"
work=$(mktemp -d /tmp/radar-recovery-rehearsal.XXXXXXXX)
prefix="recovery-${work##*.}"
prefix=${prefix,,}
network="$prefix-net"
pg="$prefix-pg"
cache="$prefix-redis"
api="$prefix-api"
web="$prefix-web"
worker="$prefix-worker"
cleanup() {
  for name in "$worker" "$web" "$api" "$cache" "$pg"; do
    docker rm -fv "$name" >/dev/null 2>&1 || true
  done
  docker network rm "$network" >/dev/null 2>&1 || true
  if [[ -f "$work/db.env" ]]; then rm -f -- "$work/db.env"; fi
  if [[ -f "$work/app.env" ]]; then rm -f -- "$work/app.env"; fi
}
trap cleanup EXIT
pg_image=$(docker inspect alpha-radar-postgres-1 --format '{{.Image}}')
redis_image=$(docker inspect alpha-radar-redis-1 --format '{{.Image}}')
password=$(openssl rand -hex 24)
printf 'POSTGRES_USER=radar_verify\nPOSTGRES_DB=radar_verify\nPOSTGRES_PASSWORD=%s\n' "$password" > "$work/db.env"
{
  printf 'DATABASE_URL=postgresql+asyncpg://radar_verify:%s@pg/radar_verify\n' "$password"
  printf '%s\n' 'APP_ENV=test' 'REDIS_URL=redis://cache:6379/0' \
    'CELERY_BROKER_URL=redis://cache:6379/1' 'CELERY_RESULT_BACKEND=redis://cache:6379/2' \
    'MARKET_DATA_PROVIDER=bybit' 'MARKET_DATA_INGESTION_ENABLED=false' \
    'EVENT_SIGNAL_SHADOW_ENABLED=true' 'EVENT_SIMULATOR_ENABLED=true' 'EVENT_ALERTS_ENABLED=true' \
    'EVENT_SIMULATOR_ADMIN_TOKEN='
} > "$work/app.env"
archive=${RADAR_RECOVERY_BACKUP:-$work/database.dump}
if [[ -z ${RADAR_RECOVERY_BACKUP:-} ]]; then
  docker exec alpha-radar-postgres-1 sh -c 'exec pg_dump -Fc --no-owner --no-acl -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$archive"
fi
sha256sum "$archive"
docker network create --internal "$network" >/dev/null
docker run -d --name "$pg" --network "$network" --network-alias pg --memory 640m \
  --cpus 1 --env-file "$work/db.env" "$pg_image" postgres -c shared_buffers=64MB >/dev/null
docker run -d --name "$cache" --network "$network" --network-alias cache --memory 64m "$redis_image" >/dev/null
for ((attempt=0; attempt<45; attempt++)); do
  if docker exec "$pg" pg_isready -h 127.0.0.1 -U radar_verify -d radar_verify >/dev/null; then break; fi
  sleep 1
done
sql() { docker exec -i "$pg" psql -XqAt -v ON_ERROR_STOP=1 -U radar_verify -d radar_verify "$@"; }
sql -c 'CREATE EXTENSION IF NOT EXISTS timescaledb; CREATE EXTENSION IF NOT EXISTS timescaledb_toolkit; CREATE EXTENSION IF NOT EXISTS vector; SELECT timescaledb_pre_restore();' >/dev/null
docker exec -i "$pg" pg_restore --exit-on-error --no-owner --no-acl -U radar_verify -d radar_verify < "$archive"
sql -c 'SELECT timescaledb_post_restore();' >/dev/null
test "$(sql -c 'SELECT version_num FROM alembic_version')" = 20261202_0017
snapshot="SELECT json_build_array((SELECT count(*) FROM event_paper_bets),(SELECT count(*) FROM event_simulation_sessions),(SELECT current_bankroll FROM event_simulation_sessions WHERE status <> 'archived'),(SELECT count(*) FROM event_push_devices),(SELECT count(*) FROM event_early_warning_facts),(SELECT count(*) FROM event_signal_alerts));"
sql -c "$snapshot" > "$work/before.json"
candidate() {
  docker run --rm --network "$network" --env-file "$work/app.env" --memory 210m \
    -v "$source_root:/candidate:ro" -w /candidate/apps/api -e PYTHONPATH=/candidate/apps/api/src \
    alpha-radar/api:9bcdf83 "$@"
}
candidate alembic upgrade head
test "$(sql -c 'SELECT version_num FROM alembic_version')" = 20261203_0018
test "$(sql -c "SELECT to_regclass('public.event_recovery_shadow_bets')")" = event_recovery_shadow_bets
sql -c "$snapshot" > "$work/after.json"
cmp "$work/before.json" "$work/after.json"
sql -c "
  BEGIN;
  SELECT pg_advisory_xact_lock(7852512916);
  UPDATE event_simulation_sessions SET status='paused', stopped_at=COALESCE(stopped_at, now()) WHERE status='running';
  COMMIT;
" >/dev/null
docker run -d --name "$api" --network "$network" --network-alias api --memory 210m \
  --env-file "$work/app.env" --entrypoint uvicorn alpha-radar/api:9bcdf83 \
  alpha_radar.main:app --host 0.0.0.0 --port 8000 >/dev/null
docker run -d --name "$web" --network "$network" --network-alias web --memory 225m \
  -e HOSTNAME=0.0.0.0 -e API_URL=http://api:8000 -e REDIS_URL=redis://cache:6379/0 \
  -e EVENT_SIGNAL_SHADOW_ENABLED=true -e EVENT_SIMULATOR_ENABLED=true -e EVENT_ALERTS_ENABLED=true \
  alpha-radar/web:9bcdf83 >/dev/null
docker run -d --name "$worker" --network "$network" --memory 225m \
  --env-file "$work/app.env" alpha-radar/worker:9bcdf83 \
  celery --workdir /app/apps/worker -A main.app worker --concurrency=1 --loglevel=INFO \
  --queues=celery --hostname=recovery-rollback@%h >/dev/null
for ((attempt=0; attempt<30; attempt++)); do
  if docker exec "$api" python -c "from urllib.request import urlopen; urlopen('http://api:8000/api/v1/health/ready', timeout=2)" >/dev/null 2>&1; then break; fi
  sleep 1
done
docker exec -i "$api" python - <<'PY'
import json
from urllib.request import urlopen
api = "http://api:8000"
web = "http://web:3000"
for root, path in (
    (api, "/api/v1/health/ready"),
    (web, "/events"), (web, "/chart"), (web, "/analyst"),
    (web, "/event-contracts"), (web, "/event-contracts?mode=paper"),
    (web, "/api/v1/event-simulator"), (web, "/api/v1/event-alerts/monitor"),
    (web, "/api/v1/event-alerts/live"), (web, "/api/v1/event-reviews?period=daily"),
):
    with urlopen(root + path, timeout=15) as response:
        assert response.status == 200
        body = response.read()
        if path.endswith("/event-simulator"):
            state = json.loads(body)
            assert state["session"]["status"] == "paused"
            assert state["performance"]["bets"] > 0
        if path.endswith("/health/ready"):
            assert all(json.loads(body)["checks"].get(k) for k in ("database", "redis"))
        print(path, response.status)
PY
for scenario in fixed activated draining shadow; do
  run_id=$(candidate python /candidate/scripts/shadow-recovery-rollback-fixture.py prepare "$scenario")
  docker exec -i "$api" python - "$run_id" <<'PY'
import json
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen
run = sys.argv[1]
for host in ("http://api:8000", "http://web:3000"):
    url = host + "/api/v1/event-simulator"
    for method, payload in (
        ("PATCH", {"action": "start", "session_id": run}),
        ("POST", {"settings": {}, "current_session_id": run}),
    ):
        request = Request(
            url, method=method, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + "x" * 40},
        )
        try:
            urlopen(request, timeout=10)
        except HTTPError as error:
            assert error.code == 401, (url, method, error.code)
        else:
            raise AssertionError((url, method, "unexpected mutation success"))
print("Old API and web proxy rejected resume and replacement")
PY
  test "$(sql -c "SELECT count(*) FROM event_simulation_sessions WHERE status='running'")" = 0
  docker exec -i "$worker" python - "$scenario" <<'PY'
import sys
from alpha_radar.worker import app
expected = 0 if sys.argv[1] == "shadow" else 1
for count in (expected, 0):
    result = app.send_task("alpha_radar.event_simulator.tick").get(timeout=25)
    assert result["opened"] == 0 and result["settled"] == count, (sys.argv[1], result)
    print("Old worker result", sys.argv[1], result)
PY
  candidate python /candidate/scripts/shadow-recovery-rollback-fixture.py verify "$scenario"
done
test "$(sql -c "SELECT count(*) FROM event_simulation_sessions WHERE status='running'")" = 0
test "$(sql -c 'SELECT version_num FROM alembic_version')" = 20261203_0018
test "$(readlink -f /opt/alpha-radar/current)" = /opt/alpha-radar/releases/9bcdf83
printf 'production-backup and rollback clone %s\n' "$work"

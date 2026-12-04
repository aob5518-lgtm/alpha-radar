#!/usr/bin/env bash
set -u
base=/opt/alpha-radar/shared/calibration-market-5GamkGAz
image=sha256:f6bc78562afbcd930f2b854ec00778ccacd873e9fdc75a9d59cb4a96d1375275
seconds=$1
if [[ "$seconds" != 60 && "$seconds" != 600 ]]; then exit 64; fi
name=calibration-market-${seconds}-5GamkGAz
out="$base/output-$seconds"
mkdir "$out" || exit 65
date -u +'%Y-%m-%dT%H:%M:%SZ' > "$out/host-start.txt"
df -B1 / > "$out/disk-before.txt"
docker ps --format '{{.Names}}\t{{.Image}}\t{{.Status}}' > "$out/production-before.txt"
docker inspect alpha-radar-api-1 alpha-radar-worker-1 alpha-radar-web-1 --format '{{.Name}} {{.Image}} {{.State.StartedAt}}' > "$out/production-start-times-before.txt"
timeout --signal=TERM --kill-after=10s "$((seconds + 90))s" docker run --rm --name "$name" \
  --read-only --cpus .25 --memory 256m --memory-swap 256m --pids-limit 64 --user 0:0 \
  --cap-drop ALL --security-opt no-new-privileges --network bridge --log-driver none \
  --tmpfs /tmp:rw,noexec,nosuid,size=8m \
  --mount type=bind,src="$base/src",dst=/research-src,readonly \
  --mount type=bind,src="$out",dst=/output \
  -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/research-src \
  --entrypoint python "$image" -m alpha_radar.event_signal_calibration.observe \
  --output /output/run --seconds "$seconds" --budget-mib 16 > "$out/stdout.json" 2> "$out/stderr.log"
status=$?
printf '%s\n' "$status" > "$out/exit-code.txt"
if docker container inspect "$name" >/dev/null 2>&1; then
  docker stop --time 5 "$name" > "$out/forced-stop.txt" 2>&1
fi
date -u +'%Y-%m-%dT%H:%M:%SZ' > "$out/host-end.txt"
df -B1 / > "$out/disk-after.txt"
du -sb "$out" "$base/src" > "$out/disk-usage.txt"
docker ps --format '{{.Names}}\t{{.Image}}\t{{.Status}}' > "$out/production-after.txt"
docker inspect alpha-radar-api-1 alpha-radar-worker-1 alpha-radar-web-1 --format '{{.Name}} {{.Image}} {{.State.StartedAt}}' > "$out/production-start-times-after.txt"
printf 'exit_code=%s\n' "$status"
cat "$out/stdout.json" "$out/stderr.log"
exit "$status"

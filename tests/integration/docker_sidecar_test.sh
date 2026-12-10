#!/usr/bin/env bash
set -euo pipefail

IMAGE="${IMAGE:?IMAGE must be set (e.g. ghcr.io/disafronov/insister:pr-<N>-<sha>)}"
APP_IMAGE="${APP_IMAGE:-python:3.12-alpine}"
PREFIX="insister-it-$$"
SHARED_VOL="${PREFIX}-shared"
STATE_VOL="${PREFIX}-state"
INSISTER_CTR="${PREFIX}-insister"
APP_CTR="${PREFIX}-app"
TMPDIR="$(mktemp -d)"

cleanup() {
  docker rm -f "$INSISTER_CTR" "$APP_CTR" >/dev/null 2>&1 || true
  docker volume rm -f "$SHARED_VOL" "$STATE_VOL" >/dev/null 2>&1 || true
  rm -rf "$TMPDIR"
}

dump_diagnostics() {
  echo "=== diagnostics ==="
  docker ps -a --filter "name=${PREFIX}" --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}' 2>&1 || true
  for ctr in "$INSISTER_CTR" "$APP_CTR"; do
    echo "--- inspect ${ctr} ---"
    docker inspect --format 'status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} error={{.State.Error}}' "$ctr" 2>&1 || true
  done
  echo "--- insister logs ---"
  docker logs "$INSISTER_CTR" 2>&1 || true
  echo "--- app logs ---"
  docker logs "$APP_CTR" 2>&1 || true
  echo "--- volume metadata (no config contents) ---"
  docker run --rm \
    -v "$SHARED_VOL:/shared" \
    -v "$STATE_VOL:/state" \
    alpine:3.20 \
    sh -c '
      set -eu
      ls -lan /shared /state || true
      for f in /shared/app.json /state/ready; do
        if [ -e "$f" ]; then
          echo "FILE $f"
          stat -c "name=%n uid=%u gid=%g mode=%a type=%F size=%s" "$f" || true
        else
          echo "MISSING $f"
        fi
      done
    ' 2>&1 || true
}

on_exit() {
  status=$?
  if [ "$status" -ne 0 ]; then
    dump_diagnostics || true
  fi
  cleanup || true
}
trap on_exit EXIT

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || { echo "missing command: $1" >&2; exit 1; }
}
require_cmd docker

mkdir -p "$TMPDIR/config"

cat > "$TMPDIR/config/base.json" <<'JSON'
{"managed": 1, "nested": {"x": true}}
JSON
cat > "$TMPDIR/config/insister.yaml" <<'YAML'
documents:
  - name: app
    base: /config/base.json
    projection: /shared/app.json
watch:
  debounce_ms: 50
  reconcile_interval_seconds: 1
YAML

# Make fixture config readable by the non-root container UID (mktemp creates 0700).
chmod 755 "$TMPDIR" "$TMPDIR/config"
chmod 644 "$TMPDIR/config"/*

# Explicit shared-volume ownership (no 0777).
docker volume create "$SHARED_VOL" >/dev/null
docker volume create "$STATE_VOL" >/dev/null
docker run --rm \
  -v "$SHARED_VOL:/shared" \
  --mount "type=volume,src=${STATE_VOL},dst=/state,volume-nocopy=true" \
  alpine:3.20 \
  sh -c 'chown 1000:1000 /shared /state && ls -ld /shared /state'

# Insister sidecar container (real container, hardened).
docker run -d --name "$INSISTER_CTR" \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges:true \
  --user 1000:1000 \
  -v "$TMPDIR/config:/config:ro" \
  -v "$SHARED_VOL:/shared" \
  --mount "type=volume,src=${STATE_VOL},dst=/state,volume-nocopy=true" \
  "$IMAGE" \
  reconcile --config /config/insister.yaml --readiness-file /state/ready >/dev/null

# Application container (second real container, same UID/GID, performs reads/writes).
docker run -d --name "$APP_CTR" \
  --user 1000:1000 \
  -v "$SHARED_VOL:/shared" \
  "$APP_IMAGE" \
  sh -c 'sleep 300' >/dev/null

# Wait for readiness / initialization.
for _ in $(seq 1 60); do
  if docker exec "$INSISTER_CTR" insister health --readiness-file /state/ready >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done
docker exec "$INSISTER_CTR" insister health --readiness-file /state/ready >/dev/null

# App reads initialized projection.
docker exec "$APP_CTR" python -c "import json; d=json.load(open('/shared/app.json')); assert d=={'managed':1,'nested':{'x':True}}; print('init-ok')"

# App writes unmanaged + wrong managed values.
docker exec "$APP_CTR" python -c "import json; json.dump({'managed':999,'nested':{'x':False,'user':'keep'},'extra':1}, open('/shared/app.json','w'))"

# Wait for managed restoration while preserving unmanaged.
for _ in $(seq 1 60); do
  if docker exec "$APP_CTR" python -c "import json; d=json.load(open('/shared/app.json')); raise SystemExit(0 if d.get('managed')==1 and d.get('nested',{}).get('x') is True and d.get('nested',{}).get('user')=='keep' and d.get('extra')==1 else 1)" >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done
docker exec "$APP_CTR" python -c "import json; d=json.load(open('/shared/app.json')); assert d=={'managed':1,'nested':{'x':True,'user':'keep'},'extra':1}; print('reconcile-ok')"

# Base change is applied.
cat > "$TMPDIR/config/base.json" <<'JSON'
{"managed": 2, "nested": {"x": true}}
JSON
for _ in $(seq 1 80); do
  if docker exec "$APP_CTR" python -c "import json; d=json.load(open('/shared/app.json')); raise SystemExit(0 if d.get('managed')==2 and d.get('extra')==1 else 1)" >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done
docker exec "$APP_CTR" python -c "import json; d=json.load(open('/shared/app.json')); assert d['managed']==2 and d['extra']==1; print('base-change-ok')"

# Invalid projection: must not be silently overwritten; readiness must go not-ready.
docker exec "$APP_CTR" sh -c "printf '{\"broken\":' > /shared/app.json"
for _ in $(seq 1 60); do
  if ! docker exec "$INSISTER_CTR" insister health --readiness-file /state/ready >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done
if docker exec "$INSISTER_CTR" insister health --readiness-file /state/ready >/dev/null 2>&1; then
  echo "expected not ready after invalid projection" >&2
  exit 1
fi
docker exec "$APP_CTR" python -c "s=open('/shared/app.json').read(); assert 'broken' in s; print('invalid-preserved-ok')"

# Recovery: app writes valid projection; insister reconciles and readiness recovers.
docker exec "$APP_CTR" python -c "import json; json.dump({'managed':999,'nested':{'x':False},'recovered':True}, open('/shared/app.json','w'))"
for _ in $(seq 1 80); do
  if docker exec "$INSISTER_CTR" insister health --readiness-file /state/ready >/dev/null 2>&1; then
    if docker exec "$APP_CTR" python -c "import json; d=json.load(open('/shared/app.json')); raise SystemExit(0 if d.get('managed')==2 and d.get('recovered') is True else 1)" >/dev/null 2>&1; then
      break
    fi
  fi
  sleep 0.25
done
docker exec "$INSISTER_CTR" insister health --readiness-file /state/ready >/dev/null
docker exec "$APP_CTR" python -c "import json; d=json.load(open('/shared/app.json')); assert d=={'managed':2,'nested':{'x':True},'recovered':True}; print('recovery-ok')"

# Verify non-root execution.
uid="$(docker exec "$INSISTER_CTR" id -u)"
gid="$(docker exec "$INSISTER_CTR" id -g)"
test "$uid" = "1000"
test "$gid" = "1000"
echo "non-root-ok:$uid:$gid"

# Graceful shutdown removes readiness file.
docker stop -t 5 "$INSISTER_CTR" >/dev/null
docker run --rm -v "$STATE_VOL:/state" alpine:3.20 sh -c 'test ! -e /state/ready'
echo "readiness-removed-ok"

docker rm -f "$INSISTER_CTR" >/dev/null 2>&1 || true
docker rm -f "$APP_CTR" >/dev/null 2>&1 || true
echo "docker-integration-ok"

#!/usr/bin/env bash
set -euo pipefail

IMAGE="${IMAGE:-insister:test}"
TMPDIR="$(mktemp -d)"
cleanup() {
  docker rm -f insister-test >/dev/null 2>&1 || true
  rm -rf "$TMPDIR"
}
trap cleanup EXIT

mkdir -p "$TMPDIR/config" "$TMPDIR/shared" "$TMPDIR/state"
chmod 0777 "$TMPDIR/shared" "$TMPDIR/state"

cat > "$TMPDIR/config/base.json" <<'JSON'
{"managed": 1, "nested": {"x": true}}
JSON
cat > "$TMPDIR/config/insister.yaml" <<YAML
documents:
  - name: app
    base: /config/base.json
    projection: /shared/app.json
watch:
  debounce_ms: 50
  reconcile_interval_seconds: 1
YAML

# Non-root / read-only-rootfs / no caps (basic container constraints)
docker run -d --name insister-test \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges:true \
  --user 1000:1000 \
  -v "$TMPDIR/config:/config:ro" \
  -v "$TMPDIR/shared:/shared" \
  -v "$TMPDIR/state:/state" \
  "$IMAGE" \
  reconcile --config /config/insister.yaml --readiness-file /state/ready >/tmp/insister-test.log 2>&1

# Wait for readiness / initialization of missing projection
for i in $(seq 1 40); do
  if docker exec insister-test insister health --readiness-file /state/ready >/dev/null

# Non-root execution
uid=$(docker exec insister-test id -u)
test "$uid" = "1000"
echo "non-root-ok:$uid" 2>&1; then
    break
  fi
  sleep 0.25
done
docker exec insister-test insister health --readiness-file /state/ready >/dev/null

python3 - <<'PY' "$TMPDIR/shared/app.json"
import json,sys
data=json.load(open(sys.argv[1]))
assert data == {"managed": 1, "nested": {"x": True}}
print("init-ok")
PY

# App-side changes: unmanaged preserved, managed corrected.
python3 - <<'PY' "$TMPDIR/shared/app.json"
import json,sys
p=sys.argv[1]
json.dump({"managed": 999, "nested": {"x": False, "user": "keep"}, "extra": 1}, open(p,'w'))
print("app-write-ok")
PY

for i in $(seq 1 40); do
  if python3 - <<'PY' "$TMPDIR/shared/app.json"
import json,sys
d=json.load(open(sys.argv[1]))
raise SystemExit(0 if d.get('managed')==1 and d.get('nested',{}).get('x') is True and d.get('nested',{}).get('user')=='keep' and d.get('extra')==1 else 1)
PY
  then
    break
  fi
  sleep 0.25
done

python3 - <<'PY' "$TMPDIR/shared/app.json"
import json,sys
d=json.load(open(sys.argv[1]))
assert d == {"managed": 1, "nested": {"x": True, "user": "keep"}, "extra": 1}
print("reconcile-ok")
PY

# Base change applied.
cat > "$TMPDIR/config/base.json" <<'JSON'
{"managed": 2, "nested": {"x": true}}
JSON

for i in $(seq 1 40); do
  if python3 - <<'PY' "$TMPDIR/shared/app.json"
import json,sys
d=json.load(open(sys.argv[1]))
raise SystemExit(0 if d.get('managed')==2 else 1)
PY
  then
    break
  fi
  sleep 0.25
done
python3 - <<'PY' "$TMPDIR/shared/app.json"
import json,sys
d=json.load(open(sys.argv[1]))
assert d["managed"] == 2
assert d["extra"] == 1
print("base-change-ok")
PY

# Invalid projection is not silently overwritten; recovery after transient invalid content.
echo '{"broken":' > "$TMPDIR/shared/app.json"
sleep 1
python3 - <<'PY' "$TMPDIR/shared/app.json"
import sys
s=open(sys.argv[1]).read()
assert '"broken"' in s
print("invalid-preserved-ok")
PY

# Recover by writing valid projection with unmanaged data.
cat > "$TMPDIR/shared/app.json" <<'JSON'
{"managed": 999, "nested": {"x": false}, "recovered": true}
JSON
for i in $(seq 1 40); do
  if python3 - <<'PY' "$TMPDIR/shared/app.json"
import json,sys
d=json.load(open(sys.argv[1]))
raise SystemExit(0 if d.get('managed')==2 and d.get('recovered') is True else 1)
PY
  then
    break
  fi
  sleep 0.25
done
python3 - <<'PY' "$TMPDIR/shared/app.json"
import json,sys
d=json.load(open(sys.argv[1]))
assert d == {"managed": 2, "nested": {"x": True}, "recovered": True}
print("recovery-ok")
PY

# Graceful shutdown
docker stop -t 5 insister-test >/dev/null
docker rm insister-test >/dev/null
echo "docker-integration-ok"

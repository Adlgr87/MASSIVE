#!/usr/bin/env bash
# Start the built image and verify its real HTTP health/version endpoints.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${1:-massive:ci}"
CONTAINER="massive-smoke-$$"
PORT="${MASSIVE_SMOKE_PORT:-18000}"
ARTIFACTS="${MASSIVE_SMOKE_ARTIFACT_DIR:-$ROOT/artifacts/docker}"
mkdir -p "$ARTIFACTS"

cleanup() {
  docker logs "$CONTAINER" >"$ARTIFACTS/container.log" 2>&1 || true
  docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
}
trap cleanup EXIT

TEST_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
docker run -d --name "$CONTAINER" \
  -e MASSIVE_API_KEY="$TEST_KEY" \
  -e MASSIVE_ENV=development \
  -p "127.0.0.1:${PORT}:8000" \
  "$IMAGE" >/dev/null

ready=0
for _ in $(seq 1 60); do
  if curl -fsS --max-time 2 "http://127.0.0.1:${PORT}/health" \
    >"$ARTIFACTS/health.json" 2>/dev/null; then
    ready=1
    break
  fi
  sleep 2
done

if [ "$ready" -ne 1 ]; then
  echo "Docker smoke failed: /health did not return 200 within 120 seconds" >&2
  exit 1
fi

curl -fsS --max-time 5 "http://127.0.0.1:${PORT}/version" \
  >"$ARTIFACTS/version.json"
python3 - "$ARTIFACTS" <<'PY'
import json
import pathlib
import sys

artifacts = pathlib.Path(sys.argv[1])
for name in ("health.json", "version.json"):
    json.loads((artifacts / name).read_text())
print("Docker smoke OK: /health=200 /version=200")
PY

#!/usr/bin/env bash
# Start the built image and verify nginx on :80, API proxies, and asset MIME types.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${1:-massive:ci}"
CONTAINER="massive-smoke-$$"
PORT="${MASSIVE_SMOKE_PORT:-18000}"
BASE="http://127.0.0.1:${PORT}"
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
  -p "127.0.0.1:${PORT}:80" \
  "$IMAGE" >/dev/null

ready=0
for _ in $(seq 1 60); do
  if curl -fsS --max-time 2 "$BASE/health" >"$ARTIFACTS/health.json" 2>/dev/null; then
    ready=1
    break
  fi
  sleep 2
done

if [ "$ready" -ne 1 ]; then
  echo "Docker smoke failed: nginx /health did not return 200 within 120 seconds" >&2
  exit 1
fi

request() {
  local path="$1"
  local name="$2"
  local expected="$3"
  local headers="$ARTIFACTS/${name}.headers.txt"
  local body="$ARTIFACTS/${name}.body"
  local status content_type

  status="$(curl -sS --max-time 10 -D "$headers" -o "$body" -w '%{http_code}' "$BASE$path")"
  if [ "$status" != "200" ]; then
    echo "Docker smoke failed: $path returned HTTP $status" >&2
    exit 1
  fi
  content_type="$(grep -i '^Content-Type:' "$headers" | tr -d '\r' | awk '{print $2}' | head -1)"
  case "$expected" in
    json)
      [[ "$content_type" == application/json* ]] || {
        echo "Docker smoke failed: $path Content-Type is $content_type, expected JSON" >&2
        exit 1
      }
      ;;
    html)
      [[ "$content_type" == text/html* ]] || {
        echo "Docker smoke failed: $path Content-Type is $content_type, expected HTML" >&2
        exit 1
      }
      ;;
    javascript)
      [[ "$content_type" == application/javascript* || "$content_type" == text/javascript* ]] || {
        echo "Docker smoke failed: $path Content-Type is $content_type, expected JavaScript" >&2
        exit 1
      }
      ;;
    css)
      [[ "$content_type" == text/css* ]] || {
        echo "Docker smoke failed: $path Content-Type is $content_type, expected CSS" >&2
        exit 1
      }
      ;;
  esac
  printf '%s\t%s\t%s\n' "$path" "$status" "$content_type" >>"$ARTIFACTS/http-evidence.tsv"
}

: >"$ARTIFACTS/http-evidence.tsv"
request /health health json
request /version version json
request /docs docs html
request /openapi.json openapi json
request /openapi/v1.json openapi-v1 json

js_path="$(docker exec "$CONTAINER" find /usr/share/nginx/html/assets -type f -name '*.js' -print -quit 2>/dev/null || true)"
css_path="$(docker exec "$CONTAINER" find /usr/share/nginx/html/assets -type f -name '*.css' -print -quit 2>/dev/null || true)"
if [ -z "$js_path" ] || [ -z "$css_path" ]; then
  echo "Docker smoke failed: built JavaScript or CSS asset not found" >&2
  exit 1
fi
request "/${js_path#/usr/share/nginx/html/}" asset-js javascript
request "/${css_path#/usr/share/nginx/html/}" asset-css css

grep -qi '^Content-Security-Policy:.*cdn.jsdelivr.net' "$ARTIFACTS/docs.headers.txt"
grep -qi '^Content-Security-Policy:.*unsafe-inline' "$ARTIFACTS/docs.headers.txt"
if grep -qi '^Content-Security-Policy:.*cdn.jsdelivr.net' "$ARTIFACTS/health.headers.txt"; then
  echo "Docker smoke failed: docs-only CSP leaked to /health" >&2
  exit 1
fi

python3 - "$ARTIFACTS" <<'PY'
import json
import pathlib
import sys

artifacts = pathlib.Path(sys.argv[1])
for name in ("health.json", "version.body", "openapi.body", "openapi-v1.body"):
    json.loads((artifacts / name).read_text())
if "<html" not in (artifacts / "docs.body").read_text(errors="ignore").lower():
    raise SystemExit("Docker smoke failed: /docs did not return HTML")
print("Docker smoke OK: nginx :80 health/version/docs/openapi=200; JS/CSS MIME types valid")
PY

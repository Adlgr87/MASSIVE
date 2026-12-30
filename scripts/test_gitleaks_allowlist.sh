#!/usr/bin/env bash
# Prove that the classified gitleaks exception is path-scoped, not global.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG="$ROOT/configs/gitleaks.toml"
GITLEAKS="${GITLEAKS:-gitleaks}"

if ! command -v "$GITLEAKS" >/dev/null 2>&1; then
  echo "gitleaks is required for the allowlist regression test" >&2
  exit 1
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/tests" "$TMP/outside"

# Positive control: the exact classified fixture in the exact allowed path.
printf 'unlock_key = "%s"\n' 'wrong_key_12345' >"$TMP/tests/test_ground_truth_layer.py"

"$GITLEAKS" detect --no-git --source "$TMP" --config "$CONFIG" --redact \
  --report-format json --report-path "$TMP/positive.json" >/dev/null 2>&1

# Negative control: the same fixture outside the allowed path must be found.
printf 'unlock_key = "%s"\n' 'wrong_key_12345' >"$TMP/outside/secret.py"
set +e
"$GITLEAKS" detect --no-git --source "$TMP" --config "$CONFIG" --redact \
  --report-format json --report-path "$TMP/negative.json" >/dev/null 2>&1
rc=$?
set -e

if [ "$rc" -ne 1 ]; then
  echo "Expected gitleaks to reject the out-of-path fixture (exit 1), got $rc" >&2
  exit 1
fi

python3 - "$TMP/negative.json" <<'PY'
import json
import pathlib
import sys

findings = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
if not any("outside/secret.py" in finding.get("File", "") for finding in findings):
    raise SystemExit("gitleaks did not report the out-of-path fixture")
print("gitleaks allowlist scope OK: allowed path accepted; outside path rejected")
PY

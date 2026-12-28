#!/usr/bin/env bash
# Reproducible MASSIVE verification: isolated install, lint, types, tests,
# docs, offline benchmark, and a real Docker HTTP smoke.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1

PYTHON="${PYTHON:-python3.11}"
VENV="${VENV:-$ROOT/.venv}"
ARTIFACTS="$ROOT/artifacts"
SKIP_INSTALL="${SKIP_INSTALL:-0}"
SKIP_DOCKER="${SKIP_DOCKER:-0}"
START_SECONDS="$(date +%s)"

rm -rf "$ARTIFACTS"
mkdir -p "$ARTIFACTS/junit" "$ARTIFACTS/coverage" "$ARTIFACTS/evidence" \
  "$ARTIFACTS/benchmark" "$ARTIFACTS/docker"

overall=0
gate_names=()
gate_results=()

record() {
  gate_names+=("$1")
  gate_results+=("$2")
  if [ "$2" = "FAIL" ]; then
    overall=1
  fi
}

run_gate() {
  local name="$1"
  shift
  echo
  echo "=== $name ==="
  if "$@"; then
    record "$name" "PASS"
  else
    record "$name" "FAIL"
  fi
}

if [ "$SKIP_INSTALL" = "1" ]; then
  echo "SKIP_INSTALL=1: using the existing isolated environment at $VENV"
else
  run_gate "isolated-install" env UV_PROJECT_ENVIRONMENT="$VENV" uv sync --locked \
    --python "$PYTHON" --extra dev --extra api --extra llm --extra scientific \
    --extra ml --extra docs
  if [ "${gate_results[${#gate_results[@]}-1]}" != "PASS" ]; then
    echo "Cannot continue without the locked environment." >&2
    exit 1
  fi
fi

PY="$VENV/bin/python"
if [ ! -x "$PY" ]; then
  echo "Missing isolated interpreter: $PY" >&2
  exit 1
fi

py_files=()
while IFS= read -r -d '' file; do
  py_files+=("$file")
done < <(git ls-files -z '*.py')
if [ "${#py_files[@]}" -eq 0 ]; then
  echo "No tracked Python files found." >&2
  exit 1
fi

run_gate "diff-check" git diff --check
run_gate "ruff" "$PY" -m ruff check "${py_files[@]}"
run_gate "black" "$PY" -m black --check "${py_files[@]}"
run_gate "mypy-slice" "$PY" scripts/typecheck_slice.py
run_gate "mypy-general" env PYTHONHASHSEED=42 "$PY" -m mypy --no-incremental \
  --config-file pyproject.toml massive/ backend/ services/ massive_core/ \
  interpreter_layer.py langchain_workflows.py
run_gate "g1-guardrails" "$PY" scripts/guardrails.py

run_gate "pytest" env PYTHONHASHSEED=42 COVERAGE_FILE="$ARTIFACTS/.coverage" \
  "$PY" -m pytest tests/ -q --tb=short \
  --junitxml="$ARTIFACTS/junit/junit.xml" \
  --cov=massive --cov=massive_core --cov=micro_massive --cov=services \
  --cov=backend --cov=forecast --cov=energy_engine --cov=massive_engine \
  --cov=multilayer_engine --cov=micro_engine --cov=simulator --cov=api \
  --cov-report=term-missing:skip-covered \
  --cov-report="xml:$ARTIFACTS/coverage/coverage.xml" \
  --cov-report="json:$ARTIFACTS/coverage/coverage.json" \
  --cov-fail-under=30

run_gate "docs" "$PY" -m mkdocs build --strict --site-dir "$ARTIFACTS/site"
run_gate "benchmark" env PYTHONHASHSEED=42 "$PY" -m benchmarks.runner \
  --cases datasets/pvu_cases --offline --out "$ARTIFACTS/benchmark" --seed 42

if [ "$SKIP_DOCKER" = "1" ]; then
  echo
  echo "=== docker-smoke SKIPPED (SKIP_DOCKER=1) ==="
  record "docker-smoke" "SKIP"
elif ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo
  echo "=== docker-smoke FAILED: Docker daemon unavailable ===" >&2
  record "docker-smoke" "FAIL"
else
  if docker build --progress=plain -t massive:verify .; then
    record "docker-build" "PASS"
    run_gate "docker-smoke" ./scripts/docker_smoke.sh massive:verify
  else
    record "docker-build" "FAIL"
  fi
fi

duration=$(( $(date +%s) - START_SECONDS ))
printf '%s\n' "$duration" > "$ARTIFACTS/evidence/duration.txt"

if [ -f "$ARTIFACTS/junit/junit.xml" ] \
  && [ -f "$ARTIFACTS/coverage/coverage.json" ] \
  && [ -f "$ARTIFACTS/coverage/coverage.xml" ]; then
  run_gate "evidence-summary" "$PY" scripts/evidence_summary.py \
    --junit "$ARTIFACTS/junit/junit.xml" \
    --coverage-json "$ARTIFACTS/coverage/coverage.json" \
    --coverage-xml "$ARTIFACTS/coverage/coverage.xml" \
    --duration-file "$ARTIFACTS/evidence/duration.txt" \
    --output "$ARTIFACTS/evidence/summary.md" \
    --head-sha "$(git rev-parse HEAD)" \
    --merge-sha "$(git rev-parse HEAD)"
else
  record "evidence-summary" "FAIL"
fi

echo
echo "================ MASSIVE verification ================"
printf '%-24s %s\n' "GATE" "RESULT"
for i in "${!gate_names[@]}"; do
  printf '%-24s %s\n' "${gate_names[$i]}" "${gate_results[$i]}"
done
printf '%-24s %s s\n' "TOTAL_DURATION" "$duration"
echo "======================================================"

exit "$overall"

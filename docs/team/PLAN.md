# MASSIVE — CI Evidence Plan

**Base:** `b59c2bac48d7a216b9b33c7ea4f844ab4449dea8`  
**Branch:** `team/massive/ci-evidence`  
**Scope:** CI truth, type gate, secret classification, deterministic publication, and public test evidence. No dynamics/calibration changes from PR #161.

## Priorities and acceptance criteria

| Priority | Work | Acceptance criterion | Status |
|---|---|---|---|
| P0-1 | Use `pyproject.toml` as the only mypy config; fix the measured type errors without global suppression | Slice and expanded general mypy exit 0 on the final SHA; file/error counts published | Complete locally: 0 errors in 91 files; slice 0 in 31 |
| P0-2 | Classify gitleaks findings, wire `configs/gitleaks.toml`, allowlist only proven non-secret fixtures with path/regex-scoped AND conditions | Incremental and full-history scans exit 0; out-of-path negative control fails detection; 0 unexplained findings; no values published | Complete locally: HEAD and full-history exit 0; negative control rejects outside path |
| P0-3 | Pin Ruff/Black from `pyproject.toml`; lint only `git ls-files '*.py'`; repair Docker config paths and nginx MIME/smoke | Same SHA gives same lint verdict; nginx `:80` returns `/health`, `/version`, `/docs`, `/openapi.json` 200 and valid JS/CSS Content-Type | Complete locally: smoke 200/200; optimized image 11.27 GB |
| P0-3b | Reconcile `pyproject.toml`, `requirements.txt`, and `uv.lock` for `pyarrow` and package version | `uv sync --locked --python 3.11 …` succeeds from a clean environment | Complete locally: locked sync exit 0 |
| P1-1 | Publish JUnit, coverage XML/JSON, duration, and a job-summary table from `pytest.yml` | Artifacts use `if: always()`; totals reconcile; coverage floor remains 30% | Implemented; final-SHA CI pending |
| P1-1b | Add a final evidence job that validates artifacts and enforces dependency results | Evidence job fails on missing/invalid artifacts or failed required jobs | Implemented; final-SHA CI pending |
| P2 | Add `scripts/verify.sh` as the single reproducible local command | Runs lint, types, deterministic G-1 guardrails, tests, docs, benchmark, and Docker smoke; prints a final table; non-zero on mandatory failure | Complete locally |
| P2 | Add workflow/evidence contract tests | Tests fail if a gate is silenced, config path is missing, or evidence files are invalid | Complete locally |

## Execution order

1. Record the measured baseline in `docs/team/AUDIT.md`.
2. Fix the mypy errors with type-only narrowing, explicit scalar validation, or correct SDK types.
3. Add only classified non-secret gitleaks path/regex allowlists with AND conditions and enable the config in Actions.
4. Make lint/publication deterministic and repair the Docker image smoke.
5. Add JUnit/coverage/job-summary evidence and the final evidence gate.
6. Add `scripts/verify.sh`, workflow contract tests, and documentation.
7. Run the complete local verification, commit small coherent changes, push the branch, and open a PR to `main`.
8. Wait for checks on the final SHA, fix only regressions caused by this branch, and publish fresh links.

## Explicitly pending / out of scope

| Priority | Item | Reason / next acceptance evidence |
|---|---|---|
| P1-2 | Reproducible scalability benchmark for the README table (#152) | Requires a separate benchmark design with seed, repetitions, hardware, raw samples, and declared margin |
| P1-3 | Cache TTL=0, memory/SQLite expiry, LRU and I/O-error tests (#148–#150) | Needs clock injection and behavior-changing tests in a separate reviewed change |
| P2-1 | Frontend unit tests and broader E2E | No test runner exists today; avoid adding a heavy framework inside this CI-evidence PR |
| P2-2 | License/releases/governance and orphaned-doc reconciliation | Must be reconciled issue by issue with commit/test/run evidence |
| P2 | Full history rewrite for secrets | Not authorized and not needed: all six findings are classified non-secret fixtures/placeholders |
| P2 | Merge or rebase PR #160/#161 | Forbidden in this task; this branch is based only on `main` |

## Verification commands

```bash
uv sync --locked --python 3.11 \
  --extra dev --extra api --extra llm --extra scientific --extra ml --extra docs

git ls-files -z '*.py' | xargs -0 .venv/bin/ruff check
git ls-files -z '*.py' | xargs -0 .venv/bin/black --check
.venv/bin/python scripts/typecheck_slice.py
.venv/bin/python -m mypy --config-file pyproject.toml \
  massive/ backend/ services/ massive_core/ interpreter_layer.py langchain_workflows.py

.venv/bin/python -m pytest tests/ -q --tb=short \
  --junitxml=artifacts/junit/junit.xml \
  --cov=massive --cov=massive_core --cov=micro_massive --cov=services \
  --cov=backend --cov=forecast --cov=energy_engine --cov=massive_engine \
  --cov=multilayer_engine --cov=micro_engine --cov=simulator --cov=api \
  --cov-report=xml:artifacts/coverage/coverage.xml \
  --cov-report=json:artifacts/coverage/coverage.json \
  --cov-fail-under=30

.venv/bin/python -m mkdocs build --strict
.venv/bin/python -m benchmarks.runner --cases datasets/pvu_cases --offline \
  --out artifacts/benchmark --seed 42
./scripts/verify.sh
```

`SKIP_DOCKER=1 ./scripts/verify.sh` is allowed only when the caller explicitly records Docker smoke as skipped; the default invocation must fail if Docker is unavailable rather than silently passing.

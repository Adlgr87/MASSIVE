# MASSIVE — CI Evidence Audit

**Date:** 2026-12-28  
**Base SHA:** `b59c2bac48d7a216b9b33c7ea4f844ab4449dea8` (`main`)  
**Worker branch:** `team/massive/ci-evidence`  
**Worktree:** `/home/adlg/orca/workspaces/MASSIVE/team-massive`

## 1. Environment and isolation

| Item | Value |
|---|---|
| OS | Linux 7.3.11-300.fc45.x86_64 |
| Python | 3.11.15 (`.venv`, created by `uv`) |
| uv | 0.13.15 |
| pytest | 9.1.1 |
| mypy | 2.3.1 |
| Ruff | 0.16.3 |
| Black | 24.10.0 |
| gitleaks | 8.30.1 |
| Docker | CLI 29.10.2; daemon 29.10.2 available |

No global Python packages or global Hermes/Orca configuration were modified. The worktree was clean at the base SHA. Tests mutate tracked preregistration/provenance fixtures; those generated changes were restored with `git restore` after measurement.

## 2. Baseline commands and results

Durations below are wall-clock measurements on this host, not estimates.

| Command | Exit | Duration | Result |
|---|---:|---:|---|
| `git rev-parse HEAD` / `git branch --show-current` | 0 | <1 s | `b59c2ba…` / `team/massive/ci-evidence` |
| `git ls-remote origin refs/heads/main` | 0 | <1 s | `b59c2ba…`, matching the worktree base |
| `uv sync --locked --python 3.11 --extra dev --extra api --extra scientific --extra ml --extra docs` | 1 | 11 s | Pre-existing lock drift: `pyproject.toml` version `1.0.0`, `uv.lock` records `0.1.0` |
| `uv sync --frozen --python 3.11 --extra dev --extra api --extra scientific --extra ml --extra docs` | 0 | 810 s | Isolated environment installed; first attempt hit the 600 s command timeout during large CUDA/torch downloads, retry completed |
| `uv sync --frozen … --extra llm` | 0 | 6 s | Optional LLM dependencies installed to match `requirements.txt` |
| `uv pip install --python .venv/bin/python 'pyarrow>=14.0'` | 0 | 22 s | Temporary baseline repair for a manifest gap; installed `pyarrow==27.0.0` |
| `git ls-files -z '*.py' \| xargs -0 .venv/bin/ruff check` | 0 | <1 s | All checks passed |
| `git ls-files -z '*.py' \| xargs -0 .venv/bin/black --check` | 0 | 3 s | 236 tracked files unchanged |
| `.venv/bin/python scripts/typecheck_slice.py` | 0 | 33 s | No issues in 31 source files |
| `.venv/bin/python -m mypy --config-file pyproject.toml massive/ backend/ services/ massive_core/ interpreter_layer.py langchain_workflows.py` | 1 | 4 s | 36 errors in 8 files; details below |
| `.venv/bin/python -m pytest tests/ -q --tb=line --junitxml=… --cov=… --cov-report=xml:… --cov-report=json:… --cov-fail-under=30` | 1 initially; 0 after `pyarrow` | 75 s initially; 63 s after `pyarrow` | Initial run: 12 errors + 12 failures from missing Parquet engine. Representative baseline after installing the dependency declared in `requirements.txt`: **882 total, 866 passed, 0 failed, 0 errors, 16 skipped** |
| Coverage from the same pytest run | 0 | included above | **70.8539%** branch coverage; 8,998 statements, 2,338 branches; floor 30% retained |
| `.venv/bin/python -m mkdocs build --strict --site-dir …` | 0 | 2 s | Strict docs build passed |
| `.venv/bin/python -m benchmarks.runner --cases datasets/pvu_cases --offline --out … --seed 42` | 0 | 12 s | Offline benchmark passed |

The coverage scope was exactly the existing CI scope: `massive`, `massive_core`, `micro_massive`, `services`, `backend`, `forecast`, `energy_engine`, `massive_engine`, `multilayer_engine`, `micro_engine`, `simulator`, and `api`.

### Remote evidence already present on the base SHA

- Main pytest run [38824838370](https://github.com/Adlgr87/MASSIVE/actions/runs/38824838370) is green; `full-suite` took 160 s and reported 70.87% coverage. It uploaded **no artifacts**.
- Build & Publish run [38824838326](https://github.com/Adlgr87/MASSIVE/actions/runs/38824838326) failed at lint before Tests/Frontend/Benchmark/Docs/Docker could run.
- Secret scan [50778883934](https://github.com/Adlgr87/MASSIVE/actions/runs/50778883934) failed in `full-history`; the workflow did not pass `configs/gitleaks.toml`.
- PR #160 (`sync/main-prod-readiness`, HEAD `678f0bfc`) and PR #161 (`fix/audit-phase0-1`, HEAD `2d4504c`) were inspected read-only and were not modified or merged. PR #161 is based on `prod-readiness`, not `main`.

## 3. mypy baseline

The gradual slice is green. The expanded general command reports 36 errors in 8 files:

| File | Errors | Cause |
|---|---:|---|
| `massive/core/schemas.py` | 3 | `ParamEntry.value` permits intervals; scalar call sites do not narrow |
| `massive/core/physics_calibration.py` | 8 | Same scalar/interval narrowing issue |
| `massive/core/backtesting.py` | 2 | NumPy scalar typing around `np.std` |
| `massive/core/abcsbi.py` | 8 | Reused index variable with array/int types; optional fitted arrays not narrowed |
| `massive/core/convergence_certifier.py` | 4 | Conditional import redefinition; scalar typing after `np.isscalar` |
| `massive/cli/main.py` | 2 | Pydantic `Field` defaults written positionally |
| `langchain_workflows.py` | 3 | LangChain expects `SecretStr`, not `str` |
| `interpreter_layer.py` | 6 | Provider client/chain variables inferred from first branch; nullable response content |

No global `ignore_errors`, `|| true`, or `continue-on-error` was used.

## 4. Secret classification (values never recorded)

Scans used `configs/gitleaks.toml`, `--redact`, and JSON reports outside the repository. Only rule, file, line, commit, and redacted context were inspected.

| Rule | File:line | Commit | Classification |
|---|---|---|---|
| `generic-api-key` | `tests/test_ground_truth_layer.py:472` | `e432e069250e1103a18485c982512afb34c71f3e` | Negative test fixture passed as `unlock_key`; non-secret |
| `generic-api-key` | `tests/test_ground_truth_layer.py:468` | `43c327a642697dc1e5fe4443c199dbdd72d8e6d1` | Same negative test fixture; non-secret |
| `generic-api-key` | `tests/test_ground_truth_layer.py:468` | `52a7f66a6ee73eb56967a75cb91e02e9d6d83fef` | Same negative test fixture; non-secret |
| `curl-auth-header` | `EXAMPLES.md:395` | `2da412cd4a420ac59fc30381eed0e67d1db648bb` | Localhost documentation placeholder; non-secret |
| `generic-api-key` | `app.py:687` | `d7c4135ae071c3814c33f1a6c1fd0e8b8d489324` | Streamlit UI object key, not a credential |
| `generic-api-key` | `Actualizaciones4_23_26/BeyondSight_UI.jsx:42` | `1062b4ff5bd247db3cdb82eb412f5325a5d47b06` | React list item key, not a credential |

- HEAD scan: 1 finding, exit 1, 4 s.
- Full-history scan (`--log-opts='--all'`): 6 findings, exit 1, 87 s.
- No real credential was identified. History rewriting is neither needed nor authorized.
- Remediation: wire the existing config into Actions and add only path/regex-scoped allowances for the classified non-secret fixtures and documentation placeholders.

## 5. Structural findings and limitations

- `lint.yml` references a nonexistent `mypy.ini`; `pyproject.toml` is already the canonical config.
- `publish.yml` installs floating Ruff/Black and lints `.` instead of tracked files.
- `pytest.yml` emits no JUnit/coverage files and no job summary.
- `Dockerfile` copies root `nginx.conf` and `supervisord.conf`, but only archived copies exist and `docs/` is excluded from the Docker context. A baseline image build was therefore **NO MEDIDO**; the structural copy failure is deterministic.
- `pyarrow` is declared in `requirements.txt` and required by tests, but missing from `pyproject.toml` and `uv.lock`.
- Frontend has no test command. Scalability benchmark, cache TTL/LRU remediation, and broad issue reconciliation remain out of scope for this PR.
- Docker runtime smoke will be measured after the Dockerfile fix; no result is claimed before that run.

## 6. Remediation results (local)

| Check | Result |
|---|---|
| `uv lock --check --python 3.11` | Exit 0; 188 packages |
| `uv sync --locked --python 3.11 …` | Exit 0 in 7 s after adding `pyarrow` and correcting the locked package version |
| General mypy (`--no-incremental`) | Exit 0; **0 errors in 91 source files** |
| Mypy slice | Exit 0; **0 errors in 31 source files** |
| Ruff / Black on tracked files | Exit 0; 239 tracked Python files |
| gitleaks HEAD with classified config | Exit 0 in 9 s; 0 findings |
| gitleaks full history with classified config | Exit 0 in 38 s; 0 findings |
| `scripts/verify.sh` with Docker explicitly skipped | Exit 0 in 296 s initially; final rerun exit 0 in **192 s**, all mandatory non-Docker gates passed |
| Full pytest, same coverage scope as baseline | **893 total, 878 passed, 0 failed, 0 errors, 15 skipped** in 99 s |
| Coverage | **71.2888%** standalone; **71.31%** in the final verifier run; floor remains 30% |
| Docker image build (initial repaired Dockerfile) | Exit 0 in 2,119 s; image 17.9 GB |
| Docker HTTP smoke | Exit 0 in 11 s; `/health` 200 and `/version` 200 against the real container |
| BuildKit wheel bind-mount optimization | Exit 0 in 2,202 s; final image **11.27 GB**; smoke exit 0 in 7 s with `/health` 200 and `/version` 200 |

The initial 17.9 GB image permanently copied the builder wheel directory. The final Dockerfile uses a BuildKit bind mount so those wheels are not retained in the runtime image, reducing the measured image size to 11.27 GB. The optimized image was built and smoked successfully on this host.

## 7. QA remediation

| Check | Result |
|---|---|
| nginx MIME configuration | `include /etc/nginx/mime.types;` added; JS served as `application/javascript`, CSS as `text/css` |
| Docker smoke through nginx `:80` | Exit 0 in 7 s; `/health`, `/version`, `/docs`, `/openapi.json` all HTTP 200 with `application/json` / `text/html`; JS/CSS MIME checks passed |
| Docker E2E workflow | Now waits on nginx `:80` and asserts the same endpoints/content types; uploads `docker-e2e-evidence` with `if: always()` |
| gitleaks configuration | No global stopwords; five `condition = "AND"` path/regex allowlists |
| gitleaks HEAD (`--log-opts=-1`) | Exit 0; 1 commit scanned; 0 findings |
| gitleaks full history (`--log-opts=--all`) | Exit 0 in 54 s; 390 commits scanned; 0 findings |
| gitleaks out-of-path negative control | Exit 0; exact fixture accepted only in the allowed path and rejected outside it |
| Deterministic G-1 guardrails | AST/bare-except, TODO triage, TypeScript contract sync, and simulator smoke all passed |
| Evidence validation | JUnit counters reconciled against `<testcase>` elements; coverage counts and finite positive duration validated; head and merge SHAs published separately |
| mypy baseline table | Eight rows now sum to the measured 36 errors |
| `scripts/verify.sh` after QA fixes | Exit 0 in **136 s** with Docker explicitly skipped; **901 total, 886 passed, 0 failed, 0 errors, 15 skipped**; **70.99%** coverage |

`pip-audit` remains available in `scripts/verify_harness.py --baseline`; README and Makefile explicitly distinguish that network-dependent check from the deterministic default `verify.sh` gate.

<div align="center">

# MASSIVE

**Mathematical Architecture for Scalable Social Interactions and Virtual Engine**

*A hybrid physics + AI platform that simulates opinion formation, polarization and
intervention outcomes over complex social systems — from 10 agents to 100 million.*

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python: 3.11+](https://img.shields.io/badge/Python-3.11+-blue?logo=python)](pyproject.toml)
[![Tests](https://github.com/Adlgr87/MASSIVE/actions/workflows/pytest.yml/badge.svg?branch=main)](.github/workflows/pytest.yml)
[![Type-check: MyPy (blocking)](https://github.com/Adlgr87/MASSIVE/actions/workflows/typecheck.yml/badge.svg)](.github/workflows/typecheck.yml)
[Quick start](#-quick-start) · [Architecture](#-architecture) · [API](#-http-api) · [The LLM layer](#-the-llm-layer-natural-language--mathematics) · [Benchmarks](#-benchmarks) · [Docs](#-documentation)

</div>

---

## Why MASSIVE is different

Most social simulators force a choice between scale, scientific rigor and usability.
MASSIVE is **hybrid by design** at every layer:

| Frontier | What we do | Where |
|---|---|---|
| 🌍 **Population-scale via LOD compression** | Agents with identical features collapse into *super-agents*, so **100 million agents run in ~8 GB RAM** — near-constant memory with event-driven, uint8-quantized sparse updates. | `massive_engine.py` |
| 🤖 **LLM as a *mathematical translator*, not a chatbot** | Natural language → validated simulation config under a **versioned machine contract** (v1.1.0): intent classification routes to the right engine, ambiguous requests get `422 + requested_fields`, and every run degrades **deterministically** — basic simulations run without LLM; advanced inverse design fails closed with 503 when no LLM key configured. | `services/llm_orchestrator.py`, `configs/llm_contract/` |
| 🧠 **Liquid neural residual correction** | A Closed-form Continuous-time (CfC) network was trained to learn the systematic bias of the physics engine. Walk-forward validation **disqualified** it (R²=-18.7, 8.2× worse than persistence baseline) — the model is loaded but suppressed by a quality gate. The label-leakage path that produced a spurious ~50 % "improvement" has been removed. See `scripts/validate_cfc_walkforward.py` and `models/cfc_calibrated/validation.json`. | `cfc_engine.py`, `cfc_router.py`, `models/cfc_calibrated/` |
| 📡 **Data assimilation for opinion dynamics** | Sparse Ensemble Kalman Filter fuses real-world observations into the running state, the way numerical weather prediction does. | `massive_core/data_assimilation/` |
| ⚗️ **Scientific opt-in layer** | Adaptive steppers, stability & bifurcation analysis, physics-informed neural nets, network inference and statistical mechanics — all behind explicit config flags that never alter the default dynamics. | `massive_core/` |
| 🧬 **Inverse intervention design** | Ask *"what campaign reaches this consensus?"* — the social architect searches the intervention space backwards from the goal. | `social_architect.py` |
| 🔬 **Validation-first culture** | Pre-registered anti-leakage protocol, seeded RNG everywhere, contract-validated APIs, 16-check CI, offline PVU benchmark suite. | `datasets/pvu_cases/` (sample cases + `datasets/real_cases/` for validation), `benchmarks/` |

---

## 🚀 Quick start

Verified from a clean clone (Python 3.11+, ~2 min install):

```bash
git clone https://github.com/Adlgr87/MASSIVE.git && cd MASSIVE
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # add LLM/social API keys if you have them (optional)

# Canonical versioned API (/v1/*) — interactive docs at /docs
uvicorn backend.app.main:app --host 0.0.0.0 --port 8000
```

```bash
# First simulation in one command (dev mode accepts the documented fallback key)
curl -H "X-API-Key: dev-secret-key" -X POST localhost:8000/v1/simulate \
     -H 'Content-Type: application/json' -d '{"pasos": 30}'
```

Or use the CLI, no server needed:

```bash
python -m massive.cli simulate --pasos 30            # scalar engine + JSON summary
python -m massive.cli scientific --pasos 100 --report --enkf   # scientific run + diagnostics
python -m massive.cli forecast --state '{"opinion":0.5}' --mode monte_carlo --n-runs 200
python -m massive.cli benchmark --offline --seed 42  # PVU-BS validation
python -m massive.cli version
python -m massive.cli serve                            # uvicorn on :8000
```

Or pure Python, zero server:

```python
from services.simulation_service import run_multilayer_simulation
result = run_multilayer_simulation(n_agents=100, steps=50, seed=42)
print(result["landscape"])
```

**Prefer Docker?**

```bash
cp .env.example .env
docker compose up -d --build   # nginx :80 (SPA + API gateway) · :8000 (direct API)
curl -fsS localhost:8000/health
curl -fsS localhost:80/docs
```

The **canonical** Docker path uses `docker-compose.yml` + the multi-stage
`Dockerfile` (`builder-py` → `builder-fe` → `runtime`). It runs **supervisord**
as a **non-root user**: `uvicorn` (FastAPI, `:8000`) + **nginx** (`:80`, serving
the React SPA + proxying `/api/`, `/v1/`, `/docs`, `/openapi.json`,
`/openapi/v1.json`, `/health`, `/ready`, `/version`, `/metrics`). `setcap` grants nginx the `CAP_NET_BIND_SERVICE`
capability so it can bind `:80` inside the non-root container; security headers
(CSP, HSTS, X-Frame-Options `DENY`, `nosniff`) are injected at the edge.

> ℹ️ A legacy single-service variant (`Dockerfile.optimized` +
> `docker-compose.single.yml`) is archived under [`docs/examples/`](docs/examples/).

> Minimum: Python 3.11, 500 MB RAM. CUDA/torch/LLM keys are all optional —
> every optional layer has a deterministic fallback.

### Reproducible verification

```bash
python3 -m pip install uv
./scripts/verify.sh
```

This uses `uv` to create/update the isolated `.venv` from `uv.lock`, then runs
Ruff and Black on tracked Python files, both mypy gates, deterministic G-1
guardrails (AST/bare-except, TODO triage, TypeScript contract sync, simulator
smoke), the full pytest suite with JUnit/coverage artifacts and the existing
30% floor, strict docs, the seeded offline benchmark, and a real Docker smoke
through nginx on `:80` (`/health`, `/version`, `/docs`, `/openapi.json`,
`/openapi/v1.json`, and JS/CSS content types). It prints a final gate table and exits non-zero if a
mandatory gate fails.

The network-dependent `pip-audit` G-1 check remains available in
`./scripts/verify_harness.py --baseline`. `verify.sh` does not claim to run that
network-dependent check; use the baseline harness explicitly when it is needed.

Evidence is written under `artifacts/` (ignored by git). On a host without a
Docker daemon, use `SKIP_DOCKER=1 ./scripts/verify.sh` and record the smoke as
explicitly skipped; the default invocation does not silently skip it.

---

## 🏗 Architecture

```mermaid
flowchart TB
    subgraph Clients
        FE["React frontend (frontend/)"]
        CLI["massive-cli"]
        AG["LLM agents / curl"]
    end

    subgraph API["FastAPI backends"]
        V1["Canonical /v1 (backend/app/)<br/>simulate · forecast · engine · benchmarks · llm<br/>typed DTOs (extra=forbid) · X-API-Key · rate limit"]
        LEG["Legacy /api (api.py)<br/>extract · wizard · simulate-uil<br/><em>deprecated</em>"]
    end

    subgraph Services["services/ — orchestration boundary"]
        ORCH["llm_orchestrator<br/>NL → engine dispatch (contract v1.1.0)"]
        SIM["simulation_service"]
        FOR["forecast_service"]
        FB["factbook_service"]
    end

    subgraph Engines["Scientific engines (repo root)"]
        direction LR
        E1["simulator.py<br/>scalar legacy"]
        E2["multilayer_engine<br/>5D Langevin sociodemographic"]
        E3["massive_engine<br/>LOD super-agents (100M)"]
        E4["energy_engine<br/>social-energy SDE"]
        E5["micro_engine<br/>families of futures"]
        E6["forecast<br/>temporal risk"]
        E7["social_architect<br/>inverse interventions"]
        E8["cfc_engine<br/>liquid-NN residual corrector"]
    end

    subgraph Core["massive_core/ — opt-in scientific layer"]
        C1["adaptive steppers · stability · bifurcation"]
        C2["sparse EnKF assimilation"]
        C3["PINNs · network inference · metalearning"]
        C4["ground_truth/ (Tier 1 microdata parquet)"]
    end

    DATA["CIA World Factbook (sample: 5 countries in `data/factbook/`; full dataset external) (260+ countries)<br/>demographics · Gini · GDP · diversity"]

    Clients --> API --> Services --> Engines --> Core
    FB --> DATA
    ORCH --> Engines
```

Key invariants:

- **The engines are the product** — APIs, CLI and LLM layers are thin, typed boundaries over them.
- **Optional means optional**: no GPU, no LLM key, no Factbook data → everything still runs deterministically (seeds + `PYTHONHASHSEED` respected).
- **Fail-closed security**: staging/production refuse to start serving without `MASSIVE_API_KEY` (singular) and `MASSIVE_API_KEYS` (plural, for multi-key rotation); the dev fallback key is loudly logged and impossible in production.

---

## 📡 HTTP API

**Canonical — `backend.app.main:app`** (recommended for new integrations).
Routes are served under **both** `/v1/*` (canonical) and `/api/v1/*`
(compat alias so the `frontend/src/services/api.ts` client — which uses
`baseURL: "/api"` — keeps working without changes).

| Endpoint | Method | Purpose |
|---|---|---|
| `/v1/simulate` | POST | Scalar simulation (history + summary) |
| `/v1/forecast` | POST | Analytical + Monte-Carlo temporal forecast |
| `/v1/engine/energy` | POST | Social-energy Langevin landscape |
| `/v1/engine/architect` | POST | Inverse intervention search |
| `/v1/benchmarks` | POST | PVU-BS offline validation run |
| `/v1/llm/run_simulation` | POST | **NL intent → engine → narrated result** (contract v1.1.0) |
| `/v1/llm/wizard` | POST | Generate simulation config from description |
| `/v1/llm/extract` | POST | Extract config from uploaded document (PDF/DOCX) |
| `/health` | GET | Liveness probe |
| `/ready` | GET | Readiness probe (required deps only) |
| `/version` | GET | Build metadata |
| `/metrics` | GET | Prometheus metrics (counters + histograms + SLO gauges) |
| `/openapi/v1.json` | GET | OpenAPI v1 spec (filtered to /v1/* endpoints) |
| `/docs` | GET | Auto-generated Swagger UI |

**Legacy — `api.py`** (used by the React frontend; compatibility surface)

`POST /api/extract` (PDF/CSV/JSON/XLSX → config) · `POST /api/wizard` (LLM) ·
`POST /api/simulate-uil` · `POST /api/v1/{architect,forecast,energy}`

**Operational defaults**: `X-API-Key` auth (constant-time compare via `hmac.compare_digest` in `massive_core/config/api_auth.py`) · 60 req/min per IP
(`MASSIVE_RATE_LIMIT_PER_MIN`) · 10 MB body limit (`MASSIVE_MAX_BODY_MB`) ·
CORS allowlist without wildcards · upload extension allowlist ·
`X-Request-ID` correlation on every response · structured access log with duration.
Full variable reference: `.env.example` and [`docs/security/secrets-and-configuration.md`](docs/security/secrets-and-configuration.md).

---

## 🤖 The LLM layer: natural language → mathematics

`POST /v1/llm/run_simulation` turns an intent like
*"Simula el paisaje de energía social para Brasil con desigualdad"* into a seeded,
validated engine run:

1. **Classify** the intent against the machine-readable contract
   (`configs/llm_contract/massive_llm_contract.json`, v1.1.0) → engine family.
2. **Ambiguity protocol**: missing required fields (e.g. forecast horizon) →
   `422` with `requested_fields` — the agent asks the user instead of guessing.
3. **Translate** NL → config with the LLM (Groq / OpenAI / OpenRouter / Ollama) or,
   with **no key configured**, documented deterministic defaults.
4. **Augment** with CIA Factbook parameters when a country is detected (Gini →
   attractor depth, GDP → intervention budgets, diversity → social pressure).
5. **Dispatch** to the right engine; return a typed envelope
   (`sim_id · motor · config · summary · narrative · results{timeline, payload} · assumptions`).

Inherently LLM-driven flows (e.g. the inverse architect) fail closed with a clear
`503` when no key is available — never silently degraded.

---

## 📊 Benchmarks

Measured on the repo's benchmark rig (31 GB RAM — run `benchmark_scalability.py` on your own hardware):

| Engine | 1K agents | 100K | 1M | 100M |
|---|---|---|---|---|
| **MassiveEngine** (LOD aggregated) | 0.39 s · 0.87 GB | 2.3 s · 0.87 GB | 21 s · 0.88 GB | **44 s · 8.3 GB** |
| EnergyEngine | 0.06 s | 3.1 s | 35 s | 16.8 GB required |
| SparseMultilayerEngine | 0.03 s | 6.3 s | 43 s · 1.1 GB | N/A |

Reference micro-benchmarks (2 vCPU sandbox, service-layer path, min of 3):
scalar 50 steps **0.029 s** · multilayer 100×50 **0.008 s** · massive LOD 10K×50 **0.023 s** ·
energy 50×100 **0.012 s** — method in [`docs/performance/baseline.md`](docs/performance/baseline.md).

**Scientific validation**: the PVU-MASSIVE protocol runs real-case studies offline
(`python -m benchmarks.runner --cases datasets/pvu_cases --offline`), with a
pre-registration template to prevent analysis leakage. The CfC residual corrector
was **disqualified** by walk-forward validation
(`scripts/validate_cfc_walkforward.py`): walk-forward R² = **-18.7**, 8.2× worse
than the persistence baseline. The previously reported ~50 % "direction-error"
improvement was traced to label leakage (`correct_residual` interpolating 50 %
toward the known answer) and has been removed. See `models/cfc_calibrated/validation.json`
for the held-out metrics and the *CfC neural corrector — disqualified* section below.

---

## 🎯 Tier 1 Calibration Pipeline

**Capacity Tier 1** (< 500 observations): baselines + aggregate physics parameters
with strong priors only. Neural correctors and per-segment/per-edge parameters are
**forbidden** by protocol — only 169 observations across 12 historical cases exist,
which is insufficient for retraining neural networks.

### Validation Lab pipeline

| Component | Description | Where |
|---|---|---|
| **Immutable pre-registration** | HMAC-authenticated seal of code/config/data hashes, splits, thresholds, priors, and seeds | `massive/core/validation_lab/preregistration.py` |
| **Tier-1 ABC-SMC** | Train-only calibration of aggregate σ, ε, λ with strong priors | `massive/core/validation_lab/calibration.py` |
| **Blind temporal holdout** | Day-0 forecasts, baselines, process metrics, and calibrated intervals | `massive/core/validation_lab/forecasting.py`, `metrics.py` |
| **Mechanism tests** | LOD equivalence, quantization, sensitivity, assimilation robustness, real-experiment audit | `massive/core/validation_lab/mechanisms.py` |
| **Transfer and expert review** | Leave-one-country-out transfer plus structured AI-assisted literature-review draft; human expert sign-off required | `transfer.py`, `configs/validation_lab/expert_review.yaml` |
| **Independent verdict** | Strict PASS/FAIL/BLOCKED report and reproducible artifact manifest | `massive/core/validation_lab/reporting.py` |

Preregistrations and candidate scientific artifacts are HMAC-SHA256 authenticated with an external key at `~/.config/massive/preregistration.key` (override with `MASSIVE_PREREG_KEY_FILE`); no key is stored in the repository.

The real-validation audit found and fixed three pipeline defects without changing thresholds or data splits: forecast members now share the calibration day-0 latent state, mechanism probes read the nested real configuration and calibrated candidate physics, and prior summaries report standard deviation rather than variance. The reproduced baseline and remaining scientific limitations are documented in [`docs/validation/REAL_VALIDATION_DIAGNOSIS.md`](docs/validation/REAL_VALIDATION_DIAGNOSIS.md).

A second, train-only phase uses nested walk-forward selection (`make validate-lab-select`) to compare calibration objectives/rounds, ensemble summaries, persistence blends, and conformal intervals. The selected protocol is committed and sealed before the final holdout is evaluated once; no threshold is tuned.

### Calibrated parameters (Tier 1)

```yaml
sigma: 0.1001          # diffusion coefficient
epsilon: 0.2525        # bounded-confidence threshold
lambda_social: 0.521   # social coupling strength
```

### Baseline results (169 observations, 12 historical cases)

| Baseline | Mean MAE | Mean RMSE |
|---|---|---|
| **persistence** (best) | **0.0482** | 0.0482 |
| mean_reverting | 0.0816 | 0.0816 |
| moving_average | 0.1068 | 0.1068 |
| train_mean | 0.1223 | 0.1223 |
| linear | 0.1274 | 0.1274 |
| seasonal_naive | 0.1440 | 0.1440 |

Any model that does not beat **persistence** (MAE=0.0482) is **not published**.

The legacy backtest table was removed from this README because it used future-derived forcing and did not execute the declared observation operators. The Validation Lab replaces that path with sealed, leakage-checked evaluation. Current real-corpus results are expected to include `FAIL` and `BLOCKED` gates until more independent data, real experiments, and expert review are available.

### CfC neural corrector — disqualified

The Closed-form Continuous-time (CfC) neural corrector was evaluated via walk-forward
validation and **disqualified**:

- CfC RMSE = 0.03763
- Persistence RMSE = 0.00457
- **CfC is 8.2× worse** than persistence — fails the *"Any motor that does not beat
  persistence is not published"* arena rule.

**Arena rule**: *"quien calibra no valida"*. The Validation Lab enforces this with separate
`calibrate` and `validate` commands and a candidate bound to the pre-registration hash.

### Run the pipeline

```bash
# Synthetic end-to-end smoke (no scientific claims)
python scripts/run_validation_lab.py smoke \
  --config configs/validation_lab.smoke.yaml \
  --out reports/validation_lab/smoke

# Real corpus: seal, calibrate on training data only, then validate independently
python scripts/run_validation_lab.py seal \
  --config configs/validation_lab.yaml \
  --out reports/validation_lab/run/preregistration.yaml
python scripts/run_validation_lab.py calibrate \
  --prereg reports/validation_lab/run/preregistration.yaml \
  --out reports/validation_lab/run/calibration_candidate.json
python scripts/run_validation_lab.py validate \
  --prereg reports/validation_lab/run/preregistration.yaml \
  --candidate reports/validation_lab/run/calibration_candidate.json \
  --out reports/validation_lab/run/artifacts

# Dataset and CfC diagnostics
python scripts/validate_dataset.py
python scripts/validate_cfc_walkforward.py
```

Full methodology: [`docs/validation/VALIDATION_LAB.md`](docs/validation/VALIDATION_LAB.md).

---



## 🧪 Quality & production posture

| Signal | Status |
|---|---|
| Test suite | **1106 tests collected** — `pytest tests/`; clean checkout: 1091 passed, 13 skipped (missing git-ignored CfC weights), 2 xfailed (disqualified CfC corrector) |
| Coverage | 71 % branch (scope: engines + services + backend) — `make test-cov` |
| Static quality | ruff + black + mypy (gradual slice) green in CI |
| CI | 12 CI workflows per PR: lint, types, core/scientific/api/full suites, frontend build+lint, Docker compose health, TS-type sync, secret scan, PVU benchmark, Validation Lab smoke |
| Security | fail-closed auth, rate & body limits (`MASSIVE_MAX_BODY_MB`, streaming upload guard), constant-time compares, `n_agents` cap (prevents 8 TB OOM), `max_intentos` clamp (prevents LLM DoS), CSP/HSTS/X-Frame-Options at nginx edge, no secrets in tree |
| Observability | `/metrics` Prometheus (counters + histograms + SLO gauges), W3C TraceContext `traceparent`, `X-Request-ID`, structured access logs, degraded-mode readiness |
| Backup | `scripts/backup_factbook.sh`, `scripts/backup_models.sh`, `scripts/backup_simulations.sh`, `scripts/verify_backup.sh` |
| DR Plan | `docs/disaster_recovery_plan.md` — RTO 30 min, RPO 5 min, 4 recovery scenarios |
| Runbooks | local dev · operations · incidents — `docs/runbooks/` |

---

## 📁 Repository layout

```
MASSIVE/
├── backend/app/          # Canonical FastAPI (/v1): routers, DTOs, security, metrics
│   ├── main.py           # FastAPI entrypoint (8 v1 endpoints + infra)
│   ├── metrics.py        # Prometheus counters + histograms + SLO gauges
│   ├── security.py       # Auth + rate limiting (memory/file backends)
│   ├── models/           # Pydantic v2 DTOs (extra="forbid")
│   └── routers/          # API endpoint modules (sim, forecast, engine, llm, benchmark)
├── massive_core/         # Opt-in scientific layer (steppers, EnKF, PINNs, config…)
│   └── config/           # api_auth, rate_limit, logging, settings, scientific
├── massive/              # CLI + core/factbook (loader, mappings, validator)
│   └── core/             # Legacy core modules (empirical, intervention, utility)
├── services/             # Orchestration boundary (simulation, forecast, LLM, factbook)
├── simulator.py          # Scalar legacy engine (public API: simular, resumen_historial)
├── multilayer_engine.py  # 5D Langevin sociodemographic dynamics
├── massive_engine.py     # LOD super-agent engine (population scale)
├── energy_engine.py      # Social-energy landscape SDE (Euler–Maruyama)
├── micro_engine.py       # Small groups, families of futures, bifurcation analysis
├── social_architect.py   # Inverse intervention strategy search
├── cfc_*.py              # CfC (liquid NN) residual corrector: engine, router, trainer
├── forecast/             # Temporal risk forecasting
├── frontend/             # React 18 + Vite + TS SPA (typed DTOs generated from Python)
├── configs/llm_contract/ # Machine-readable MASSIVE↔LLM contract (v1.1.0)
├── datasets/pvu_cases/   # Offline validation cases (pre-registered)
├── datasets/ground_truth/# Tier 1 microdata (parquet) + sealed splits
├── ground_truth/         # Layer 1 package: microdata loaders, network topology, sealed splits
├── configs/calibrated/   # Tier 1 physics params (v1.0.0) + backtest thresholds + pre-registration
├── benchmarks/           # PVU-BS runner + scientific benchmarks
├── scripts/              # Backup automation, security audit, TS type generator, calibration pipeline
├── docs/                 # MkDocs site + production-readiness suite
├── monitoring/           # Prometheus alert rules + Grafana dashboard spec
└── tests/                # 1106 tests: unit, integration, contract, security, calibration, backtesting, ground-truth
```

---

## 📚 Documentation

| Topic | Link |
|---|---|
| MkDocs site (API reference, validation, science) | `python -m mkdocs serve -a localhost:8001` → http://localhost:8001 |
| API Reference | [`docs/api.md`](docs/api.md) |
| Factbook integration (country-calibrated runs) | [`docs/factbook.md`](docs/factbook.md) |
| Architecture — current state (verified map) | [`docs/architecture/current-state.md`](docs/architecture/current-state.md) |
| Architecture — target state & open decisions | [`docs/architecture/target-state.md`](docs/architecture/target-state.md) |
| Production-readiness audit & risk matrix | [`docs/production-readiness-audit.md`](docs/production-readiness-audit.md) |
| Tier 1 Calibration Report | [`CALIBRATION_REPORT.md`](CALIBRATION_REPORT.md) |
| Observability & Security | [`docs/OBSERVABILITY_AND_SECURITY.md`](docs/OBSERVABILITY_AND_SECURITY.md) |
| Backup & Restore | [`docs/backup_restore.md`](docs/backup_restore.md) |
| Disaster Recovery Plan | [`docs/disaster_recovery_plan.md`](docs/disaster_recovery_plan.md) |
| Performance Report | [`docs/performance_report.md`](docs/performance_report.md) |
| Runbooks (dev · ops · incidents) | [`docs/runbooks/`](docs/runbooks/local-development.md) |
| Security (threat model, secrets) | [`docs/security/threat-model.md`](docs/security/threat-model.md) |
| Testing strategy & coverage | [`docs/testing/test-strategy.md`](docs/testing/test-strategy.md) |
| Performance baseline | [`docs/performance/baseline.md`](docs/performance/baseline.md) |
| Release checklist | [`docs/release-checklist.md`](docs/release-checklist.md) |
| Spanish README | [`README_ES.md`](README_ES.md) |

---

## 🤝 Contributing

PRs are welcome — see [`CONTRIBUTING.md`](CONTRIBUTING.md). In short:

```bash
make install && make test && make lint    # all three green before opening a PR
```

Engine-behavior changes require characterization tests before and numeric
tolerance comparisons after (see the testing strategy doc). New API fields must
regenerate the frontend types (`python scripts/gen_ts_types.py` — CI enforces it).

## 📜 License

Apache License 2.0 — see [`LICENSE`](LICENSE).

---

<div align="center">

*MASSIVE — Mathematical Architecture for Scalable Social Interactions and Virtual Engine.*

</div>

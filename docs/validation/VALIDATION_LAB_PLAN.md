# MASSIVE Validation Lab Implementation Plan

> **For Hermes:** Use subagent-driven-development to implement this plan task-by-task with independent spec and quality review.

**Goal:** Executable, reproducible calibration and independent validation environment with immutable pre-registration, Tier-1 ABC, temporal holdouts, process/distribution/interval metrics, LOD/sensitivity/assimilation/experiment tests, transfer tests, and honest PASS/FAIL/BLOCKED reporting.

**Architecture:** New `massive.core.validation_lab` package plus `scripts/run_validation_lab.py` CLI (`seal`, `calibrate`, `validate`, `smoke`). No new required dependencies beyond NumPy, SciPy and PyYAML.

## Rules

1. Calibrator writes candidates; validator independently verifies sealed preregistration and candidate hash.
2. Preregistration records data hashes, splits, thresholds, priors, seeds, commit and project description; it is immutable and HMAC-authenticated with an external key.
3. Holdout uses day-0/training data only; no assimilation in blind tests.
4. Pool only identical target variables, units, and observation operators; unsupported observables are BLOCKED.
5. Synthetic data only for smoke/stress/recovery and always labelled.
6. Missing real experiments or expert review are BLOCKED, never fabricated.
7. Strict JSON, full provenance and output hashes.

## Module contracts

- `preregistration.py`: canonical/file/tree hashes, build/seal/load/verify immutable YAML preregistration.
- `data.py`: `CaseSeries`, case loading, temporal splits, manifests, operator support.
- `metrics.py`: point/process/interval/subgroup metrics, paired permutation test, block bootstrap, Holm adjustment.
- `forecasting.py`: exact day-0 initialization, observable simulation, baseline predictions, temporal holdout evaluation.
- `calibration.py`: strong truncated-normal priors, deterministic ABC-SMC, synthetic recovery, candidate artifacts.
- `mechanisms.py`: Morris sensitivity, micro-vs-LOD equivalence, quantization probe, assimilation robustness, experiment audit.
- `transfer.py`: leave-one-country-out calibration and evaluation.
- `reporting.py`: PASS/FAIL/BLOCKED report, strict JSON, Markdown, artifact manifest.
- CLI: `seal`, `calibrate`, `validate`, `smoke`; exit codes 0 pass, 1 scientific failure, 2 blocked/invalid.

## Tasks

1. **Preregistration/data:** create `preregistration.py`, `data.py`, tests for sealing/tamper/hash/splits/target grouping.
2. **Metrics/forecasting:** create `metrics.py`, `forecasting.py`, tests for metrics, permutation/bootstrap, day-0 forecasting and baselines.
3. **Calibration:** create `calibration.py`, tests for priors, deterministic ABC-SMC, training-only access and synthetic recovery.
4. **Mechanisms:** create `mechanisms.py`, tests for LOD, quantization, sensitivity, assimilation and experiment registry.
5. **Transfer/reporting:** create `transfer.py`, `reporting.py`, tests for transfer isolation, blocked review, strict JSON and manifests.
6. **CLI/config/docs:** create `__main__.py`, script wrapper, full/smoke YAML, synthetic cases, expert-review and experiment templates, EN/ES docs.
7. **CI/review:** nightly + PR workflow, report comparison script, independent spec and quality review, full test/lint verification.

## Acceptance

- Immutable seal and candidate/preregistration hash binding.
- No holdout values passed to calibration or blind forecasting.
- Real cases grouped by observable; only supported `std(opinion)` cases simulated.
- Every gate is PASS/FAIL/BLOCKED with provenance and limitations.
- Synthetic smoke runs end-to-end deterministically.
- New tests, Ruff, Black and existing suite checked.

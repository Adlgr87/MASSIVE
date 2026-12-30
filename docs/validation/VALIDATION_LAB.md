# MASSIVE Validation Lab

## Purpose

The Validation Lab is an executable environment for calibrating MASSIVE and independently validating it against real-world evidence. It implements the T1-T7 workflow as sealed, reproducible commands and reports `PASS`, `FAIL`, or `BLOCKED` for every gate.

Canonical project identity: **Mathematical Architecture for Scalable Social Interactions and Virtual Engine**.

## Non-negotiable rules

- The calibrator writes a candidate parameter artifact; it never writes the validation verdict.
- The pre-registration is immutable, authenticated with HMAC-SHA256, and binds code, configuration, dataset hashes, splits, thresholds, priors, and seeds. The key lives outside the repository at `~/.config/massive/preregistration.key` by default; set `MASSIVE_PREREG_KEY_FILE` to override it.
- Blind forecasts start from day-0 conditions and never assimilate holdout observations.
- Cases are pooled only when `target_variable`, `target_units`, and `observation_operator` match.
- The validator authenticates the candidate's role, method, success flag, training case IDs, code binding, preregistration hash, and complete scientific payload with HMAC-SHA256.
- Synthetic data are used only for smoke, stress, and parameter-recovery tests.
- Missing real experiments, distributional observations, GPU measurements, or expert review are `BLOCKED`, never fabricated.
- Every artifact records commit, seeds, package versions, input hashes, and output hashes.

## Initialization and mechanism contract

Calibration, blind forecasting, synthetic recovery, and Morris sensitivity use the same day-0 observable-to-state helper and seed derivation. Forecast ensemble members share that latent initial state while retaining independent process-noise seeds. Mechanism settings are read from the nested `mechanisms` block, and the LOD fidelity gate uses the calibrated candidate's σ/ε/λ rather than default physics. Prior summaries report the standard deviation of the truncated normal, not its variance.

The reproduced real-validation failure and the pipeline fixes are documented in [REAL_VALIDATION_DIAGNOSIS.md](REAL_VALIDATION_DIAGNOSIS.md). No threshold or real-data split was changed.

## Train-only protocol selection

`make validate-lab-select` builds rolling-origin folds inside the outer training slices and compares calibration objectives, ABC rounds, ensemble sampling/summaries, persistence blends, and raw versus conformal intervals with leave-one-fold-out selection. The command writes a strict JSON report and a selected YAML config under `reports/validation_lab/phase2/`; its public API accepts training arrays only. The selected config is committed and sealed before the final holdout is evaluated.

## Quick start

```bash
# Synthetic end-to-end smoke (safe for CI)
python scripts/run_validation_lab.py smoke \
  --config configs/validation_lab.smoke.yaml \
  --out reports/validation_lab/smoke

# Real-corpus protocol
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
```

Exit codes: `0` pass, `1` scientific gate failure, `2` blocked or invalid input. The `smoke` command returns zero when execution and artifact production succeed, regardless of the scientific status of synthetic data.

## Test map

| Test | Implementation | Gate |
|---|---|---|
| T1 preregistered temporal holdout | `preregistration.py`, `data.py`, `forecasting.py` | G1, G2 |
| T2 baselines and persistence | `forecasting.py`, existing `benchmarks.baselines` | G3 |
| T3 process and subgroup metrics | `metrics.py` | G3 |
| T4 real social-behaviour experiments | `mechanisms.evaluate_experiment_registry` | T4 |
| T5 micro versus aggregated LOD | `mechanisms.lod_equivalence` | T5 |
| T6 ABC-SMC, synthetic recovery, sensitivity, intervals, assimilation | `calibration.py`, `mechanisms.py`, `metrics.py` | G4, T6 |
| T7 transfer and expert review | `transfer.py`, expert-review YAML | T7 |

## Current real-corpus limits

The repository has 12 historical cases and 169 observations, all marked `empirical_estimated`. Every case has only 11-15 scalar observations, so the corpus remains Tier 1 and no case meets the 30-observation calibration-ready threshold.

The cases declare five target families. The compact simulator currently implements only `std(opinion)`; six `polarization_index` cases are compatible. Vote share, participation, protest support, and consensus cascade observables are reported as unsupported rather than silently compared.

The experiment registry contains 13 curated contrast-level experiments from six peer-reviewed papers, with full citations and extraction evidence in [`datasets/validation_lab/provenance.json`](../../datasets/validation_lab/provenance.json). T4 requires at least 10 real experiments with non-placeholder sources and licenses, DOI or HTTP(S) locators, finite effect sizes, and positive sample sizes; the provenance audit blocks T4 if evidence is missing or does not match the registry. T4 evaluates whether observed directions match preregistered directions; it does not pool heterogeneous effect sizes or establish magnitude validity. The expert-review artifact is an AI-assisted literature review with two independent AI reviews per required phenomenon, not human expert sign-off. It deliberately remains `status: draft` with `human_signoff: false`, so T7 remains `BLOCKED` until human domain experts approve the classifications, evidence, limitations, and preregistered expected classifications. Agreement is the fraction of reviews matching the expected classification, averaged only over required phenomena; it must be at least 0.6. The supplied agreement scalar is checked against the computed value, not trusted on its own.

These are scientific limitations, not pipeline failures.

## AI-assisted literature review — not human expert sign-off

`configs/validation_lab/expert_review.yaml` is a structured **AI-assisted literature review, not human expert sign-off**. Two independent AI reviewers assessed each required phenomenon against real academic literature and the compact Validation Lab model, recording classifications, DOI/HTTP evidence, and limitations. The package is deliberately `status: draft` with `human_signoff: false`; no T7 `PASS` or human-review claim is made.

Before T7 can pass, the owner must appoint at least two human domain experts, have them independently review every required phenomenon, adjudicate disagreements, confirm or revise each preregistered `expected_classification`, and record named sign-off. Only after that approval may the artifact move to `status: final` with `human_signoff: true`. The full phenomenon matrix, citations, and owner checklist are in [EXPERT_REVIEW_AI_ASSISTED.md](EXPERT_REVIEW_AI_ASSISTED.md).

## Artifacts

Each validation run writes:

- `preregistration.yaml` and `preregistration.yaml.sha256`
- `calibration_candidate.json`
- `report.json`
- `report.md`
- `metrics.csv`
- `manifest.json`

Runtime reports are ignored by Git and should be published as CI artifacts or attached to a validation report.

## Reproducibility

Use the same Python environment, commit, configuration, dataset, and seed. The smoke profile is deterministic. The full profile may report `FAIL` or `BLOCKED`; that is an expected scientific outcome and must not be hidden by changing thresholds after the run.

## CI

`.github/workflows/validation-lab.yml` runs unit tests and synthetic smoke on pull requests. Nightly and manual runs execute the full real-corpus profile, upload artifacts, and compare against the previous successful report when available. Scientific `FAIL` remains observational; `BLOCKED` gates, invalid artifacts, or comparison errors fail CI.

# Validation Lab experiment registry

`experiments.csv` contains 13 curated contrast-level experiments from six
peer-reviewed papers. The rows cover conformity and social influence, strategic
voting, affective polarization, political mobilization, and interpersonal trust.
Every row declares `status=real`, a reusable license, a DOI/HTTP(S) locator, a
finite effect size, a positive sample size, and control/treatment means.

`provenance.json` is the audit trail for the registry. It records full citations,
license evidence, the table or passage used for each effect size, sample-size
notes, extraction decisions, and limitations. The runtime validator binds each
CSV row to its provenance entry and blocks the T4 gate if values disagree.

## Schema

The required registry fields are:

```text
experiment_id,mechanism,expected_sign,control_mean,treatment_mean,
n_control,n_treatment,source,license,doi_or_url,effect_size,sample_size,status
```

The curated registry also carries `control_std`, `treatment_std`,
`effect_size_metric`, and `provenance_id`. Standard deviations are left blank
when the source reports only standard errors or when deriving them would require
an assumption not made by the paper.

`effect_size` preserves the source-specific metric documented in
`effect_size_metric` and provenance. Metrics include raw mean differences and
reported Cohen's d values. They are not pooled: the evaluator reports
`mean_effect_size=null` and `mean_hedges_g=null` when the registry contains
heterogeneous metrics.

## Audit

```bash
python - <<'PY'
from massive.core.validation_lab.mechanisms import evaluate_experiment_registry

result = evaluate_experiment_registry(
    "datasets/validation_lab/experiments.csv",
    provenance_path="datasets/validation_lab/provenance.json",
)
print(result["status"], result["reason"])
print(result["metrics"])
PY
```

The tests in `tests/test_validation_lab_experiments.py` also reject tampered
effect sizes and missing evidence passages.

## Scientific limits

- The 13 rows are not 13 independent studies; several contrasts share samples.
- T4 checks directional coherence, not statistical significance or effect-size
  magnitude validity for MASSIVE.
- One trust row is marginal in the source (`p=0.06`); it is retained with that
  limitation rather than presented as conclusive.
- Locators and licenses were checked during curation on 2026-12-29. Runtime
  validation checks structure and provenance consistency, not network access.
- No eligible row was added for spiral of silence, institutional distrust,
  influencer-versus-peer influence, direct economic interest, or identity
  anchoring. Reasons are recorded in `provenance.json` instead of filling gaps
  with weak or invented evidence.

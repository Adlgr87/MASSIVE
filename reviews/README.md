# Independent AI-assisted review records

These JSON files are the raw, independent outputs of two AI literature reviewers commissioned for the MASSIVE Validation Lab T7 package. They are preserved for auditability and are **not human expert sign-off**.

- `independent_reviewer_a.json` — independent AI Reviewer A; 18 academic sources across six phenomena.
- `independent_reviewer_b.json` — independent AI Reviewer B; 17 academic sources across six phenomena.

The consolidated, normalized artifact is `configs/validation_lab/expert_review.yaml`. It remains `status: draft` with `human_signoff: false`; T7 must stay `BLOCKED` until named human domain experts review and approve the package.

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import yaml

from massive.core.validation_lab import __main__ as cli
from massive.core.validation_lab.data import temporal_split
from massive.core.validation_lab.preregistration import sign_artifact


@pytest.mark.parametrize(
    "argv",
    [
        ["seal", "--config", "config.yaml", "--output", "prereg.yaml"],
        [
            "calibrate",
            "--preregistration",
            "prereg.yaml",
            "--candidate",
            "candidate.json",
        ],
        [
            "validate",
            "--preregistration",
            "prereg.yaml",
            "--candidate",
            "candidate.json",
            "--output",
            "artifacts",
        ],
        ["smoke", "--config", "config.yaml", "--output", "smoke"],
    ],
)
def test_parser_exposes_all_commands(argv: list[str]) -> None:
    args = cli.build_parser().parse_args(argv)
    assert args.command == argv[0]


def test_training_tuples_are_invariant_to_holdout_values() -> None:
    case = SimpleNamespace(
        case_id="case_a",
        dates=np.asarray([f"2020-{index + 1:02d}-01" for index in range(10)], dtype=str),
        values=np.asarray([0.20, 0.22, 0.25, 0.28, 0.31, 0.35, 0.38, 0.42, 0.45, 0.47]),
    )
    config = {"dataset": {"train_fraction": 0.7, "min_train": 4}}
    changed_values = case.values.copy()
    changed_values[7:] = [0.99, 0.01, 0.80]

    original = cli._training_tuples([case], config)
    changed = cli._training_tuples(
        [SimpleNamespace(**{**vars(case), "values": changed_values})], config
    )

    assert original[0][0] == changed[0][0] == "case_a"
    np.testing.assert_array_equal(original[0][1], changed[0][1])
    assert len(original[0][1]) == 7
    assert not np.array_equal(original[0][1], case.values)


@pytest.mark.parametrize(
    ("status", "expected"),
    [("PASS", 0), ("FAIL", 1), ("BLOCKED", 2), ("invalid", 2)],
)
def test_exit_code_mapping(status: str, expected: int) -> None:
    assert cli._exit_code_for_status(status) == expected


def test_validate_rejects_candidate_hash_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    preregistration_path = tmp_path / "preregistration.yaml"
    candidate_path = tmp_path / "candidate.json"
    output_dir = tmp_path / "artifacts"
    candidate_path.write_text(json.dumps({"preregistration_sha256": "0" * 64}), encoding="utf-8")
    digest = "a" * 64

    def fake_verify(path: Path, repo_root: Path | None = None) -> dict:
        return {
            "valid": True,
            "authenticated": True,
            "errors": [],
            "sha256": digest,
            "preregistration": {"config": {}, "dataset": {"root": "unused"}},
        }

    monkeypatch.setattr(cli, "verify_preregistration", fake_verify)
    exit_code = cli.main(
        [
            "validate",
            "--preregistration",
            str(preregistration_path),
            "--candidate",
            str(candidate_path),
            "--output",
            str(output_dir),
        ]
    )
    assert exit_code == 2
    assert "does not match" in capsys.readouterr().err
    assert not output_dir.exists()


def test_expert_review_blocks_incomplete_yaml(tmp_path: Path) -> None:
    review_path = tmp_path / "review.yaml"
    review_path.write_text(
        yaml.safe_dump(
            {
                "status": "draft",
                "reviewers": [{"id": "r1"}, {"id": "r2"}],
                "phenomena": [
                    {
                        "id": "spiral_of_silence",
                        "classification": "unreviewed",
                        "reviewer": None,
                        "evidence": [],
                    }
                ],
                "inter_rater_agreement": 0.4,
            }
        ),
        encoding="utf-8",
    )
    result = cli._expert_review_status(
        {"expert_review": {"required": True, "path": str(review_path)}}
    )
    assert result["status"] == "BLOCKED"
    assert "status must be final" in result["reason"]
    assert "inter_rater_agreement" in result["reason"]


def test_expert_review_accepts_final_complete_yaml(tmp_path: Path) -> None:
    review_path = tmp_path / "review.yaml"
    review_path.write_text(
        yaml.safe_dump(
            {
                "status": "final",
                "review_type": "human_expert_review",
                "human_signoff": True,
                "reviewers": [{"id": "r1"}, {"id": "r2"}],
                "phenomena": [
                    {
                        "id": "spiral_of_silence",
                        "expected_classification": "captured",
                        "reviews": [
                            {
                                "reviewer": "r1",
                                "classification": "captured",
                                "evidence": ["Noelle-Neumann 1974 spiral of silence"],
                            },
                            {
                                "reviewer": "r2",
                                "classification": "captured",
                                "evidence": ["Hayes 2013 social pressure review"],
                            },
                        ],
                    }
                ],
                "classification_values": ["captured"],
                "inter_rater_agreement": 1.0,
            }
        ),
        encoding="utf-8",
    )
    result = cli._expert_review_status(
        {
            "expert_review": {
                "required": True,
                "path": str(review_path),
                "required_phenomena": ["spiral_of_silence"],
            }
        }
    )
    assert result["status"] == "PASS"
    assert result["inter_rater_agreement"] == 1.0
    assert result["human_signoff"] is True


@pytest.mark.parametrize("human_signoff", [False, "true", 1])
def test_expert_review_blocks_ai_assisted_without_explicit_human_signoff(
    tmp_path: Path, human_signoff: object
) -> None:
    review_path = tmp_path / "review.yaml"
    review_path.write_text(
        yaml.safe_dump(
            {
                "status": "final",
                "review_type": "ai_assisted_literature_review",
                "human_signoff": human_signoff,
                "reviewers": [{"id": "ai-reviewer-a"}, {"id": "ai-reviewer-b"}],
                "phenomena": [
                    {
                        "id": "spiral_of_silence",
                        "expected_classification": "requires_new_module",
                        "reviews": [
                            {
                                "reviewer": "ai-reviewer-a",
                                "classification": "requires_new_module",
                                "evidence": [
                                    "Noelle-Neumann 1974 https://doi.org/10.1111/j.1460-2466.1974.tb00367.x"
                                ],
                            },
                            {
                                "reviewer": "ai-reviewer-b",
                                "classification": "requires_new_module",
                                "evidence": [
                                    "Glynn, Hayes & Shanahan 1997 https://doi.org/10.1086/297808"
                                ],
                            },
                        ],
                    }
                ],
                "classification_values": ["requires_new_module"],
                "inter_rater_agreement": 1.0,
            }
        ),
        encoding="utf-8",
    )
    result = cli._expert_review_status(
        {
            "expert_review": {
                "required": True,
                "path": str(review_path),
                "required_phenomena": ["spiral_of_silence"],
            }
        }
    )
    assert result["status"] == "BLOCKED"
    assert result["human_signoff"] is False
    assert result["ai_assisted"] is True
    assert "human_signoff must be true" in result["reason"]


def test_expert_review_rejects_duplicate_roster_ids(tmp_path: Path) -> None:
    review_path = tmp_path / "review.yaml"
    review_path.write_text(
        yaml.safe_dump(
            {
                "status": "final",
                "human_signoff": True,
                "reviewers": [{"id": "r1"}, {"id": "r1", "name": "duplicate"}],
                "phenomena": [
                    {
                        "id": "spiral_of_silence",
                        "expected_classification": "captured",
                        "reviews": [
                            {
                                "reviewer": "r1",
                                "classification": "captured",
                                "evidence": ["source one https://example.com/one"],
                            },
                            {
                                "reviewer": "r2",
                                "classification": "captured",
                                "evidence": ["source two https://example.com/two"],
                            },
                        ],
                    }
                ],
                "classification_values": ["captured"],
                "inter_rater_agreement": 0.5,
            }
        ),
        encoding="utf-8",
    )
    result = cli._expert_review_status(
        {
            "expert_review": {
                "required": True,
                "path": str(review_path),
                "required_phenomena": ["spiral_of_silence"],
            }
        }
    )
    assert result["status"] == "BLOCKED"
    assert result["duplicate_roster_ids"] == ["r1"]
    assert "duplicate reviewer ids in roster: r1" in result["reason"]


def test_expert_review_rejects_duplicate_phenomenon_ids(tmp_path: Path) -> None:
    review_path = tmp_path / "review.yaml"
    phenomenon = {
        "id": "spiral_of_silence",
        "expected_classification": "captured",
        "reviews": [
            {
                "reviewer": "r1",
                "classification": "captured",
                "evidence": ["source one https://example.com/one"],
            },
            {
                "reviewer": "r2",
                "classification": "captured",
                "evidence": ["source two https://example.com/two"],
            },
        ],
    }
    review_path.write_text(
        yaml.safe_dump(
            {
                "status": "final",
                "human_signoff": True,
                "reviewers": [{"id": "r1"}, {"id": "r2"}],
                "phenomena": [phenomenon, phenomenon],
                "classification_values": ["captured"],
                "inter_rater_agreement": 1.0,
            }
        ),
        encoding="utf-8",
    )
    result = cli._expert_review_status(
        {
            "expert_review": {
                "required": True,
                "path": str(review_path),
                "required_phenomena": ["spiral_of_silence"],
            }
        }
    )
    assert result["status"] == "BLOCKED"
    assert "duplicate phenomenon id: spiral_of_silence" in result["reason"]


def test_expert_review_rejects_duplicate_reviewer_votes(tmp_path: Path) -> None:
    review_path = tmp_path / "review.yaml"
    reviews = [
        {
            "reviewer": "r1",
            "classification": "captured",
            "evidence": [f"source {index}"],
        }
        for index in range(20)
    ]
    reviews.append(
        {
            "reviewer": "r2",
            "classification": "requires_new_module",
            "evidence": ["independent dissenting source"],
        }
    )
    review_path.write_text(
        yaml.safe_dump(
            {
                "status": "final",
                "reviewers": [{"id": "r1"}, {"id": "r2"}],
                "phenomena": [
                    {
                        "id": "spiral_of_silence",
                        "expected_classification": "captured",
                        "reviews": reviews,
                    }
                ],
                "classification_values": ["captured", "requires_new_module"],
                "inter_rater_agreement": 20 / 21,
            }
        ),
        encoding="utf-8",
    )
    result = cli._expert_review_status(
        {
            "expert_review": {
                "required": True,
                "path": str(review_path),
                "required_phenomena": ["spiral_of_silence"],
            }
        }
    )
    assert result["status"] == "BLOCKED"
    assert "duplicate reviewer votes are not allowed" in result["reason"]
    assert (
        result["duplicate_reviews"]
        == [{"phenomenon_id": "spiral_of_silence", "reviewer_id": "r1"}] * 19
    )


def test_expert_review_rejects_single_reviewer_and_placeholder_evidence(tmp_path: Path) -> None:
    review_path = tmp_path / "review.yaml"
    review_path.write_text(
        yaml.safe_dump(
            {
                "status": "final",
                "reviewers": [{"id": "r1"}, {"id": "r2"}],
                "phenomena": [
                    {
                        "id": "spiral_of_silence",
                        "expected_classification": "captured",
                        "reviews": [
                            {
                                "reviewer": "r1",
                                "classification": "captured",
                                "evidence": ["x"],
                            }
                        ],
                    }
                ],
                "classification_values": ["captured"],
                "inter_rater_agreement": 0.99,
            }
        ),
        encoding="utf-8",
    )
    result = cli._expert_review_status(
        {
            "expert_review": {
                "required": True,
                "path": str(review_path),
                "required_phenomena": ["spiral_of_silence"],
            }
        }
    )
    assert result["status"] == "BLOCKED"
    assert "at least two distinct rostered reviewers" in result["reason"]


def test_expert_review_agreement_cannot_be_diluted_by_extra_phenomena(tmp_path: Path) -> None:
    review_path = tmp_path / "review.yaml"
    review_path.write_text(
        yaml.safe_dump(
            {
                "status": "final",
                "reviewers": [{"id": "r1"}, {"id": "r2"}],
                "phenomena": [
                    {
                        "id": "required_disputed",
                        "expected_classification": "captured",
                        "reviews": [
                            {
                                "reviewer": "r1",
                                "classification": "captured",
                                "evidence": ["source one"],
                            },
                            {
                                "reviewer": "r2",
                                "classification": "requires_new_module",
                                "evidence": ["source two"],
                            },
                        ],
                    },
                    {
                        "id": "extra_unanimous",
                        "expected_classification": "captured",
                        "reviews": [
                            {
                                "reviewer": "r1",
                                "classification": "captured",
                                "evidence": ["source one"],
                            },
                            {
                                "reviewer": "r2",
                                "classification": "captured",
                                "evidence": ["source two"],
                            },
                        ],
                    },
                ],
                "classification_values": ["captured", "requires_new_module"],
                "inter_rater_agreement": 0.9,
            }
        ),
        encoding="utf-8",
    )
    result = cli._expert_review_status(
        {
            "expert_review": {
                "required": True,
                "path": str(review_path),
                "required_phenomena": ["required_disputed"],
            }
        }
    )
    assert result["status"] == "BLOCKED"
    assert result["inter_rater_agreement"] == 0.5


def test_smoke_creates_artifacts_even_when_report_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    training_lengths: list[int] = []

    def fake_calibrator(training, config, preregistration, seed):
        for _case_id, values in training:
            assert np.all((values >= 0.0) & (values <= 1.0))
        training_lengths.extend(len(values) for _case_id, values in training)
        return {
            "status": "ok",
            "success": True,
            "params": {"sigma": 0.1, "epsilon": 0.25, "lambda_social": 0.5},
            "preregistration_sha256": preregistration["seal"]["sha256"],
            "training_case_ids": [case_id for case_id, _values in training],
            "in_domain_mae": 0.1,
            "calibration_diagnostics": {"status": "PASS", "ess": 12.0},
            "synthetic_recovery": {"status": "PASS", "passed": True},
        }

    def fake_evaluator(cases, candidate, config, preregistration, seed):
        case_list = list(cases) if isinstance(cases, (list, tuple)) else [cases]
        rows = []
        for case in case_list:
            _train, holdout, _split = temporal_split(
                case,
                train_fraction=float(config["dataset"]["train_fraction"]),
                min_train=int(config["dataset"]["min_train"]),
            )
            rows.append(
                {
                    "case_id": case.case_id,
                    "status": "ok",
                    "predictions": np.zeros(len(holdout), dtype=float),
                    "intervals": np.tile([[-0.1, 0.1]], (len(holdout), 1)),
                    "baseline_predictions": {"persistence": np.zeros(len(holdout))},
                    "ensemble_trajectories": np.zeros((2, len(holdout))),
                    "model_trajectory": np.zeros(len(holdout)),
                }
            )
        return {
            "status": "ok",
            "cases": rows,
            "day0_initialized": True,
            "leakage_detected": False,
            "aggregate": {
                "mae_ratio_vs_persistence": 0.5,
                "model": {"mae": 0.1, "directional_accuracy": 0.8},
                "persistence": {"mae": 0.2},
                "process": {
                    "wasserstein": 0.01,
                    "symmetric_kl": 0.02,
                    "dtw_rmse": 0.01,
                    "direction_error": 0.02,
                },
                "uncertainty": {"coverage": 0.95, "width": 0.1, "ece": 0.01},
                "paired_case_test": {"p_value": 0.01},
                "n_cases": len(case_list),
            },
        }

    def fake_mechanism(*args, **kwargs):
        return {"status": "PASS", "reason": "synthetic mechanism passed", "metrics": {}}

    monkeypatch.setattr(cli, "abc_smc_tier1", fake_calibrator)
    monkeypatch.setattr(cli, "evaluate_temporal_holdout", fake_evaluator)
    for name in (
        "morris_sensitivity",
        "lod_equivalence",
        "quantization_dead_zone_probe",
        "assimilation_robustness",
        "evaluate_experiment_registry",
        "leave_one_country_out",
    ):
        monkeypatch.setattr(cli, name, fake_mechanism)

    output_dir = tmp_path / "smoke"
    exit_code = cli.main(
        [
            "smoke",
            "--config",
            str(cli.REPO_ROOT / "configs/validation_lab.smoke.yaml"),
            "--output",
            str(output_dir),
        ]
    )
    assert exit_code == 0
    assert training_lengths == [14, 14, 14]
    for filename in (
        "preregistration.yaml",
        "preregistration.yaml.sha256",
        "candidate.json",
        "report.json",
        "report.md",
        "metrics.csv",
        "manifest.json",
    ):
        assert (output_dir / filename).is_file()
    report = json.loads((output_dir / "report.json").read_text(encoding="utf-8"))
    assert report["status"] == "BLOCKED"
    assert report["gates"]["G3"]["status"] == "PASS"
    assert report["gates"]["G4"]["status"] == "PASS"
    assert report["gates"]["T7"]["status"] == "BLOCKED"


def test_candidate_authentication_rejects_wrong_role_and_training_ids(tmp_path: Path) -> None:
    key_file = tmp_path / "candidate.key"
    preregistration = {"code_commit": "abc", "code_dirty_diff_sha256": "def"}
    candidate = sign_artifact(
        {
            "role": "calibrator",
            "method": "tier1_abc_smc",
            "success": True,
            "preregistration_sha256": "a" * 64,
            "code_commit": "abc",
            "code_dirty_diff_sha256": "def",
            "training_case_ids": ["one", "two"],
            "params": {"sigma": 0.1, "epsilon": 0.25, "lambda_social": 0.5},
        },
        key_file=key_file,
    )
    cli._authenticate_candidate(
        candidate, preregistration, "a" * 64, ["two", "one"], key_file=key_file
    )
    with pytest.raises(ValueError, match="role"):
        cli._authenticate_candidate(
            sign_artifact({**candidate, "role": "validator"}, key_file=key_file),
            preregistration,
            "a" * 64,
            ["one", "two"],
            key_file=key_file,
        )
    with pytest.raises(ValueError, match="training_case_ids"):
        cli._authenticate_candidate(
            candidate, preregistration, "a" * 64, ["one"], key_file=key_file
        )
    with pytest.raises(ValueError, match="authentication failed"):
        cli._authenticate_candidate(
            {**candidate, "params": {"sigma": 99.0}},
            preregistration,
            "a" * 64,
            ["one", "two"],
            key_file=key_file,
        )


def test_calibration_and_validation_reject_incompatible_observable_groups() -> None:
    base = {
        "target_variable": "polarization_index",
        "target_units": "index",
        "observation_operator": "std(opinion) / 1.0",
    }
    cli._require_compatible_cases(
        [
            SimpleNamespace(**base),
            SimpleNamespace(**{**base, "observation_operator": "std(opinion)/1.0"}),
        ],
        context="test",
    )
    with pytest.raises(ValueError, match="one target_variable"):
        cli._require_compatible_cases(
            [SimpleNamespace(**base), SimpleNamespace(**{**base, "target_units": "share"})],
            context="test",
        )


def test_empty_threshold_map_is_blocked_not_pass() -> None:
    result = cli._threshold_status({}, {})
    assert result["status"] == "BLOCKED"
    assert "No temporal thresholds" in result["reason"]


def test_leakage_payload_includes_intervals_and_ensemble_outputs() -> None:
    result = {
        "cases": [
            {
                "predictions": [0.2],
                "intervals": [[0.1, 0.3]],
                "baseline_predictions": {"persistence": [0.2]},
                "ensemble_trajectories": [[0.2]],
                "model_trajectory": [0.2],
            }
        ]
    }
    payload = cli._forecast_payload(result)
    assert payload[0]["intervals"] == [[0.1, 0.3]]
    assert payload[0]["ensemble_trajectories"] == [[0.2]]

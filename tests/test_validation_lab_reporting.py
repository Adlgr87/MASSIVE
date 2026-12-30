"""Transfer isolation and strict validation-reporting regression tests."""

from __future__ import annotations

import copy
import csv
import hashlib
import io
import json
from pathlib import Path

import pytest

from massive.core.validation_lab import transfer
from massive.core.validation_lab.preregistration import sign_artifact
from massive.core.validation_lab.reporting import build_report, render_markdown, write_artifacts


@pytest.fixture
def candidate_key_file(tmp_path: Path) -> Path:
    return tmp_path / "candidate.key"


def _case(case_id: str, country: str, *, training_slice=True) -> dict:
    case = {
        "case_id": case_id,
        "country": country,
        "observation_operator": "std(opinion) / 1.0",
        "values": [0.1, 0.2, 0.3, 99.0],
    }
    if training_slice:
        case["training_slice"] = [0.1, 0.2, 0.3]
    return case


def _transfer_cases() -> list[dict]:
    return [
        _case("A1", "A"),
        _case("A2", "A"),
        _case("B1", "B"),
        _case("C1", "C"),
        _case("D1", "D"),
    ]


def _install_transfer_dependencies(monkeypatch: pytest.MonkeyPatch, calibrator, evaluator) -> None:
    monkeypatch.setattr(transfer, "abc_smc_tier1", calibrator)
    monkeypatch.setattr(transfer, "evaluate_temporal_holdout", evaluator)


def test_leave_one_country_out_calibrates_only_on_other_country_training_tuples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[tuple[str, list[float]]]] = []
    evaluated: list[str] = []

    def calibrator(training, config, preregistration, seed):
        calls.append(copy.deepcopy(training))
        return {"status": "ok", "params": {"sigma": 0.1}, "in_domain_mae": 0.5}

    def evaluator(case, candidate, config, seed):
        evaluated.append(case["case_id"])
        return {"status": "PASS", "mae": 0.2, "persistence_mae": 0.4}

    _install_transfer_dependencies(monkeypatch, calibrator, evaluator)
    result = transfer.leave_one_country_out(
        _transfer_cases(), {"transfer": {"min_countries": 3, "max_out_in_ratio": 2.0}}, {}, seed=17
    )

    assert result["status"] == "PASS"
    assert result["countries"] == ["A", "B", "C", "D"]
    assert len(calls) == len(result["folds"]) == 4
    assert sorted(evaluated) == ["A1", "A2", "B1", "C1", "D1"]
    for fold, training in zip(result["folds"], calls, strict=True):
        expected_ids = {
            case["case_id"] for case in _transfer_cases() if case["country"] != fold["country"]
        }
        assert {case_id for case_id, _ in training} == expected_ids
        assert fold["training_case_ids"] == sorted(expected_ids)
        assert fold["country"] not in fold["training_countries"]
        assert all(isinstance(entry, tuple) and len(entry) == 2 for entry in training)
        assert all(values == [0.1, 0.2, 0.3] for _, values in training)
        assert fold["mae"] == pytest.approx(0.2)
        assert fold["persistence_mae"] == pytest.approx(0.4)
        assert fold["out_in_ratio"] == pytest.approx(0.4)
        assert fold["beats_persistence"] is True
        assert fold["status"] == "PASS"
    assert result["metrics"]["n_pass"] == 4
    json.dumps(result, allow_nan=False)


def test_transfer_derives_chronological_training_slice_from_cli_dataset_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[float]] = []

    def calibrator(training, config, preregistration, seed):
        seen.append([list(values) for _, values in training])
        return {"status": "ok", "params": {}, "in_domain_mae": 1.0}

    def evaluator(case, candidate, config, seed):
        return {"status": "PASS", "mae": 0.1, "persistence_mae": 0.2}

    _install_transfer_dependencies(monkeypatch, calibrator, evaluator)
    cases = [
        {
            "case_id": f"{country}-1",
            "country": country,
            "observation_operator": "std(opinion)/1.0",
            "values": list(range(10)),
        }
        for country in ("A", "B", "C")
    ]
    result = transfer.leave_one_country_out(
        cases,
        {"dataset": {"train_fraction": 0.6, "min_train": 2}, "transfer": {"min_countries": 3}},
        {},
        seed=3,
    )

    assert result["status"] == "PASS"
    assert len(seen) == 3
    assert all(values == [list(range(6)), list(range(6))] for values in seen)


def test_transfer_reads_forecasting_aggregate_model_and_persistence_mae(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def evaluator(case, candidate, config, seed):
        return {
            "status": "ok",
            "aggregate": {
                "model": {"mae": 0.2},
                "persistence": {"mae": 0.4},
            },
        }

    _install_transfer_dependencies(
        monkeypatch,
        lambda *args: {"status": "ok", "params": {}, "in_domain_mae": 0.5},
        evaluator,
    )
    result = transfer.leave_one_country_out(
        [_case("A1", "A"), _case("B1", "B"), _case("C1", "C")],
        {"transfer": {"min_countries": 3}},
        {},
        seed=1,
    )

    assert result["status"] == "PASS"
    assert all(fold["mae"] == pytest.approx(0.2) for fold in result["folds"])
    assert all(fold["persistence_mae"] == pytest.approx(0.4) for fold in result["folds"])
    assert all(fold["beats_persistence"] is True for fold in result["folds"])


def test_transfer_with_fewer_than_three_countries_is_blocked_without_calibration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def calibrator(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("calibrator must not run")

    _install_transfer_dependencies(monkeypatch, calibrator, lambda *args: None)
    result = transfer.leave_one_country_out(
        [_case("A1", "A"), _case("B1", "B")], {"transfer": {"min_countries": 3}}, {}, seed=1
    )

    assert result["status"] == "BLOCKED"
    assert result["gate"]["status"] == "BLOCKED"
    assert result["folds"] == []
    assert "at least 3" in result["gate"]["reason"]
    assert called is False


def test_transfer_failed_candidate_blocks_evaluation_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = False

    def evaluator(*args, **kwargs):
        nonlocal evaluated
        evaluated = True
        return {"mae": 0.0, "persistence_mae": 1.0}

    _install_transfer_dependencies(
        monkeypatch,
        lambda *args: {"status": "failed", "success": False, "params": None},
        evaluator,
    )
    result = transfer.leave_one_country_out(
        [_case("A1", "A"), _case("B1", "B"), _case("C1", "C")],
        {"transfer": {"min_countries": 3}},
        {},
        seed=1,
    )

    assert result["status"] == "BLOCKED"
    assert all(fold["status"] == "BLOCKED" for fold in result["folds"])
    assert all("no usable candidate" in fold["reason"] for fold in result["folds"])
    assert evaluated is False


def test_transfer_non_finite_mae_is_blocked_not_silently_scored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_transfer_dependencies(
        monkeypatch,
        lambda *args: {"status": "ok", "params": {}, "in_domain_mae": 0.5},
        lambda *args: {"status": "PASS", "mae": float("nan"), "persistence_mae": 0.4},
    )
    result = transfer.leave_one_country_out(
        [_case("A1", "A"), _case("B1", "B"), _case("C1", "C")],
        {"transfer": {"min_countries": 3}},
        {},
        seed=1,
    )

    assert result["status"] == "BLOCKED"
    assert all(fold["mae"] is None for fold in result["folds"])
    assert all(fold["beats_persistence"] is None for fold in result["folds"])
    assert all(fold["out_in_ratio"] is None for fold in result["folds"])
    json.dumps(result, allow_nan=False)


def test_transfer_missing_in_domain_reference_blocks_ratio_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_transfer_dependencies(
        monkeypatch,
        lambda *args: {"status": "ok", "params": {}},
        lambda *args: {"status": "PASS", "mae": 0.2, "persistence_mae": 0.4},
    )
    result = transfer.leave_one_country_out(
        [_case("A1", "A"), _case("B1", "B"), _case("C1", "C")],
        {"transfer": {"min_countries": 3}},
        {},
        seed=1,
    )

    assert result["status"] == "BLOCKED"
    assert all(fold["beats_persistence"] is True for fold in result["folds"])
    assert all(fold["out_in_ratio"] is None for fold in result["folds"])
    assert all("in-domain reference MAE" in fold["reason"] for fold in result["folds"])


@pytest.mark.parametrize(
    ("mae", "persistence_mae", "reference", "expected"),
    [(0.3, 0.4, 0.1, "FAIL"), (0.5, 0.4, 1.0, "FAIL"), (0.2, 0.4, 0.5, "PASS")],
)
def test_transfer_fold_status_enforces_persistence_and_out_in_ratio(
    monkeypatch: pytest.MonkeyPatch,
    mae: float,
    persistence_mae: float,
    reference: float,
    expected: str,
) -> None:
    _install_transfer_dependencies(
        monkeypatch,
        lambda *args: {"status": "ok", "params": {}, "in_domain_mae": reference},
        lambda *args: {"status": "PASS", "mae": mae, "persistence_mae": persistence_mae},
    )
    result = transfer.leave_one_country_out(
        [_case("A1", "A"), _case("B1", "B"), _case("C1", "C")],
        {"transfer": {"min_countries": 3, "max_out_in_ratio": 2.0}},
        {},
        seed=1,
    )

    assert result["status"] == expected
    assert all(fold["status"] == expected for fold in result["folds"])
    assert all(fold["out_in_ratio"] == pytest.approx(mae / reference) for fold in result["folds"])


def _sealed_preregistration() -> tuple[dict, str]:
    payload = {
        "schema_version": "1.0",
        "domain_of_validity": "Only synthetic countries A-D during the preregistered period.",
        "limitations": ["Preregistered synthetic-data limitation."],
        "seed": 42,
        "code_commit": "prereg-commit",
        "project_description": "Mathematical Architecture for Scalable Social Interactions and Virtual Engine",
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    digest = hashlib.sha256(encoded).hexdigest()
    return {**payload, "seal": {"sha256": digest, "authenticated": True}}, digest


def _cli_results() -> dict:
    return {
        "data": {
            "status": "PASS",
            "n_cases": 4,
            "input_files": ["datasets/cases.csv"],
            "identifiability": {"status": "PASS"},
        },
        "leakage_check": {"status": "PASS", "day0_initialized": True, "leakage_detected": False},
        "temporal": {
            "status": "PASS",
            "mae": 0.2,
            "uncertainty": {"status": "PASS", "coverage_90": 0.9},
        },
        "mechanisms": {
            "sensitivity": {"status": "PASS", "morris": {"mean_abs_ei": 0.1}},
            "lod": {"status": "PASS", "max_wasserstein": 0.01},
            "quantization": {"status": "PASS", "max_deviation": 0.0},
            "calibration": {"status": "PASS", "synthetic_recovery": {"status": "PASS"}},
        },
        "assimilation": {"status": "PASS", "robustness": 0.1},
        "experiments": {"status": "PASS", "n_experiments": 10},
        "transfer": {"status": "PASS", "metrics": {"mean_mae": 0.2, "out_in_ratio": 0.4}},
        "expert_review": {"status": "PASS", "reviewer": "test-reviewer"},
        "environment": {"platform": "test", "python": "3.11"},
        "code_commit": "run-commit",
        "run_timestamp": "2026-01-02T03:04:05+00:00",
    }


def _signed_candidate(preregistration_hash: str, key_file: Path) -> dict:
    return sign_artifact(
        {
            "params": {"sigma": 0.1},
            "preregistration_sha256": preregistration_hash,
        },
        key_file=key_file,
    )


def _report(
    results: dict | None = None,
    *,
    candidate_hash: str | None = None,
    repo_root: Path | None = None,
    key_file: Path,
):
    preregistration, digest = _sealed_preregistration()
    candidate = _signed_candidate(candidate_hash or digest, key_file)
    return build_report(
        _cli_results() if results is None else results,
        preregistration,
        candidate,
        repo_root or Path.cwd(),
        key_file=key_file,
    )


def test_build_report_accepts_cli_results_shape_and_emits_all_gates(
    candidate_key_file: Path,
) -> None:
    report = _report(key_file=candidate_key_file)

    assert report["status"] == "PASS"
    assert list(report["gates"]) == ["G0", "G1", "G2", "G3", "G4", "T4", "T5", "T6", "T7"]
    assert all(gate["status"] == "PASS" for gate in report["gates"].values())
    assert report["provenance"]["commit"] == "run-commit"
    assert report["provenance"]["generated_at"] == "2026-01-02T03:04:05+00:00"
    assert report["environment"]["platform"] == "test"
    assert report["provenance"]["input_hashes"]["results.transfer"]
    json.dumps(report, allow_nan=False)


def test_missing_expert_review_blocks_t7_and_overall_report(candidate_key_file: Path) -> None:
    results = _cli_results()
    results.pop("expert_review")
    report = _report(results, key_file=candidate_key_file)

    assert report["status"] == "BLOCKED"
    assert report["gates"]["T7"]["status"] == "BLOCKED"
    assert "expert review" in report["gates"]["T7"]["reason"].lower()


def test_candidate_preregistration_hash_mismatch_fails_even_when_review_is_missing(
    candidate_key_file: Path,
) -> None:
    results = _cli_results()
    results.pop("expert_review")
    report = _report(results, candidate_hash="0" * 64, key_file=candidate_key_file)

    assert report["status"] == "FAIL"
    assert report["gates"]["G1"]["status"] == "FAIL"
    assert report["gates"]["G1"]["details"]["hash_mismatch"] is True
    assert report["gates"]["T7"]["status"] == "BLOCKED"


def test_top_level_leakage_and_experiment_failures_are_not_ignored(
    candidate_key_file: Path,
) -> None:
    results = _cli_results()
    results["leakage_check"] = {"status": "FAIL", "leakage_detected": True}
    results["experiments"] = {"status": "FAIL", "reason": "registry mismatch"}
    report = _report(results, key_file=candidate_key_file)

    assert report["status"] == "FAIL"
    assert report["gates"]["G2"]["status"] == "FAIL"
    assert report["gates"]["T4"]["status"] == "FAIL"


def test_missing_quantization_evidence_blocks_t5(candidate_key_file: Path) -> None:
    results = _cli_results()
    results["mechanisms"].pop("quantization")
    report = _report(results, key_file=candidate_key_file)

    assert report["status"] == "BLOCKED"
    assert report["gates"]["T5"]["status"] == "BLOCKED"


def test_build_report_converts_non_finite_metrics_to_strict_json(
    candidate_key_file: Path,
) -> None:
    results = _cli_results()
    results["temporal"]["mae"] = float("nan")
    results["temporal"]["rmse"] = float("inf")
    report = _report(results, key_file=candidate_key_file)

    assert report["metrics"]["temporal"]["mae"] is None
    assert report["metrics"]["temporal"]["rmse"] is None
    assert {item["original"] for item in report["artifact_conversions"]} == {"NaN", "Infinity"}
    json.dumps(report, allow_nan=False)


def test_non_finite_values_are_converted_and_artifacts_have_verified_hashes(
    tmp_path: Path, candidate_key_file: Path
) -> None:
    report = _report(key_file=candidate_key_file)
    report["metrics"]["non_finite"] = [float("nan"), float("inf"), float("-inf")]
    paths = write_artifacts(report, tmp_path)

    assert set(paths) == {"report.json", "report.md", "metrics.csv", "manifest.json"}
    assert all(Path(path).is_file() for path in paths.values())
    payloads = {name: Path(path).read_bytes() for name, path in paths.items()}

    def reject_non_json_constant(value: str):
        raise AssertionError(f"non-JSON numeric constant: {value}")

    parsed_report = json.loads(payloads["report.json"], parse_constant=reject_non_json_constant)
    manifest = json.loads(payloads["manifest.json"], parse_constant=reject_non_json_constant)

    assert parsed_report["metrics"]["non_finite"] == [None, None, None]
    conversions = parsed_report["artifact_conversions"]
    assert {item["original"] for item in conversions} == {"NaN", "Infinity", "-Infinity"}
    assert all(item["replacement"] is None for item in conversions)
    assert manifest["report_status"] == "PASS"
    assert manifest["input_file_hashes"]["report_input"]
    assert manifest["input_file_hashes"]["results"]
    for name in ("report.json", "report.md", "metrics.csv"):
        assert manifest["output_file_hashes"][name] == hashlib.sha256(payloads[name]).hexdigest()
        assert manifest["outputs"][name]["bytes"] == len(payloads[name])
    json.dumps(manifest, allow_nan=False)
    rows = list(csv.reader(io.StringIO(payloads["metrics.csv"].decode("utf-8"))))
    assert rows[0] == ["metric", "value"]
    assert any(row[0] == "metrics.non_finite" and row[1] == "[null, null, null]" for row in rows)


def test_markdown_includes_limitations_and_domain_of_validity(
    candidate_key_file: Path,
) -> None:
    results = _cli_results()
    results["transfer"]["limitations"] = ["Transfer component limitation."]
    report = _report(results, key_file=candidate_key_file)
    markdown = render_markdown(report)

    assert "## Limitations" in markdown
    assert "Preregistered synthetic-data limitation." in markdown
    assert "Transfer component limitation." in markdown
    assert "## Domain of validity" in markdown
    assert "Only synthetic countries A-D during the preregistered period." in markdown


def test_unauthenticated_candidate_blocks_g1(candidate_key_file: Path) -> None:
    preregistration, digest = _sealed_preregistration()
    report = build_report(
        _cli_results(),
        preregistration,
        {"preregistration_sha256": digest},
        Path.cwd(),
        key_file=candidate_key_file,
    )
    assert report["gates"]["G1"]["status"] == "BLOCKED"
    assert report["provenance"]["candidate_authenticated"] is False


def test_tampered_candidate_with_nonempty_hmac_blocks_g1(candidate_key_file: Path) -> None:
    preregistration, digest = _sealed_preregistration()
    candidate = _signed_candidate(digest, candidate_key_file)
    candidate["params"]["sigma"] = 99.0
    report = build_report(
        _cli_results(),
        preregistration,
        candidate,
        Path.cwd(),
        key_file=candidate_key_file,
    )
    assert report["gates"]["G1"]["status"] == "BLOCKED"
    assert report["provenance"]["candidate_authenticated"] is False


def test_unauthenticated_seal_blocks_g1(candidate_key_file: Path) -> None:
    preregistration, digest = _sealed_preregistration()
    preregistration["seal"]["authenticated"] = False
    report = build_report(
        _cli_results(),
        preregistration,
        _signed_candidate(digest, candidate_key_file),
        Path.cwd(),
        key_file=candidate_key_file,
    )
    assert report["gates"]["G1"]["status"] == "BLOCKED"
    assert report["provenance"]["authenticated_seal"] is False


def test_missing_uncertainty_evidence_blocks_g4(candidate_key_file: Path) -> None:
    results = _cli_results()
    results["temporal"].pop("uncertainty")
    report = _report(results, key_file=candidate_key_file)
    assert report["gates"]["G4"]["status"] == "BLOCKED"


def test_noncanonical_identity_fails_g1_but_report_uses_canonical_name(
    candidate_key_file: Path,
) -> None:
    preregistration, digest = _sealed_preregistration()
    preregistration["project_description"] = "Noncanonical identity"
    report = build_report(
        _cli_results(),
        preregistration,
        _signed_candidate(digest, candidate_key_file),
        Path.cwd(),
        key_file=candidate_key_file,
    )
    assert report["gates"]["G1"]["status"] == "FAIL"
    assert report["project_description"] == (
        "Mathematical Architecture for Scalable Social Interactions and Virtual Engine"
    )


def test_g3_and_g4_use_separate_predictive_and_uncertainty_evidence(
    candidate_key_file: Path,
) -> None:
    results = _cli_results()
    results["temporal"]["predictive"] = {"status": "FAIL", "reason": "point forecast failed"}
    results["temporal"]["process"] = {"status": "PASS"}
    results["temporal"]["uncertainty"] = {"status": "PASS"}
    report = _report(results, key_file=candidate_key_file)
    assert report["gates"]["G3"]["status"] == "FAIL"
    assert report["gates"]["G4"]["status"] == "PASS"

    results = _cli_results()
    results["temporal"]["predictive"] = {"status": "PASS"}
    results["temporal"]["process"] = {"status": "PASS"}
    results["temporal"]["uncertainty"] = {"status": "FAIL", "reason": "coverage failed"}
    report = _report(results, key_file=candidate_key_file)
    assert report["gates"]["G3"]["status"] == "PASS"
    assert report["gates"]["G4"]["status"] == "FAIL"


def test_missing_calibration_recovery_blocks_t6(candidate_key_file: Path) -> None:
    results = _cli_results()
    results["mechanisms"].pop("calibration")
    report = _report(results, key_file=candidate_key_file)
    assert report["gates"]["T6"]["status"] == "BLOCKED"

"""Leakage and script regression tests for historical backtesting."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
import yaml

from massive.core.backtesting import Backtester, _prereg_content_hash, direction_error
from massive.core.data_provenance import _REGISTRY_PATH
from massive.core.physics_calibration import PHYSICS_RANGES, PhysicsParams

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def case_copy(tmp_path):
    source = ROOT / "datasets" / "real_cases" / "brazil_election_2022"
    root = tmp_path / "cases"
    shutil.copytree(source, root / source.name)
    return root / source.name


def _backtester(
    case_dir, prereg_dir, seed=42, *, seal=True, n_agents=12, ensemble_size=3, **kwargs
):
    bt = Backtester(
        ground_truth_dir=str(case_dir.parent),
        preregistration_dir=str(prereg_dir),
        n_agents=n_agents,
        ensemble_size=ensemble_size,
        seed=seed,
        key_file=Path(prereg_dir).parent / "prereg.key",
        **kwargs,
    )
    if seal:
        bt.create_preregistration(case_dir.name, seed=seed)
    return bt


def test_future_perturbation_preserves_simulation_and_schedule(case_copy, tmp_path):
    original = _backtester(case_copy, tmp_path / "prereg_original")
    result_a = original.run_backtest(case_copy.name)
    schedule_before = original._prepare_day0_inputs(original.load_event(case_copy.name), 42)[
        "intervention_steps"
    ]

    # Change only the future, leaving day 0 and intervention records untouched.
    ts_path = case_copy / "timeseries.csv"
    lines = ts_path.read_text().splitlines()
    for i in range(2, len(lines)):
        date, _ = lines[i].split(",", 1)
        lines[i] = f"{date},0.99"
    ts_path.write_text("\n".join(lines) + "\n")

    perturbed = _backtester(case_copy, tmp_path / "prereg_perturbed")
    result_b = perturbed.run_backtest(case_copy.name)
    np.testing.assert_array_equal(result_a.simulated_trajectory, result_b.simulated_trajectory)
    np.testing.assert_array_equal(result_a.prediction_intervals, result_b.prediction_intervals)
    perturbed_event = perturbed.load_event(case_copy.name)
    assert (
        perturbed._prepare_day0_inputs(perturbed_event, 42)["intervention_steps"] == schedule_before
    )
    assert result_a.simulated_distribution.tolist() == result_b.simulated_distribution.tolist()


def test_preregistration_never_overwrites_existing_record(case_copy, tmp_path):
    prereg_dir = tmp_path / "prereg"
    bt = _backtester(case_copy, prereg_dir, seal=False)
    bt.create_preregistration(case_copy.name)
    path = prereg_dir / f"prereg_{case_copy.name}.yaml"
    before = path.read_bytes()
    assert bt.pre_register(case_copy.name) == yaml.safe_load(before)
    assert path.read_bytes() == before

    # A different runtime seed must be rejected rather than silently rewriting.
    with pytest.raises(ValueError, match="content changed"):
        _backtester(case_copy, prereg_dir, seed=43).pre_register(case_copy.name, seed=43)
    assert path.read_bytes() == before

    loaded = yaml.safe_load(before)
    loaded["thresholds"]["dtw_rmse_max"] = 999
    path.write_text(yaml.safe_dump(loaded))
    with pytest.raises(ValueError, match="tampered"):
        bt.pre_register(case_copy.name)


def test_legacy_backtester_rejects_unsupported_observable(tmp_path):
    source = ROOT / "datasets" / "real_cases" / "brexit_referendum_2016"
    root = tmp_path / "cases"
    shutil.copytree(source, root / source.name)
    bt = Backtester(
        ground_truth_dir=str(root),
        preregistration_dir=str(tmp_path / "prereg"),
        n_agents=12,
        ensemble_size=3,
    )
    with pytest.raises(ValueError, match="supports only polarization_index"):
        bt.load_event(source.name)
    with pytest.raises(ValueError, match="supports only polarization_index"):
        bt.create_preregistration(source.name)


def test_legacy_preregistration_hmac_rejects_recomputed_content_hash(case_copy, tmp_path):
    prereg_dir = tmp_path / "prereg"
    bt = _backtester(case_copy, prereg_dir)
    path = prereg_dir / f"prereg_{case_copy.name}.yaml"
    record = yaml.safe_load(path.read_text())
    record["thresholds"]["dtw_rmse_max"] = 999
    record["content_sha256"] = _prereg_content_hash(record)
    record["seal"]["content_sha256"] = record["content_sha256"]
    path.write_text(yaml.safe_dump(record))
    with pytest.raises(ValueError, match="tampered"):
        bt.pre_register(case_copy.name)


def test_pre_register_fails_closed_without_existing_sealed_record(case_copy, tmp_path):
    prereg_dir = tmp_path / "missing_prereg"
    bt = _backtester(case_copy, prereg_dir, seal=False)

    with pytest.raises(FileNotFoundError, match="Sealed pre-registration not found"):
        bt.pre_register(case_copy.name)
    with pytest.raises(FileNotFoundError, match="Sealed pre-registration not found"):
        bt.run_backtest(case_copy.name)
    assert not prereg_dir.exists()


def test_preregistration_uses_runtime_dir_and_never_writes_registry(
    case_copy, tmp_path, monkeypatch
):
    registry_before = _REGISTRY_PATH.read_bytes() if _REGISTRY_PATH.exists() else None
    import massive.core.data_provenance as provenance

    def forbidden(*args, **kwargs):
        raise AssertionError("pre-registration must not write the provenance registry")

    monkeypatch.setattr(provenance, "register_dataset", forbidden)
    monkeypatch.setattr(provenance, "_save_registry", forbidden)
    prereg_dir = tmp_path / "runtime_prereg"
    bt = _backtester(case_copy, prereg_dir, seed=77)
    result = bt.run_backtest(case_copy.name, seed=77)
    assert Path(result.prereg_path) == prereg_dir / f"prereg_{case_copy.name}.yaml"
    assert Path(result.prereg_path).is_file()
    assert yaml.safe_load(Path(result.prereg_path).read_text())["seed"] == 77
    registry_after = _REGISTRY_PATH.read_bytes() if _REGISTRY_PATH.exists() else None
    assert registry_after == registry_before


def test_g3_excludes_g4_coverage(case_copy, tmp_path):
    bt = _backtester(case_copy, tmp_path / "prereg")
    observed = np.linspace(0.1, 0.4, 8)
    metrics = bt.evaluate(
        {"trajectory": observed, "intervals": np.tile([0.8, 0.9], (8, 1))},
        {"trajectory": observed},
    )
    assert metrics.process_passed is True
    assert metrics.coverage_passed is False
    assert metrics.passed_all is False


def test_scored_trajectory_is_returned_trajectory(case_copy, tmp_path):
    bt = _backtester(case_copy, tmp_path / "prereg")
    result = bt.run_backtest(case_copy.name)
    rescored = bt.evaluate(
        {
            "trajectory": result.simulated_trajectory,
            "intervals": result.prediction_intervals,
        },
        {"trajectory": result.observed_trajectory},
    )
    assert rescored.wasserstein == result.metrics.wasserstein
    assert rescored.kl_divergence == result.metrics.kl_divergence
    assert rescored.dtw_rmse == result.metrics.dtw_rmse
    assert rescored.direction_error == result.metrics.direction_error
    assert rescored.coverage_90ci == result.metrics.coverage_90ci
    assert rescored.passed_all == result.metrics.passed_all
    assert result.observed_distribution.size == 0


def test_ensemble_samples_calibrated_parameters_and_verifies_every_member_day0(
    case_copy, tmp_path, monkeypatch
):
    import massive.core.backtesting as backtesting

    calibrated = PhysicsParams(sigma=0.08, epsilon=0.28, lambda_social=0.4)
    bt = _backtester(
        case_copy,
        tmp_path / "prereg",
        n_agents=24,
        ensemble_size=8,
        calibrated_params=calibrated,
    )
    calls = []
    real_simulate = backtesting.simulate_opinion_dynamics

    def recording_simulate(**kwargs):
        calls.append(kwargs)
        return real_simulate(**kwargs)

    monkeypatch.setattr(backtesting, "simulate_opinion_dynamics", recording_simulate)
    result = bt.run_backtest(case_copy.name)

    assert len(calls) == bt.ensemble_size + 1  # calibrated reference + members
    assert calls[0]["sigma"] == calibrated.sigma
    assert calls[0]["epsilon"] == calibrated.epsilon
    assert calls[0]["lambda_social"] == calibrated.lambda_social
    np.testing.assert_allclose(
        [calls[0][name] for name in ("sigma", "epsilon", "lambda_social")],
        [calibrated.sigma, calibrated.epsilon, calibrated.lambda_social],
    )

    expected_parameters = bt._sample_ensemble_parameters(bt.seed + 20_000)
    np.testing.assert_array_equal(result.ensemble_parameters, expected_parameters)
    for index, call in enumerate(calls[1:]):
        np.testing.assert_allclose(
            [call[name] for name in ("sigma", "epsilon", "lambda_social")],
            expected_parameters[index],
        )
        for column, name in enumerate(("sigma", "epsilon", "lambda_social")):
            lo, hi = PHYSICS_RANGES[name]
            assert lo <= expected_parameters[index, column] <= hi

    p0 = float(result.observed_trajectory[0])
    assert result.gates["G2"] is True
    np.testing.assert_allclose(result.member_initial_polarization, p0, rtol=0.0, atol=1e-12)
    for call in calls:
        np.testing.assert_allclose(np.std(call["initial_opinions"]), p0, rtol=0.0, atol=1e-12)
    member_states = [call["initial_opinions"] for call in calls[1:]]
    assert len({state.tobytes() for state in member_states}) == bt.ensemble_size
    assert len({call["seed"] for call in calls}) == bt.ensemble_size + 1
    assert result.reference_metrics is not None
    assert result.reference_trajectory is not None
    assert len(result.reference_trajectory) == len(result.observed_trajectory)
    rescored_reference = bt.evaluate(
        {
            "trajectory": result.reference_trajectory,
            "intervals": result.prediction_intervals,
        },
        {"trajectory": result.observed_trajectory},
    )
    assert rescored_reference == result.reference_metrics


def test_ensemble_resamples_explicit_posterior_draws(case_copy, tmp_path):
    posterior = np.array(
        [
            [0.04, 0.22, 0.2],
            [0.12, 0.32, 0.8],
        ]
    )
    bt = _backtester(case_copy, tmp_path / "prereg", posterior_samples=posterior)
    result = bt.run_backtest(case_copy.name)
    assert result.ensemble_parameters is not None
    for sample in result.ensemble_parameters:
        assert any(np.array_equal(sample, row) for row in posterior)


def test_direction_zero_semantics():
    assert direction_error([0.0, 0.0, 1.0], [0.0, 0.0, 2.0]) == 0.0
    assert direction_error([0.0, 1.0], [0.0, 0.0]) == 1.0
    assert direction_error([0.0, 0.0], [0.0, 1.0]) == 1.0


def test_script_baseline_raw_payload_and_exit_status(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "run_backtests", ROOT / "scripts" / "run_backtests.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"best_overall_mae": 0.1234}))
    assert module._load_baseline_mae(baseline) == pytest.approx(0.1234)
    assert module._load_baseline_mae(tmp_path / "missing.json") is None

    class FakeResult:
        case_id = "fake"
        seed = 42
        observed_trajectory = np.array([0.1, 0.2])
        simulated_trajectory = np.array([0.1, 0.3])
        simulated_distribution = np.array([-0.2, 0.2])
        observed_distribution = np.array([])
        prediction_intervals = np.array([[0.0, 0.2], [0.2, 0.4]])
        metrics = type(
            "Metrics",
            (),
            {
                "wasserstein": float("nan"),
                "kl_divergence": float("inf"),
                "dtw_rmse": 0.0,
                "direction_error": 0.0,
                "coverage_90ci": 1.0,
                "passed_all": True,
                "process_passed": True,
                "coverage_passed": False,
            },
        )()
        gates = {"G1": True, "G2": True, "G3": True, "G4": False}
        prereg_path = "runtime/prereg_fake.yaml"
        elapsed_seconds = 0.01

    class FakeBacktester:
        def __init__(self, **kwargs):
            self.thresholds = {}

        def run_backtest(self, case_id, seed=None):
            return FakeResult()

    monkeypatch.setattr(module, "Backtester", FakeBacktester)
    out = tmp_path / "results.json"
    assert (
        module.main(["--cases", "fake", "--baseline-report", str(baseline), "--out", str(out)]) == 1
    )
    report = json.loads(out.read_text())
    assert report["baseline_mae"] == pytest.approx(0.1234)
    assert report["all_gates_passed"] is False
    case = report["cases"][0]
    assert case["simulated_trajectory"] == [0.1, 0.3]
    assert case["prediction_intervals"] == [[0.0, 0.2], [0.2, 0.4]]
    assert case["gates"]["G4"] is False
    assert case["metrics"]["wasserstein"] is None
    assert case["metrics"]["kl_divergence"] is None
    assert {item["original"] for item in report["json_conversions"]} == {"NaN", "Infinity"}

    def reject_non_json_constant(value):
        raise AssertionError(f"non-JSON numeric constant: {value}")

    json.loads(out.read_text(), parse_constant=reject_non_json_constant)
    json.dumps(report, allow_nan=False)


def _run_workflow_status_check(tmp_path, monkeypatch, report, exit_code, **overrides):
    workflow = yaml.safe_load((ROOT / ".github/workflows/validation-lab.yml").read_text())
    step = next(
        item
        for item in workflow["jobs"]["full"]["steps"]
        if item.get("name") == "Final validation status check"
    )
    script = step["run"].split("python - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    root = tmp_path / "reports" / "validation_lab" / "full"
    (root / "run").mkdir(parents=True)
    (root / "run" / "report.json").write_text(json.dumps(report, allow_nan=False))
    (root / "validate.exitcode").write_text(str(exit_code))
    env = {
        "VALIDATE_OUTCOME": "success" if exit_code == 0 else "failure",
        "PREVIOUS_OUTCOME": "success",
        "PREVIOUS_FOUND": "false",
        "COMPARE_OUTCOME": "skipped",
    }
    env.update(overrides)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    completed = subprocess.run(
        ["python", "-c", script],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    return completed, json.loads((root / "ci_status.json").read_text())


@pytest.mark.parametrize(
    ("status", "failed_gate", "exit_code", "expected_ci"),
    [
        ("FAIL", "G3", 1, 0),
        ("BLOCKED", "G1", 2, 1),
        ("FAIL", "G1", 1, 1),
        ("FAIL", "G2", 1, 1),
    ],
)
def test_workflow_status_check_allows_only_scientific_failures(
    tmp_path, monkeypatch, status, failed_gate, exit_code, expected_ci
):
    gates = {
        name: {"status": "PASS"} for name in ("G0", "G1", "G2", "G3", "G4", "T4", "T5", "T6", "T7")
    }
    gates[failed_gate]["status"] = status
    report = {"status": status, "gates": gates}
    completed, ci_status = _run_workflow_status_check(tmp_path, monkeypatch, report, exit_code)
    assert completed.returncode == expected_ci, completed.stdout + completed.stderr
    assert ci_status["scientific_fail_observational"] is (expected_ci == 0)


def test_workflow_status_check_fails_comparison_errors(tmp_path, monkeypatch):
    report = {
        "status": "PASS",
        "gates": {name: {"status": "PASS"} for name in ("G1", "G2", "G3", "G4")},
    }
    completed, ci_status = _run_workflow_status_check(
        tmp_path,
        monkeypatch,
        report,
        0,
        PREVIOUS_FOUND="true",
        COMPARE_OUTCOME="failure",
    )
    assert completed.returncode == 1
    assert any("comparison failed" in error for error in ci_status["errors"])


def test_runtime_preregistration_directory_is_ignored():
    ignored = (ROOT / ".gitignore").read_text().splitlines()
    assert "reports/validation/prereg/" in ignored

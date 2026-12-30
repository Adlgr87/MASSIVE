"""Tests for train-only Tier-1 ABC-SMC calibration and synthetic recovery."""

from __future__ import annotations

import hashlib
import inspect
import json

import numpy as np
import pytest
from scipy.stats import truncnorm

from massive.core.physics_calibration import (
    PARAM_NAMES,
    PHYSICS_RANGES,
    p_to_opinions,
    simulate_opinion_dynamics,
)
from massive.core.validation_lab import calibration, transfer
from massive.core.validation_lab.calibration import (
    _build_case_context,
    abc_smc_tier1,
    sample_priors,
    synthetic_parameter_recovery,
)
from massive.core.validation_lab.forecasting import case_initial_opinions

PRIORS = {
    "sigma": {"mean": 0.05, "std": 0.015, "min": 0.01, "max": 0.20},
    "epsilon": {"mean": 0.27, "std": 0.02, "min": 0.20, "max": 0.35},
    "lambda_social": {"mean": 0.45, "std": 0.12, "min": 0.0, "max": 1.0},
}


def _config(**overrides: object) -> dict:
    calibration_config = {
        "priors": PRIORS,
        "n_samples": 24,
        "n_rounds": 2,
        "n_agents": 24,
        "eta": 0.1,
        "tolerance_quantile": 0.5,
        "kernel_scale": 1.0,
    }
    calibration_config.update(overrides)
    return {
        "calibration": calibration_config,
        "synthetic": {"n_steps": 12, "initial_polarization": 0.35},
    }


def _training_case(case_id: str = "train_case") -> tuple[str, np.ndarray]:
    initial = p_to_opinions(0.35, n_agents=24, rng=np.random.default_rng(91))
    trajectory, _ = simulate_opinion_dynamics(
        sigma=0.05,
        epsilon=0.27,
        lambda_social=0.45,
        n_agents=24,
        n_steps=10,
        initial_opinions=initial,
        seed=1234,
    )
    return case_id, trajectory


def _sealed_preregistration() -> dict:
    payload = {
        "schema_version": "1",
        "project": "MASSIVE",
        "calibration": {"method": "tier1_abc_smc"},
        "thresholds": {"recovery_max_normalized_error": 0.35},
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    return {**payload, "seal": {"sha256": hashlib.sha256(encoded).hexdigest()}}


def test_sample_priors_bounds_order_and_determinism() -> None:
    first = sample_priors(64, PRIORS, seed=17)
    repeated = sample_priors(64, PRIORS, seed=17)
    different = sample_priors(64, PRIORS, seed=18)

    assert first.shape == (64, 3)
    np.testing.assert_array_equal(first, repeated)
    assert not np.array_equal(first, different)
    for column, name in enumerate(PARAM_NAMES):
        minimum, maximum = PHYSICS_RANGES[name]
        assert np.all(first[:, column] >= minimum)
        assert np.all(first[:, column] <= maximum)
        assert np.all(first[:, column] >= PRIORS[name]["min"])
        assert np.all(first[:, column] <= PRIORS[name]["max"])
    # Canonical order is sigma, epsilon, lambda_social, not mapping order.
    assert np.mean(first[:, 0]) < np.mean(first[:, 1]) < np.mean(first[:, 2])


def test_prior_summary_reports_standard_deviation_not_variance() -> None:
    case_id, values = _training_case()
    candidate = abc_smc_tier1([(case_id, values)], _config(n_rounds=1), {}, seed=17)

    for name in PARAM_NAMES:
        spec = PRIORS[name]
        a = (spec["min"] - spec["mean"]) / spec["std"]
        b = (spec["max"] - spec["mean"]) / spec["std"]
        expected_std = float(np.sqrt(truncnorm.stats(a, b, loc=spec["mean"], scale=spec["std"])[1]))
        assert candidate["prior_summary"][name]["truncated_std"] == pytest.approx(expected_std)


def test_calibration_and_forecast_share_initialization_contract() -> None:
    case_id = "shared_case"
    observed = np.asarray([0.35, 0.37, 0.40, 0.42], dtype=np.float64)
    context = _build_case_context(case_id, observed, n_agents=24, eta=0.1, seed=42)

    expected = case_initial_opinions(case_id, float(observed[0]), n_agents=24, seed=42)

    np.testing.assert_array_equal(context.initial_opinions, expected)
    assert float(np.std(context.initial_opinions)) == pytest.approx(observed[0], abs=1e-12)


def test_calibration_records_mae_objective() -> None:
    case_id, values = _training_case()
    candidate = abc_smc_tier1(
        [(case_id, values)], _config(n_rounds=1, distance_metric="mae"), {}, seed=17
    )

    assert candidate["distance_metric"] == "mae"
    assert "normalized_trajectory_mae" in candidate["training_metrics"][case_id]


def test_invalid_calibration_metric_is_rejected() -> None:
    case_id, values = _training_case()
    with pytest.raises(ValueError, match="distance_metric"):
        abc_smc_tier1(
            [(case_id, values)], _config(n_rounds=1, distance_metric="unsupported"), {}, seed=17
        )


def test_candidate_role_hash_and_training_only_metrics() -> None:
    case_id, values = _training_case()
    preregistration = _sealed_preregistration()

    candidate = abc_smc_tier1([(case_id, values)], _config(), preregistration, seed=11)

    required = {
        "role",
        "params",
        "posterior_samples",
        "weights",
        "distances",
        "prior_summary",
        "posterior_summary",
        "ess",
        "acceptance_rates",
        "tolerances",
        "training_metrics",
        "in_domain_mae",
        "calibration_diagnostics",
        "preregistration_sha256",
        "seed",
        "method",
    }
    assert required <= candidate.keys()
    assert candidate["role"] == "calibrator"
    assert candidate["method"] == "tier1_abc_smc"
    assert candidate["seed"] == 11
    assert candidate["preregistration_sha256"] == preregistration["seal"]["sha256"]
    assert candidate["preregistration_seal_verified"] is True
    assert candidate["data_boundary"] == "training_only"
    assert candidate["success"] is True
    assert set(candidate["params"]) == set(PARAM_NAMES)
    assert set(candidate["training_metrics"]) == {case_id}
    assert candidate["training_metrics"][case_id]["n_train"] == len(values)
    assert "holdout" not in candidate["training_metrics"][case_id]
    expected_in_domain = np.mean(
        [metrics["trajectory_mae"] for metrics in candidate["training_metrics"].values()]
    )
    assert candidate["in_domain_mae"] == pytest.approx(expected_in_domain)
    diagnostics = candidate["calibration_diagnostics"]
    assert diagnostics["status"] == "PASS"
    assert diagnostics["ess"] == pytest.approx(candidate["ess"])
    assert diagnostics["acceptance_rates"] == candidate["acceptance_rates"]
    assert diagnostics["training_metrics"] == candidate["training_metrics"]
    assert diagnostics["in_domain_mae"] == pytest.approx(candidate["in_domain_mae"])
    assert diagnostics["low_ess"] is False


def test_preregistration_tamper_is_rejected() -> None:
    preregistration = _sealed_preregistration()
    preregistration["thresholds"]["recovery_max_normalized_error"] = 0.99
    case_id, values = _training_case()

    with pytest.raises(ValueError, match="seal sha256 mismatch"):
        abc_smc_tier1([(case_id, values)], _config(), preregistration, seed=11)


def test_train_only_signature_has_no_full_series_or_holdout_argument() -> None:
    parameters = inspect.signature(abc_smc_tier1).parameters
    assert list(parameters) == ["training_cases", "config", "preregistration", "seed"]
    assert all(name not in parameters for name in ("case_series", "holdout", "full_series"))

    case_id, values = _training_case()
    with pytest.raises(ValueError, match="exactly"):
        abc_smc_tier1([(case_id, values, np.array([0.99]))], _config(), {}, seed=11)


def test_posterior_is_deterministic() -> None:
    case_id, values = _training_case()
    config = _config()

    first = abc_smc_tier1([(case_id, values)], config, {}, seed=23)
    second = abc_smc_tier1([(case_id, values)], config, {}, seed=23)

    np.testing.assert_array_equal(first["posterior_samples"], second["posterior_samples"])
    np.testing.assert_array_equal(first["weights"], second["weights"])
    np.testing.assert_array_equal(first["distances"], second["distances"])
    assert first["params"] == second["params"]
    assert first["tolerances"] == second["tolerances"]
    assert first["ess"] == second["ess"]


def test_weights_ess_acceptance_and_bounds_are_valid() -> None:
    case_id, values = _training_case()
    candidate = abc_smc_tier1([(case_id, values)], _config(), {}, seed=29)

    weights = candidate["weights"]
    samples = candidate["posterior_samples"]
    distances = candidate["distances"]
    assert weights.shape == samples.shape[:1] == distances.shape
    assert len(weights) <= 24
    assert np.all(weights >= 0.0)
    assert np.isclose(np.sum(weights), 1.0)
    assert candidate["ess"] == pytest.approx(1.0 / np.sum(weights**2))
    assert 1.0 <= candidate["ess"] <= len(weights) + 1e-12
    assert np.all(np.isfinite(distances))
    assert np.all(distances >= 0.0)
    assert len(candidate["acceptance_rates"]) == 2
    assert all(0.0 <= rate <= 1.0 for rate in candidate["acceptance_rates"])
    # The adaptive tolerance targets the configured quantile of the current
    # proposal distances rather than reusing the previous round's quantile.
    assert candidate["acceptance_rates"][1] == pytest.approx(0.5)
    assert np.all(np.diff(candidate["tolerances"]) <= 1e-12)
    for column, name in enumerate(PARAM_NAMES):
        minimum, maximum = PRIORS[name]["min"], PRIORS[name]["max"]
        assert np.all(samples[:, column] >= minimum)
        assert np.all(samples[:, column] <= maximum)
    # Round two uses importance weights rather than silently retaining the
    # uniform round-zero weights.
    assert not np.allclose(weights, np.full(len(weights), 1.0 / len(weights)))


def test_round_zero_prior_weights_are_uniform() -> None:
    case_id, values = _training_case()
    candidate = abc_smc_tier1([(case_id, values)], _config(n_rounds=1), {}, seed=31)

    assert candidate["success"] is True
    np.testing.assert_allclose(candidate["weights"], np.full(24, 1.0 / 24))
    assert candidate["ess"] == pytest.approx(24.0)


def test_no_acceptance_returns_explicit_failure_without_fallback() -> None:
    case_id, values = _training_case()
    candidate = abc_smc_tier1([(case_id, values)], _config(initial_tolerance=0.0), {}, seed=37)

    assert candidate["status"] == "failed"
    assert candidate["success"] is False
    assert candidate["params"] is None
    assert candidate["posterior_samples"].shape == (0, 3)
    assert candidate["weights"].size == candidate["distances"].size == 0
    assert candidate["ess"] == 0.0
    assert candidate["failure"]["reason"] == "no_particles_accepted"
    assert candidate["failure"]["n_accepted"] == 0
    assert candidate["failure"]["min_distance"] > 0.0
    assert "no best-particle or prior fallback" in candidate["failure"]["message"]
    assert candidate["ess_history"] == [0.0]
    assert candidate["acceptance_rates"] == [0.0]
    assert candidate["distance_history"][-1]["ess"] == 0.0


def test_common_random_numbers_are_reused_across_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case_id, values = _training_case()
    original = calibration.simulate_opinion_dynamics
    calls: list[tuple[int, np.ndarray]] = []

    def recording_simulator(*args: object, **kwargs: object) -> tuple[np.ndarray, np.ndarray]:
        calls.append((int(kwargs["seed"]), np.asarray(kwargs["initial_opinions"]).copy()))
        return original(*args, **kwargs)

    monkeypatch.setattr(calibration, "simulate_opinion_dynamics", recording_simulator)
    candidate = abc_smc_tier1([(case_id, values)], _config(n_rounds=1, n_samples=6), {}, seed=41)

    assert candidate["success"] is True
    assert len(calls) == 6
    assert len({seed for seed, _ in calls}) == 1
    for _, initial in calls[1:]:
        np.testing.assert_array_equal(initial, calls[0][1])


def test_synthetic_parameter_recovery_is_labelled_and_passes() -> None:
    config = _config()
    config["synthetic"]["truth"] = {"sigma": 0.05, "epsilon": 0.27, "lambda_social": 0.45}
    config["recovery"] = {"max_normalized_error": 0.35, "require_coverage": True}

    recovery = synthetic_parameter_recovery(config, seed=7)

    assert recovery["synthetic"] is True
    assert recovery["data_kind"] == "synthetic"
    assert recovery["passed"] is True
    assert recovery["pass_fail"] == "PASS"
    assert recovery["truth"] == config["synthetic"]["truth"]
    assert set(recovery["posterior_median"]) == set(PARAM_NAMES)
    assert recovery["coverage_90"] == dict.fromkeys(PARAM_NAMES, True)
    assert recovery["coverage_90_fraction"] == 1.0
    assert all(np.isfinite(value) for value in recovery["parameter_error"].values())
    assert max(recovery["normalized_parameter_error"].values()) <= 0.35
    assert recovery["candidate"]["n_agents"] <= 40
    assert recovery["candidate"]["n_samples"] <= 24
    assert recovery["candidate"]["n_rounds"] == 2
    assert recovery["candidate"]["calibration_diagnostics"]["status"] in {
        "PASS",
        "BLOCKED",
    }


def test_calibration_invokes_configured_synthetic_recovery() -> None:
    config = _config(n_samples=8, n_rounds=1)
    truth = {"sigma": 0.05, "epsilon": 0.27, "lambda_social": 0.45}
    config["calibration"]["synthetic"] = {
        "n_steps": 8,
        "initial_polarization": 0.35,
        "truth": truth,
    }
    config["calibration"]["recovery"] = {
        "max_normalized_error": 1.0,
        "require_coverage": False,
    }
    case_id, values = _training_case()

    candidate = abc_smc_tier1([(case_id, values)], config, {}, seed=7)

    recovery = candidate["synthetic_recovery"]
    assert recovery["synthetic"] is True
    assert recovery["data_kind"] == "synthetic"
    assert recovery["status"] == "PASS"
    assert recovery["passed"] is True
    assert recovery["truth"] == truth
    assert set(recovery["recovered"]) == set(PARAM_NAMES)
    assert recovery["seed"] == 7
    assert "synthetic_recovery" not in recovery["candidate"]


def test_top_level_synthetic_settings_do_not_implicitly_enable_recovery() -> None:
    case_id, values = _training_case()
    candidate = abc_smc_tier1([(case_id, values)], _config(n_rounds=1), {}, seed=7)
    assert "synthetic_recovery" not in candidate


def test_configured_synthetic_recovery_failure_uses_gate_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case_id, values = _training_case()
    config = _config(n_samples=4, n_rounds=1)
    config["calibration"]["synthetic"] = True
    truth = {"sigma": 0.05, "epsilon": 0.27, "lambda_social": 0.45}
    monkeypatch.setattr(
        calibration,
        "synthetic_parameter_recovery",
        lambda config, seed: {
            "status": "failed",
            "passed": False,
            "posterior_median": None,
            "truth": truth,
        },
    )

    candidate = abc_smc_tier1([(case_id, values)], config, {}, seed=7)

    assert candidate["synthetic_recovery"]["status"] == "FAIL"
    assert candidate["synthetic_recovery"]["recovered"] is None
    assert candidate["synthetic_recovery"]["truth"] == truth


def test_configured_synthetic_recovery_exception_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case_id, values = _training_case()
    config = _config(n_samples=4, n_rounds=1)
    config["calibration"]["synthetic"] = True

    def failed_recovery(config, seed):
        raise RuntimeError("forced recovery failure")

    monkeypatch.setattr(calibration, "synthetic_parameter_recovery", failed_recovery)
    candidate = abc_smc_tier1([(case_id, values)], config, {}, seed=7)

    assert candidate["synthetic_recovery"]["status"] == "BLOCKED"
    assert candidate["synthetic_recovery"]["recovered"] is None
    assert "truth" in candidate["synthetic_recovery"]


def test_prior_bounds_pair_is_respected() -> None:
    priors = {
        **PRIORS,
        "sigma": {"mean": 0.05, "std": 0.015, "bounds": [0.02, 0.08]},
    }

    samples = sample_priors(256, priors, seed=17)

    assert np.all(samples[:, 0] >= 0.02)
    assert np.all(samples[:, 0] <= 0.08)


@pytest.mark.parametrize(
    ("sigma_prior", "message"),
    [
        (
            {"mean": 0.05, "std": 0.015, "distribution": "normal"},
            "unsupported prior distribution",
        ),
        (
            {"mean": 0.05, "std": 0.015, "bounds": [0.02, 0.08], "max": 0.10},
            "cannot be combined",
        ),
    ],
)
def test_invalid_prior_specs_are_rejected(sigma_prior: dict, message: str) -> None:
    priors = {**PRIORS, "sigma": sigma_prior}
    with pytest.raises(ValueError, match=message):
        sample_priors(4, priors, seed=17)


def test_missing_prior_is_rejected() -> None:
    priors = {name: value for name, value in PRIORS.items() if name != "epsilon"}
    with pytest.raises(ValueError, match="missing prior for epsilon"):
        sample_priors(4, priors, seed=17)


@pytest.mark.parametrize("seal", [None, {}, {"sha256": 123}])
def test_malformed_preregistration_seal_is_rejected(seal: object) -> None:
    case_id, values = _training_case()
    with pytest.raises(ValueError, match="preregistration seal"):
        abc_smc_tier1([(case_id, values)], _config(), {"seal": seal}, seed=11)


def test_weighted_quantile_uses_inverse_cdf() -> None:
    values = np.array([20.0, 0.0, 10.0])
    weights = np.array([0.5, 0.2, 0.3])

    assert calibration._weighted_quantile(values, weights, 0.0) == 0.0
    assert calibration._weighted_quantile(values, weights, 0.2) == 0.0
    assert calibration._weighted_quantile(values, weights, 0.21) == 10.0
    assert calibration._weighted_quantile(values, weights, 0.5) == 10.0
    assert calibration._weighted_quantile(values, weights, 0.51) == 20.0
    assert calibration._weighted_quantile(values, weights, 1.0) == 20.0
    assert calibration._weighted_quantile(values, np.array([0.0, 0.0, 1.0]), 0.5) == 10.0


def test_weighted_quantile_upper_endpoint_survives_duplicate_cdf_positions() -> None:
    values = np.asarray([0.0, 1.0, 2.0])
    weights = np.asarray([1.0, 1e-20, 1e-20])
    assert calibration._weighted_quantile(values, weights, 1.0) == 2.0


def test_normalise_weights_allows_negative_infinity_with_finite_mass() -> None:
    weights = calibration._normalise_weights(np.asarray([-np.inf, 0.0, -np.inf]))
    np.testing.assert_array_equal(weights, np.asarray([0.0, 1.0, 0.0]))
    assert calibration._ess(weights) == pytest.approx(1.0)

    with pytest.raises(FloatingPointError, match="at least one finite"):
        calibration._normalise_weights(np.asarray([-np.inf, -np.inf]))
    with pytest.raises(FloatingPointError, match="invalid log values"):
        calibration._normalise_weights(np.asarray([np.inf, 0.0]))
    with pytest.raises(FloatingPointError, match="invalid log values"):
        calibration._normalise_weights(np.asarray([np.nan, 0.0]))


def test_low_ess_is_reported_without_failing_calibration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case_id, values = _training_case()

    def degenerate_weights(log_weights: np.ndarray) -> np.ndarray:
        weights = np.zeros_like(log_weights)
        weights[0] = 1.0
        return weights

    monkeypatch.setattr(calibration, "_normalise_weights", degenerate_weights)
    candidate = abc_smc_tier1([(case_id, values)], _config(), {}, seed=29)

    assert candidate["success"] is True
    assert candidate["ess"] == pytest.approx(1.0)
    assert candidate["low_ess"] is True
    diagnostics = candidate["calibration_diagnostics"]
    assert diagnostics["status"] == "BLOCKED"
    assert diagnostics["low_ess"] is True
    assert diagnostics["ess"] == pytest.approx(1.0)
    assert diagnostics["ess_threshold"] >= 2.0


def test_reflected_normal_density_is_normalised_at_boundaries() -> None:
    grid = np.linspace(0.0, 1.0, 2001)
    for mean in (0.0, 0.5, 1.0):
        log_density = calibration._reflected_normal_logpdf_matrix(
            grid, np.array([mean]), 0.1, 0.0, 1.0
        )[:, 0]
        density = np.exp(log_density)
        integral = float(np.sum((density[:-1] + density[1:]) * np.diff(grid) / 2.0))
        assert integral == pytest.approx(1.0, abs=1e-8)


def test_nonfinite_simulation_output_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    case_id, values = _training_case()

    def nonfinite_simulator(*args: object, **kwargs: object) -> tuple[np.ndarray, np.ndarray]:
        return (
            np.full(int(kwargs["n_steps"]) + 1, np.nan),
            np.zeros(int(kwargs["n_agents"])),
        )

    monkeypatch.setattr(calibration, "simulate_opinion_dynamics", nonfinite_simulator)
    with pytest.raises(RuntimeError, match="non-finite"):
        abc_smc_tier1([(case_id, values)], _config(n_samples=2, n_rounds=1), {}, seed=11)


def test_invalid_importance_weights_record_actual_acceptance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case_id, values = _training_case()

    def invalid_weights(_log_weights: np.ndarray) -> np.ndarray:
        raise FloatingPointError("forced invalid weights")

    monkeypatch.setattr(calibration, "_normalise_weights", invalid_weights)
    candidate = abc_smc_tier1([(case_id, values)], _config(), {}, seed=29)

    assert candidate["success"] is False
    assert candidate["failure"]["reason"] == "invalid_importance_weights"
    assert candidate["failure"]["n_accepted"] > 0
    assert candidate["acceptance_rates"][-1] > 0.0
    assert candidate["ess_history"] == [24.0, 0.0]
    assert candidate["rounds_completed"] == 1


def test_synthetic_recovery_failure_is_explicit() -> None:
    config = _config(n_samples=1, n_rounds=1)
    config["recovery"] = {"max_normalized_error": 0.0, "require_coverage": False}

    recovery = synthetic_parameter_recovery(config, seed=7)

    assert recovery["passed"] is False
    assert recovery["status"] == "failed"
    assert recovery["pass_fail"] == "FAIL"
    assert recovery["failure"]["reason"] == "recovery_threshold_not_met"
    assert recovery["failure"]["max_normalized_error"] > 0.0


def test_invalid_recovery_threshold_is_rejected_before_simulation() -> None:
    config = _config()
    config["recovery"] = {"max_normalized_error": -0.1}

    with pytest.raises(ValueError, match="must be non-negative"):
        synthetic_parameter_recovery(config, seed=7)


def test_malformed_nested_abc_settings_are_rejected() -> None:
    case_id, values = _training_case()
    config = _config()
    config["calibration"].pop("n_samples")
    config["calibration"]["abc_smc"] = "not-a-mapping"

    with pytest.raises(ValueError, match="calibration.abc_smc must be a mapping"):
        abc_smc_tier1([(case_id, values)], config, {}, seed=11)


def _transfer_case(
    case_id: str,
    country: str,
    values: np.ndarray,
    *,
    target_variable: str = "polarization_index",
    target_units: str = "index",
    operator: str = "std(opinion)",
) -> dict:
    return {
        "case_id": case_id,
        "country": country,
        "target_variable": target_variable,
        "target_units": target_units,
        "observation_operator": operator,
        "training_slice": values,
    }


@pytest.mark.parametrize(
    ("field", "different"),
    [
        ("target_variable", "leave_vote_share"),
        ("target_units", "share"),
        ("observation_operator", "std(opinion)/1.0"),
    ],
)
def test_transfer_blocks_incompatible_observables_before_calibration(
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    different: str,
) -> None:
    _, values = _training_case()
    cases = [
        _transfer_case("A1", "A", values),
        _transfer_case("B1", "B", values),
        _transfer_case("C1", "C", values),
    ]
    cases[-1][field] = different
    called = False

    def calibrator(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("incompatible cases must not reach calibration")

    monkeypatch.setattr(transfer, "abc_smc_tier1", calibrator)
    result = transfer.leave_one_country_out(
        cases,
        {"transfer": {"min_countries": 3}},
        {},
        seed=11,
    )

    assert result["status"] == "BLOCKED"
    assert "Incompatible target_variable" in result["gate"]["reason"]
    assert len(result["compatibility_groups"]) == 2
    assert called is False


def test_transfer_normalizes_operator_whitespace(monkeypatch: pytest.MonkeyPatch) -> None:
    _, values = _training_case()
    cases = [
        _transfer_case("A1", "A", values, operator="std(opinion)/1.0"),
        _transfer_case("B1", "B", values, operator="std(opinion) / 1.0"),
        _transfer_case("C1", "C", values, operator=" std(opinion)/1.0 "),
    ]
    monkeypatch.setattr(
        transfer,
        "abc_smc_tier1",
        lambda *args: {"status": "ok", "params": {}, "in_domain_mae": 0.5},
    )
    monkeypatch.setattr(
        transfer,
        "evaluate_temporal_holdout",
        lambda *args: {"status": "PASS", "mae": 0.2, "persistence_mae": 0.4},
    )

    result = transfer.leave_one_country_out(
        cases,
        {"transfer": {"min_countries": 3}},
        {},
        seed=11,
    )

    assert result["status"] == "PASS"
    assert all(fold["out_in_ratio"] == pytest.approx(0.4) for fold in result["folds"])


def test_transfer_uses_calibrator_training_in_domain_mae(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, values = _training_case()
    cases = [
        _transfer_case("A1", "A", values),
        _transfer_case("B1", "B", values),
        _transfer_case("C1", "C", values),
    ]
    config = _config(n_samples=6, n_rounds=1)
    config["transfer"] = {"min_countries": 3, "max_out_in_ratio": 2.0}
    monkeypatch.setattr(transfer, "abc_smc_tier1", abc_smc_tier1)

    def evaluator(case, candidate, config, seed):
        reference = candidate["in_domain_mae"]
        return {
            "status": "PASS",
            "mae": reference * 0.5,
            "persistence_mae": max(1.0, reference),
        }

    monkeypatch.setattr(transfer, "evaluate_temporal_holdout", evaluator)
    result = transfer.leave_one_country_out(cases, config, {}, seed=11)

    assert result["status"] == "PASS"
    assert all(fold["in_domain_mae"] > 0.0 for fold in result["folds"])
    assert all(fold["out_in_ratio"] == pytest.approx(0.5) for fold in result["folds"])

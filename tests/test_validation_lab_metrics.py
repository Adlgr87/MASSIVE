"""Metric and leakage-safe forecasting contracts for the validation lab."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from massive.core.validation_lab.data import CaseSeries
from massive.core.validation_lab.forecasting import (
    _weighted_quantile,
    baseline_predictions,
    case_initial_opinions,
    evaluate_temporal_holdout,
    initial_opinions_from_p,
    simulate_observable,
)
from massive.core.validation_lab.metrics import (
    block_bootstrap_ci,
    direction_error,
    dtw_rmse,
    effective_sample_size,
    holm_adjust,
    interval_metrics,
    paired_case_permutation_test,
    point_metrics,
    process_metrics,
    subgroup_metrics,
    symmetric_kl,
)


def _case(
    values: list[float] | np.ndarray | None = None,
    *,
    case_id: str = "case_a",
    operator: str = "std(opinion)",
    extra: dict[str, np.ndarray] | None = None,
) -> CaseSeries:
    if values is None:
        values = [0.20, 0.22, 0.25, 0.28, 0.31, 0.35, 0.38, 0.42, 0.45, 0.47, 0.50]
    array = np.asarray(values, dtype=np.float64)
    dates = np.asarray([f"2020-{index + 1:02d}-01" for index in range(len(array))], dtype=str)
    return CaseSeries(
        case_id=case_id,
        country="TEST",
        target_variable="polarization_index",
        target_units="index",
        observation_operator=operator,
        dates=dates,
        values=array,
        extra=extra or {},
        meta={},
        path=Path("timeseries.csv"),
    )


def _candidate() -> dict:
    return {
        "params": {"sigma": 0.05, "epsilon": 0.26, "lambda_social": 0.45},
        "posterior_samples": np.asarray(
            [[0.04, 0.24, 0.40], [0.06, 0.27, 0.50], [0.08, 0.29, 0.60]],
            dtype=np.float64,
        ),
        "weights": np.asarray([0.2, 0.3, 0.5], dtype=np.float64),
    }


def _config(horizons: list[int] | None = None) -> dict:
    return {
        "dataset": {"train_fraction": 0.6, "min_train": 4},
        "calibration": {"n_agents": 12},
        "validation": {
            "horizons": horizons or [1, 2, 3],
            "ensemble_size": 4,
            "n_agents": 12,
            "interval_confidence": 0.9,
        },
    }


def test_point_metrics_known_values() -> None:
    metrics = point_metrics([1.0, 2.0, 4.0], [2.0, 2.0, 3.0])
    assert metrics["mae"] == pytest.approx(2.0 / 3.0)
    assert metrics["rmse"] == pytest.approx(np.sqrt(2.0 / 3.0))
    assert metrics["bias"] == pytest.approx(0.0)
    assert metrics["r2"] == pytest.approx(4.0 / 7.0)
    assert metrics["directional_accuracy"] == pytest.approx(0.5)
    assert metrics["mase"] == pytest.approx(4.0 / 9.0)


def test_point_metrics_empty_and_short_are_not_perfect() -> None:
    assert all(value is None for value in point_metrics([], []).values())
    short = point_metrics([1.0], [1.0])
    assert short["mae"] == 0.0
    assert short["r2"] is None
    assert short["directional_accuracy"] is None
    assert short["mase"] is None
    constant = point_metrics([2.0, 2.0], [2.0, 2.0])
    assert constant["r2"] is None
    assert constant["mase"] is None
    assert constant["directional_accuracy"] == 1.0


def test_process_metrics_known_values_and_zero_change() -> None:
    identical = process_metrics([0.0, 1.0, 2.0], [0.0, 1.0, 2.0])
    assert identical["wasserstein"] == 0.0
    assert identical["symmetric_kl"] == 0.0
    assert identical["dtw_rmse"] == 0.0
    assert identical["direction_error"] == 0.0

    assert direction_error([1.0, 1.0, 1.0], [1.0, 1.0, 1.0]) == 0.0
    assert direction_error([0.0, 0.0, 1.0], [0.0, 0.0, 0.0]) == 0.5
    assert direction_error([0.0], [0.0]) is None
    assert dtw_rmse([0.0, 1.0], [1.0, 2.0]) == pytest.approx(np.sqrt(2.0 / 3.0))


def test_symmetric_kl_small_gaussian_and_large_histogram() -> None:
    assert symmetric_kl([0.0, 2.0], [2.0, 4.0]) == pytest.approx(4.0)
    observed = np.linspace(0.0, 1.0, 60)
    predicted = observed + 0.1
    metrics = process_metrics(observed, predicted)
    assert metrics["kl_estimator"] == "histogram"
    assert metrics["symmetric_kl"] is not None
    assert metrics["symmetric_kl"] >= 0.0
    assert process_metrics([], [])["wasserstein"] is None


def test_interval_metrics_coverage_width_ece_score_and_crps() -> None:
    metrics = interval_metrics(
        [0.0, 1.0, 2.0],
        [-1.0, 0.0, 0.0],
        [1.0, 2.0, 1.0],
        samples=[[-1.0, 1.0], [0.0, 2.0], [2.0, 2.0]],
        confidence=0.5,
    )
    assert metrics["coverage"] == pytest.approx(2.0 / 3.0)
    assert metrics["width"] == pytest.approx(5.0 / 3.0)
    assert metrics["ece"] == pytest.approx(1.0 / 6.0)
    assert metrics["interval_score"] == pytest.approx(3.0)
    assert metrics["crps"] == pytest.approx(1.0 / 3.0)
    assert interval_metrics([], [], [])["coverage"] is None
    assert interval_metrics([0.0], [-1.0], [1.0])["crps"] is None


def test_interval_ece_uses_ten_fixed_bins() -> None:
    metrics = interval_metrics(
        [0.0, 0.0],
        [-1.0, -1.0],
        [1.0, 1.0],
        confidence=[0.5, 0.8],
    )
    assert metrics["ece"] == pytest.approx(0.35)


def test_subgroup_metrics_targets_strata_and_unavailable() -> None:
    extra = {
        "P_group_youth": np.asarray([0.1, 0.2, 0.4]),
        "subgroup_region": np.asarray(["north", "south", "north"]),
    }
    metrics = subgroup_metrics(extra, [0.1, 0.2, 0.4], [0.1, 0.2, 0.3])
    assert metrics["status"] == "ok"
    assert metrics["groups"]["P_group_youth"]["mae"] == pytest.approx(0.1 / 3.0)
    assert metrics["groups"]["subgroup_region"]["groups"]["south"]["mae"] == 0.0
    assert metrics["groups"]["subgroup_region"]["groups"]["north"]["mae"] == pytest.approx(0.05)
    assert subgroup_metrics({}, [0.0], [0.0])["status"] == "not_available"


def test_exact_paired_sign_flip_and_determinism() -> None:
    first = paired_case_permutation_test([2.0, 3.0, 4.0], [1.0, 1.0, 1.0])
    second = paired_case_permutation_test([2.0, 3.0, 4.0], [1.0, 1.0, 1.0])
    assert first == second
    assert first["method"] == "exact_sign_flip"
    assert first["n_permutations"] == 8
    assert first["p_value"] == pytest.approx(0.25)
    assert paired_case_permutation_test([0.0, 0.0], [0.0, 0.0])["p_value"] == 1.0
    assert paired_case_permutation_test([])["p_value"] is None


def test_moving_block_bootstrap_is_deterministic() -> None:
    values = np.asarray([1.0, 2.0, 4.0, 8.0, 16.0, 32.0])
    first = block_bootstrap_ci(values, n_resamples=300, block_length=2, confidence=0.9, seed=17)
    second = block_bootstrap_ci(values, n_resamples=300, block_length=2, confidence=0.9, seed=17)
    assert first == second
    assert first["method"] == "circular_moving_block"
    assert first["lower"] <= first["point_estimate"] <= first["upper"]
    assert block_bootstrap_ci([1.0])["lower"] is None


def test_holm_adjustment_known_values() -> None:
    assert holm_adjust([0.01, 0.04, 0.03]) == pytest.approx([0.03, 0.06, 0.06])
    assert holm_adjust([]) == []


def test_effective_sample_size_handles_zero_weights() -> None:
    assert effective_sample_size([0.0, 1.0, 0.0]) == pytest.approx(1.0)
    assert effective_sample_size([1.0, 1.0, 1.0]) == pytest.approx(3.0)
    assert effective_sample_size([0.0, 2.0, 2.0]) == pytest.approx(2.0)
    with pytest.raises(ValueError, match="positive total mass"):
        effective_sample_size([0.0, 0.0])
    with pytest.raises(ValueError, match="non-negative"):
        effective_sample_size([1.0, -1.0])


def test_weighted_quantile_ignores_zero_weight_members() -> None:
    values = np.asarray([0.0, 10.0, 20.0])
    weights = np.asarray([0.0, 1.0, 0.0])
    np.testing.assert_array_equal(
        _weighted_quantile(values, weights, [0.0, 0.25, 0.5, 0.75, 1.0]),
        np.full(5, 10.0),
    )


def test_weighted_quantile_handles_duplicate_cdf_positions() -> None:
    values = np.asarray([0.0, 1.0, 2.0, 3.0])
    weights = np.asarray([1.0, 1e-20, 1e-20, 0.0])
    quantiles = _weighted_quantile(values, weights, [0.0, 0.5, 1.0])
    assert quantiles[0] == pytest.approx(0.0)
    assert quantiles[1] == pytest.approx(0.0)
    assert quantiles[2] == pytest.approx(2.0)


@pytest.mark.parametrize("n_agents", [2, 3, 10, 11])
def test_initial_opinions_exact_after_clipping(n_agents: int) -> None:
    feasible = np.sqrt((2 * (n_agents // 2)) / n_agents)
    for target in (0.0, 0.2, 0.5, feasible):
        opinions = initial_opinions_from_p(target, n_agents=n_agents, seed=9)
        assert opinions.shape == (n_agents,)
        assert np.all(np.isfinite(opinions))
        assert np.all(np.abs(opinions) <= 1.0)
        assert float(np.std(opinions)) == pytest.approx(target, abs=1e-10)
    assert np.all(initial_opinions_from_p(0.0, n_agents=n_agents) == 0.0)


def test_initial_opinions_rejects_infeasible_target() -> None:
    with pytest.raises(ValueError, match="infeasible"):
        initial_opinions_from_p(1.0, n_agents=3)


def test_simulate_observable_preserves_exact_day0_and_is_deterministic() -> None:
    params = {"sigma": 0.05, "epsilon": 0.26, "lambda_social": 0.45}
    first = simulate_observable(params, p0=0.3, n_steps=4, n_agents=12, seed=5)
    second = simulate_observable(params, p0=0.3, n_steps=4, n_agents=12, seed=5)
    assert first.shape == (5,)
    assert first[0] == pytest.approx(0.3, abs=1e-12)
    np.testing.assert_array_equal(first, second)


def test_baseline_shapes_and_known_values() -> None:
    train = np.asarray([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
    baselines = baseline_predictions(train, 3, window=4, season=2)
    assert set(baselines) == {
        "persistence",
        "mean_reverting",
        "train_mean",
        "linear",
        "moving_average",
        "seasonal_naive",
    }
    assert all(values.shape == (3,) for values in baselines.values())
    np.testing.assert_array_equal(baselines["persistence"], [6.0, 6.0, 6.0])
    np.testing.assert_array_equal(baselines["train_mean"], [3.5, 3.5, 3.5])
    np.testing.assert_array_equal(baselines["moving_average"], [4.5, 4.5, 4.5])
    np.testing.assert_allclose(baselines["linear"], [7.0, 8.0, 9.0])
    np.testing.assert_array_equal(baselines["seasonal_naive"], [5.0, 6.0, 5.0])
    short = baseline_predictions([0.3], 2)
    assert all(values.shape == (2,) for values in short.values())
    assert all(np.all(values == 0.3) for values in short.values())


def test_temporal_holdout_standard_shape_and_raw_artifacts() -> None:
    result = evaluate_temporal_holdout(_case(), _candidate(), _config(), seed=13)
    assert result["blocked"] == []
    assert result["status"] == "ok"
    assert result["day0_initialized"] is True
    assert result["leakage_detected"] is False
    assert len(result["cases"]) == 1
    row = result["cases"][0]
    assert row["case_id"] == "case_a"
    assert row["split_index"] == 6
    assert set(row["horizons"]) == {"1", "2", "3"}
    assert len(row["predictions"]) == 3
    assert np.asarray(row["intervals"]).shape == (3, 2)
    assert np.asarray(row["ensemble_trajectories"]).shape == (4, 9)
    assert row["model_trajectory"][row["split_index"]] == pytest.approx(row["predictions"][0])
    assert row["day0_p0"] == pytest.approx(0.2)
    aggregate = result["aggregate"]
    assert aggregate["n_cases"] == 1
    assert aggregate["model"]["mae"] is not None
    assert aggregate["persistence"]["mae"] is not None
    assert aggregate["mae_ratio_vs_persistence"] is not None
    assert aggregate["directional_accuracy"] is not None
    assert aggregate["process"]["dtw_rmse"] is not None
    assert aggregate["uncertainty"]["crps"] is not None


def test_forecast_ensemble_shares_calibration_day0_initial_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _case()
    config = _config()
    candidate = _candidate()
    original = simulate_observable
    initial_states: list[np.ndarray] = []

    def recording_simulator(*args, **kwargs):
        initial_states.append(np.asarray(kwargs["initial_opinions"], dtype=np.float64).copy())
        return original(*args, **kwargs)

    monkeypatch.setattr(
        "massive.core.validation_lab.forecasting.simulate_observable", recording_simulator
    )
    result = evaluate_temporal_holdout(case, candidate, config, seed=13)

    assert result["status"] == "ok"
    assert len(initial_states) == config["validation"]["ensemble_size"]
    expected = case_initial_opinions(
        case.case_id,
        float(case.values[0]),
        n_agents=config["calibration"]["n_agents"],
        seed=13,
    )
    for state in initial_states:
        np.testing.assert_array_equal(state, expected)


@pytest.mark.parametrize("horizons", [[1, 3], [2], [3, 1]])
def test_temporal_holdout_sparse_horizons_are_enumerated(horizons: list[int]) -> None:
    case = _case()
    result = evaluate_temporal_holdout(case, _candidate(), _config(horizons), seed=13)

    assert result["status"] == "ok"
    assert result["blocked"] == []
    row = result["cases"][0]
    expected = sorted(horizons)
    assert list(row["horizons"]) == [str(horizon) for horizon in expected]
    assert len(row["predictions"]) == len(expected)
    assert np.asarray(row["intervals"]).shape == (len(expected), 2)
    assert row["observed"] == [float(case.values[row["split_index"] + h - 1]) for h in expected]
    assert row["dates"] == [str(case.dates[row["split_index"] + h - 1]) for h in expected]
    for prediction, horizon in zip(row["predictions"], expected, strict=True):
        assert prediction == pytest.approx(
            row["model_trajectory"][row["split_index"] + horizon - 1]
        )
    assert result["aggregate"]["uncertainty"]["n_intervals"] == len(expected)


def test_future_holdout_perturbation_cannot_change_predictions() -> None:
    case = _case()
    config = _config()
    candidate = _candidate()
    first = evaluate_temporal_holdout(case, candidate, config, seed=21)
    changed_values = case.values.copy()
    changed_values[6:] = np.asarray([0.99, 0.01, 0.80, 0.20, 0.70])
    changed = evaluate_temporal_holdout(
        replace(case, values=changed_values), candidate, config, seed=21
    )
    first_row, changed_row = first["cases"][0], changed["cases"][0]
    assert first_row["predictions"] == changed_row["predictions"]
    assert first_row["intervals"] == changed_row["intervals"]
    assert first_row["model_trajectory"] == changed_row["model_trajectory"]
    assert first_row["ensemble_trajectories"] == changed_row["ensemble_trajectories"]
    assert first_row["baseline_predictions"] == changed_row["baseline_predictions"]
    assert first_row["observed"] != changed_row["observed"]


def test_weighted_conformal_blend_is_train_only_and_leakage_safe() -> None:
    case = _case()
    config = _config([1, 2])
    config["validation"].update(
        {
            "ensemble_sampling": "weighted",
            "persistence_blend": 0.0,
            "interval_calibration": {
                "method": "conformal",
                "lower_offset": -0.10,
                "upper_offset": 0.20,
            },
        }
    )
    candidate = _candidate()
    first = evaluate_temporal_holdout(case, candidate, config, seed=21)
    changed_values = case.values.copy()
    changed_values[6:] = [0.99, 0.01, 0.80, 0.20, 0.70]
    changed = evaluate_temporal_holdout(
        replace(case, values=changed_values), candidate, config, seed=21
    )
    row = first["cases"][0]
    origin = float(case.values[row["split_index"] - 1])

    assert row["predictions"] == pytest.approx([origin, origin])
    np.testing.assert_allclose(row["intervals"], [[origin - 0.10, origin + 0.20]] * 2)
    assert len(row["ensemble_weights"]) == len(candidate["posterior_samples"])
    assert row["model_trajectory"][0] == pytest.approx(case.values[0])
    assert row["predictions"] == changed["cases"][0]["predictions"]
    assert row["intervals"] == changed["cases"][0]["intervals"]
    assert row["ensemble_trajectories"] == changed["cases"][0]["ensemble_trajectories"]


def test_unsupported_operator_is_blocked_not_scored() -> None:
    result = evaluate_temporal_holdout(
        _case(operator="mean(opinion)"), _candidate(), _config(), seed=3
    )
    assert result["cases"] == []
    assert result["status"] == "blocked"
    assert result["blocked"][0]["case_id"] == "case_a"
    assert "unsupported observation operator" in result["blocked"][0]["reason"]
    assert result["aggregate"]["model"]["mae"] is None
    assert result["aggregate"]["uncertainty"]["coverage"] is None


def test_insufficient_holdout_and_empty_cases_are_blocked() -> None:
    result = evaluate_temporal_holdout(_case(), _candidate(), _config([1, 2, 3, 6]), seed=3)
    assert result["cases"] == []
    assert "holdout" in result["blocked"][0]["reason"]
    empty = evaluate_temporal_holdout([], _candidate(), _config(), seed=3)
    assert empty["cases"] == []
    assert empty["aggregate"]["model"]["mae"] is None
    assert empty["aggregate"]["n_cases"] == 0

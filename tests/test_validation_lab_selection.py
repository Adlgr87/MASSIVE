"""Train-only nested protocol selection contracts."""

from __future__ import annotations

import inspect

import numpy as np
import pytest

from massive.core.validation_lab import selection


def _config() -> dict:
    return {
        "dataset": {"min_train": 4},
        "calibration": {
            "n_agents": 8,
            "n_samples": 8,
            "priors": {
                "sigma": {"mean": 0.08, "sd": 0.01, "min": 0.02, "max": 0.15},
                "epsilon": {"mean": 0.26, "sd": 0.02, "min": 0.20, "max": 0.32},
                "lambda_social": {"mean": 0.50, "sd": 0.05, "min": 0.0, "max": 1.0},
            },
        },
        "validation": {
            "horizons": [1, 2],
            "ensemble_size": 4,
            "n_agents": 8,
            "interval_confidence": 0.9,
            "thresholds": {"max_mae_ratio_vs_persistence": 1.0, "min_coverage_90": 0.85},
        },
    }


def _training_cases() -> list[tuple[str, np.ndarray]]:
    return [
        ("case_a", np.linspace(0.20, 0.50, 8)),
        ("case_b", np.linspace(0.30, 0.42, 8)),
    ]


def test_selection_api_has_no_holdout_or_full_series_argument() -> None:
    parameters = inspect.signature(selection.select_train_only_protocol).parameters
    assert list(parameters) == ["training_cases", "config", "seed"]
    assert all(name not in parameters for name in ("holdout", "case_series", "full_series"))


def test_inner_folds_stay_inside_training_arrays() -> None:
    training = _training_cases()
    folds = selection.build_inner_folds(training, horizons=[1, 2, 3], min_train=4)

    assert len(folds) == 6
    for fold in folds:
        source = dict(training)[fold.case_id]
        assert 4 <= fold.origin < len(source)
        assert len(fold.values) <= len(source)
        np.testing.assert_array_equal(fold.values, source[: len(fold.values)])
        assert max(fold.horizons) <= len(source) - fold.origin


def test_conformal_offsets_are_training_residual_quantiles() -> None:
    rows = [
        {"actual": [0.30, 0.40], "prediction": [0.20, 0.50]},
        {"actual": [0.35], "prediction": [0.25]},
        {"actual": [0.45], "prediction": [0.40]},
    ]
    lower, upper = selection._fit_offsets(rows, 0.9)
    residuals = np.asarray([0.10, -0.10, 0.10, 0.05])

    assert lower == pytest.approx(float(np.quantile(residuals, 0.05, method="linear")))
    assert upper == pytest.approx(float(np.quantile(residuals, 0.95, method="linear")))


def test_apply_selected_protocol_preserves_thresholds() -> None:
    config = _config()
    report = {
        "data_boundary": "training_only",
        "selected_protocol": {
            "calibration": {"n_rounds": 1, "distance_metric": "mae"},
            "validation": {"persistence_blend": 0.1, "interval_calibration": {"method": "raw"}},
        },
    }

    selected = selection.apply_selected_protocol(config, report)

    assert selected["validation"]["thresholds"] == config["validation"]["thresholds"]
    assert selected["calibration"]["n_rounds"] == 1
    assert selected["validation"]["persistence_blend"] == 0.1


def test_nested_selection_is_deterministic_and_train_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        selection,
        "calibration_candidates",
        lambda: [
            {
                "name": "tiny_mae_1r",
                "distance_metric": "mae",
                "distance_weights": {"trajectory_rmse": 1.0, "final_std_error": 0.0},
                "n_rounds": 1,
                "n_samples": 8,
            }
        ],
    )
    monkeypatch.setattr(
        selection,
        "ensemble_candidates",
        lambda: [
            {
                "name": "systematic:posterior_mean:blend=0.00",
                "ensemble_sampling": "systematic",
                "ensemble_strategy": "posterior_mean",
                "persistence_blend": 0.0,
            },
            {
                "name": "systematic:posterior_mean:blend=0.10",
                "ensemble_sampling": "systematic",
                "ensemble_strategy": "posterior_mean",
                "persistence_blend": 0.1,
            },
        ],
    )
    training = _training_cases()
    config = _config()

    first = selection.select_train_only_protocol(training, config, seed=17)
    second = selection.select_train_only_protocol(training, config, seed=17)

    assert first["data_boundary"] == "training_only"
    assert first["train_only"] is True
    assert first["n_folds"] == 6
    assert first["nested_selection"]["method"] == "leave_one_fold_out"
    assert first["final_selection"]["beats_persistence"] in {True, False}
    assert first["selected_protocol"]["validation"]["interval_calibration"]["method"] in {
        "raw",
        "conformal",
    }
    assert first["training_sha256"] == second["training_sha256"]
    assert first["selected_protocol"] == second["selected_protocol"]
    assert first["nested_selection"]["mae"] == second["nested_selection"]["mae"]

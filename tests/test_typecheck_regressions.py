"""Regressions for the explicit type and runtime invariants fixed in CI."""

from __future__ import annotations

import pytest

from massive.core.abcsbi import NeuralPosteriorEstimator
from massive.core.schemas import ParamEntry


def _entry(value: float | list[float]) -> ParamEntry:
    return ParamEntry(
        value=value,
        sem=0.01,
        source_dataset="test",
        estimation_method="fixed",
        empirical_reference="test fixture",
    )


def test_param_entry_scalar_value_accepts_scalar() -> None:
    assert _entry(0.25).scalar_value() == 0.25


def test_param_entry_scalar_value_rejects_interval() -> None:
    with pytest.raises(ValueError, match="cannot be an interval"):
        _entry([0.20, 0.35]).scalar_value()


def test_neural_posterior_sample_rejects_incomplete_fit() -> None:
    estimator = NeuralPosteriorEstimator()
    estimator._fitted = True
    with pytest.raises(RuntimeError, match="Call fit"):
        estimator.sample(1)


def test_neural_posterior_density_rejects_incomplete_fit() -> None:
    estimator = NeuralPosteriorEstimator()
    estimator._fitted = True
    with pytest.raises(RuntimeError, match="Call fit"):
        estimator.density([[0.0, 0.0, 0.0]])

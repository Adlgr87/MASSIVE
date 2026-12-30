"""Leakage-safe temporal forecasting and baseline evaluation.

The blind forecaster receives a case only to obtain its chronological split.
Simulation is initialized from the first *training* polarization value and
receives a step count, never observed holdout values.  Baselines are likewise
fit on the training slice only.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

from massive.core.physics_calibration import (
    PARAM_NAMES,
    PhysicsParams,
    simulate_opinion_dynamics,
)
from massive.core.validation_lab.data import CaseSeries, operator_supported, temporal_split
from massive.core.validation_lab.metrics import (
    interval_metrics,
    paired_case_permutation_test,
    point_metrics,
    process_metrics,
    subgroup_metrics,
)

_BASELINE_NAMES = (
    "persistence",
    "mean_reverting",
    "train_mean",
    "linear",
    "moving_average",
    "seasonal_naive",
)


def _derive_seed(seed: int, *parts: str) -> int:
    """Derive a stable sub-seed without Python's process-randomized hash."""
    material = repr((int(seed), *parts)).encode("utf-8")
    return int.from_bytes(hashlib.sha256(material).digest()[:8], "big")


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)) or int(value) < 1:
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


def initial_opinions_from_p(
    p_value: float,
    n_agents: int,
    seed: int = 0,
) -> np.ndarray:
    """Construct bounded opinions whose population std equals ``p_value``.

    A symmetric zero-mean base is rescaled and, when necessary, bisected
    *after* clipping so the final in-domain array has the requested standard
    deviation.  Polarization one is feasible only for an even number of
    agents; odd populations have a maximum of ``sqrt((n-1)/n)``.
    """
    count = _positive_int(n_agents, "n_agents")
    raw_target = float(p_value)
    if not math.isfinite(raw_target):
        raise ValueError("p_value must be finite")
    target = float(np.clip(raw_target, 0.0, 1.0))
    feasible_max = math.sqrt((2 * (count // 2)) / count)
    if target > feasible_max + 1e-12:
        raise ValueError(
            f"polarization {target!r} is infeasible for {count} bounded agents; "
            f"maximum is {feasible_max:.12g}"
        )
    target = min(target, feasible_max)
    if target == 0.0:
        return np.zeros(count, dtype=np.float64)
    if abs(target - feasible_max) <= 1e-14:
        base = np.linspace(-1.0, 1.0, count)
        return np.sign(base).astype(np.float64)

    rng = np.random.default_rng(_derive_seed(int(seed), "initial_opinions"))
    half = count // 2
    raw = rng.standard_normal(half)
    base = np.zeros(count, dtype=np.float64)
    base[:half] = raw
    if count % 2 == 0:
        base[half:] = -raw
    else:
        base[half + 1 :] = -raw[::-1]
    base -= float(np.mean(base))
    base_std = float(np.std(base))
    if base_std <= np.finfo(np.float64).eps:
        base = np.linspace(-1.0, 1.0, count)
        base -= float(np.mean(base))
        base_std = float(np.std(base))
    base /= base_std

    if target < 1e-10:
        opinions = base * target
    else:

        def achieved(scale: float) -> float:
            return float(np.std(np.clip(scale * base, -1.0, 1.0)))

        low, high = 0.0, max(1.0, target)
        while achieved(high) < target and high < 1e12:
            high *= 2.0
        for _ in range(100):
            middle = (low + high) / 2.0
            if achieved(middle) < target:
                low = middle
            else:
                high = middle
        opinions = np.clip(high * base, -1.0, 1.0)

    # Remove the last few ulps without reintroducing out-of-domain values.
    current = float(np.std(opinions))
    if current > 0.0:
        corrected = opinions * (target / current)
        if np.max(np.abs(corrected)) <= 1.0 + 1e-12:
            opinions = np.clip(corrected, -1.0, 1.0)
    if not np.isclose(float(np.std(opinions)), target, rtol=0.0, atol=1e-10):
        raise RuntimeError("failed to construct exact bounded polarization initialization")
    return opinions.astype(np.float64, copy=False)


def case_initial_opinions(
    case_id: str,
    p_value: float,
    n_agents: int,
    seed: int,
) -> np.ndarray:
    """Build the shared day-0 latent state used by every validation stage."""
    initial_seed = _derive_seed(int(seed), "initial_opinions", case_id)
    return initial_opinions_from_p(float(p_value), n_agents=n_agents, seed=initial_seed)


def case_simulation_seed(seed: int, case_id: str) -> int:
    """Derive the common calibration/sensitivity simulation noise seed."""
    return _derive_seed(int(seed), "simulation_noise", case_id)


def simulate_observable(
    params: Mapping[str, Any] | PhysicsParams,
    p0: float | None = None,
    n_steps: int = 0,
    n_agents: int | None = None,
    seed: int = 0,
    *,
    initial_polarization: float | None = None,
    initial_opinions: Any | None = None,
    eta: float = 0.1,
    interventions: list[tuple[int, dict]] | None = None,
    attractor_strength: float = 1.0,
    attractor_position: float = 0.7,
) -> np.ndarray:
    """Wrap the compact physics engine and return only its P trajectory."""
    if p0 is not None and initial_polarization is not None:
        raise ValueError("specify only one of p0 and initial_polarization")
    if p0 is None:
        p0 = initial_polarization
    if p0 is not None and initial_opinions is not None:
        raise ValueError("specify p0 or initial_opinions, not both")
    if isinstance(n_steps, bool) or not isinstance(n_steps, (int, np.integer)) or n_steps < 0:
        raise ValueError("n_steps must be a non-negative integer")

    if isinstance(params, PhysicsParams):
        physics = PhysicsParams(params.sigma, params.epsilon, params.lambda_social)
    elif isinstance(params, Mapping):
        raw_params = params.get("params", params)
        if not isinstance(raw_params, Mapping):
            raise ValueError("params.params must be a mapping")
        physics = PhysicsParams.from_dict({name: raw_params[name] for name in PARAM_NAMES})
    else:
        raise ValueError("params must be a PhysicsParams instance or mapping")
    physics.validate()

    if initial_opinions is None:
        if p0 is None or n_agents is None:
            raise ValueError("p0 and n_agents are required when initial_opinions is absent")
        count = _positive_int(n_agents, "n_agents")
        initial = initial_opinions_from_p(
            float(p0), count, seed=_derive_seed(int(seed), "initial_opinions")
        )
    else:
        initial = np.asarray(initial_opinions, dtype=np.float64)
        if initial.ndim != 1 or len(initial) == 0 or not np.all(np.isfinite(initial)):
            raise ValueError("initial_opinions must be a non-empty finite one-dimensional array")
        count = len(initial) if n_agents is None else _positive_int(n_agents, "n_agents")
        if count != len(initial):
            raise ValueError("n_agents must match the initial_opinions length")
        initial = np.clip(initial, -1.0, 1.0)

    trajectory, _final = simulate_opinion_dynamics(
        sigma=physics.sigma,
        epsilon=physics.epsilon,
        lambda_social=physics.lambda_social,
        n_agents=count,
        n_steps=int(n_steps),
        initial_opinions=initial,
        seed=int(seed),
        eta=float(eta),
        interventions=interventions,
        attractor_strength=float(attractor_strength),
        attractor_position=float(attractor_position),
    )
    return np.asarray(trajectory, dtype=np.float64)


def _baseline_options(
    config: Mapping[str, Any] | None, window: int | None, season: int | None
) -> tuple[int, int]:
    validation = config.get("validation", config) if isinstance(config, Mapping) else {}
    baselines = validation.get("baselines", {}) if isinstance(validation, Mapping) else {}
    if not isinstance(baselines, Mapping):
        baselines = {}
    if window is None:
        window = baselines.get(
            "moving_average_window",
            validation.get("moving_average_window", baselines.get("window", 4)),
        )
    if season is None:
        season = baselines.get(
            "seasonal_period",
            validation.get("seasonal_period", baselines.get("season", 4)),
        )
    return _positive_int(window, "moving-average window"), _positive_int(season, "season")


def baseline_predictions(
    train: Any,
    horizon: int,
    config: Mapping[str, Any] | None = None,
    *,
    window: int | None = None,
    season: int | None = None,
) -> dict[str, np.ndarray]:
    """Return six training-only baselines, each with shape ``(horizon,)``."""
    values = np.asarray(train, dtype=np.float64)
    if values.ndim != 1 or len(values) == 0 or not np.all(np.isfinite(values)):
        raise ValueError("train must be a non-empty finite one-dimensional array")
    if isinstance(horizon, bool) or not isinstance(horizon, (int, np.integer)) or horizon < 0:
        raise ValueError("horizon must be a non-negative integer")
    steps = int(horizon)
    window, season = _baseline_options(config, window, season)

    persistence = np.full(steps, float(values[-1]), dtype=np.float64)
    train_mean = np.full(steps, float(np.mean(values)), dtype=np.float64)
    moving_average = np.full(
        steps, float(np.mean(values[-min(window, len(values)) :])), dtype=np.float64
    )

    if len(values) >= 2:
        x = np.arange(len(values), dtype=np.float64)
        design = np.column_stack([np.ones(len(values)), x])
        intercept, slope = np.linalg.lstsq(design, values, rcond=None)[0]
        future = np.arange(len(values), len(values) + steps, dtype=np.float64)
        linear = intercept + slope * future
    else:
        linear = persistence.copy()

    if len(values) >= 2:
        ar_design = np.column_stack([np.ones(len(values) - 1), values[:-1]])
        ar_intercept, ar_slope = np.linalg.lstsq(ar_design, values[1:], rcond=None)[0]
        mean_reverting = np.empty(steps, dtype=np.float64)
        state = float(values[-1])
        for index in range(steps):
            state = float(ar_intercept + ar_slope * state)
            mean_reverting[index] = state
    else:
        mean_reverting = persistence.copy()

    if len(values) <= season:
        seasonal_naive = persistence.copy()
    else:
        last_season = values[-season:]
        seasonal_naive = np.resize(last_season, steps).astype(np.float64, copy=True)

    return {
        "persistence": persistence,
        "mean_reverting": mean_reverting,
        "train_mean": train_mean,
        "linear": np.asarray(linear, dtype=np.float64),
        "moving_average": moving_average,
        "seasonal_naive": seasonal_naive,
    }


def _weighted_quantile(values: np.ndarray, weights: np.ndarray, quantiles: Any) -> np.ndarray:
    values = np.asarray(values, dtype=np.float64)
    weights = np.asarray(weights, dtype=np.float64)
    if values.ndim != 1 or weights.shape != values.shape:
        raise ValueError("values and weights must be one-dimensional with equal shape")
    if not np.all(np.isfinite(values)) or not np.all(np.isfinite(weights)):
        raise ValueError("values and weights must be finite")
    if np.any(weights < 0.0):
        raise ValueError("weights must be non-negative")

    # Zero-weight members are not part of the predictive distribution.  Leaving
    # them in place creates duplicate CDF positions and can make interpolation
    # return a value that has no posterior mass.
    positive = weights > 0.0
    if not np.any(positive):
        raise ValueError("ensemble weights must have positive sum")
    values = values[positive]
    weights = weights[positive]

    order = np.argsort(values, kind="stable")
    sorted_values = values[order]
    sorted_weights = weights[order]
    total = float(np.sum(sorted_weights))
    cumulative = (np.cumsum(sorted_weights) - 0.5 * sorted_weights) / total
    cumulative = np.clip(cumulative, 0.0, 1.0)

    # Very small positive weights can still produce repeated floating-point
    # CDF positions.  Keep the first representative of each position, except
    # at the upper endpoint where the maximum-value member must remain.
    if len(cumulative) > 1:
        _, keep = np.unique(cumulative, return_index=True)
        keep[-1] = len(cumulative) - 1
        cumulative = cumulative[keep]
        sorted_values = sorted_values[keep]
    return np.interp(np.asarray(quantiles, dtype=np.float64), cumulative, sorted_values)


def _candidate_particles(
    candidate: Mapping[str, Any],
    ensemble_size: int | None,
    seed: int,
) -> tuple[np.ndarray, np.ndarray]:
    if not isinstance(candidate, Mapping):
        raise ValueError("candidate must be a mapping")
    raw_samples = candidate.get("posterior_samples")
    samples: np.ndarray | None = None
    if raw_samples is not None:
        array = np.asarray(raw_samples, dtype=np.float64)
        if array.size:
            if array.ndim == 1 and len(array) == len(PARAM_NAMES):
                array = array.reshape(1, -1)
            if array.ndim != 2 or array.shape[1] != len(PARAM_NAMES):
                raise ValueError("posterior_samples must have shape (n, 3)")
            if not np.all(np.isfinite(array)):
                raise ValueError("posterior_samples must be finite")
            samples = array

    if samples is not None:
        raw_weights = candidate.get("weights", candidate.get("posterior_weights"))
        if raw_weights is None:
            weights = np.full(len(samples), 1.0 / len(samples), dtype=np.float64)
        else:
            weights = np.asarray(raw_weights, dtype=np.float64)
            if weights.shape != (len(samples),) or not np.all(np.isfinite(weights)):
                raise ValueError("weights must be finite and aligned with posterior_samples")
            if np.any(weights < 0.0) or float(np.sum(weights)) <= 0.0:
                raise ValueError("weights must be non-negative with positive sum")
            weights = weights / np.sum(weights)
        if ensemble_size is not None and len(samples) != ensemble_size:
            rng = np.random.default_rng(_derive_seed(seed, "posterior_resampling"))
            positions = (np.arange(ensemble_size, dtype=np.float64) + rng.random()) / ensemble_size
            indices = np.searchsorted(np.cumsum(weights), positions, side="right")
            indices = np.clip(indices, 0, len(samples) - 1)
            samples = samples[indices]
            weights = np.full(ensemble_size, 1.0 / ensemble_size, dtype=np.float64)
    else:
        params = candidate.get("params")
        if not isinstance(params, Mapping):
            raise ValueError("candidate requires params or non-empty posterior_samples")
        count = ensemble_size if ensemble_size is not None else 1
        samples = np.repeat(
            np.asarray([[float(params[name]) for name in PARAM_NAMES]], dtype=np.float64),
            count,
            axis=0,
        )
        weights = np.full(count, 1.0 / count, dtype=np.float64)

    for row in samples:
        PhysicsParams.from_dict(
            {name: float(row[index]) for index, name in enumerate(PARAM_NAMES)}
        ).validate()
    return samples, weights


def _mean_available(rows: Sequence[Mapping[str, Any]], key: str) -> float | None:
    values = [
        float(row[key])
        for row in rows
        if row.get(key) is not None and math.isfinite(float(row[key]))
    ]
    return float(np.mean(values)) if values else None


def _aggregate_point(
    rows: Sequence[Mapping[str, Any]], field: str
) -> dict[str, float | int | None]:
    metrics = [row[field] for row in rows if isinstance(row.get(field), Mapping)]
    result: dict[str, float | int | None] = {
        key: _mean_available(metrics, key)
        for key in ("mae", "rmse", "bias", "r2", "directional_accuracy", "mase")
    }
    result["n_cases"] = len(metrics)
    return result


def _empty_aggregate() -> dict[str, Any]:
    point = {key: None for key in ("mae", "rmse", "bias", "r2", "directional_accuracy", "mase")}
    process = {
        key: None
        for key in (
            "wasserstein",
            "symmetric_kl",
            "dtw_rmse",
            "direction_error",
            "distribution_wasserstein",
            "distribution_symmetric_kl",
        )
    }
    uncertainty = {key: None for key in ("coverage", "width", "ece", "interval_score", "crps")}
    return {
        "model": {**point, "n_cases": 0},
        "persistence": {**point, "n_cases": 0},
        "baselines": {name: {**point, "n_cases": 0} for name in _BASELINE_NAMES},
        "mae_ratio_vs_persistence": None,
        "directional_accuracy": None,
        "process": {**process, "n_cases": 0},
        "uncertainty": {**uncertainty, "n_intervals": 0},
        "ensemble": {**uncertainty, "n_intervals": 0},
        "paired_case_test": paired_case_permutation_test([]),
        "n_cases": 0,
        "n_blocked": 0,
        "day0_initialized": None,
        "leakage_detected": None,
    }


def _evaluate_supported_case(
    case: CaseSeries,
    particles: np.ndarray,
    weights: np.ndarray,
    *,
    horizons: Sequence[int],
    train_fraction: float,
    min_train: int,
    n_agents: int,
    eta: float,
    interval_confidence: float,
    config: Mapping[str, Any],
    seed: int,
) -> dict[str, Any]:
    train_indices, holdout_indices, split_index = temporal_split(
        case, train_fraction=train_fraction, min_train=min_train
    )
    train_values = np.asarray(case.values, dtype=np.float64)[train_indices]
    max_horizon = int(max(horizons))
    if len(holdout_indices) < max_horizon:
        raise ValueError(
            f"holdout has {len(holdout_indices)} observations but maximum horizon is {max_horizon}"
        )
    p0 = float(train_values[0])
    if not math.isfinite(p0) or not 0.0 <= p0 <= 1.0:
        raise ValueError("day-0 training polarization must lie in [0, 1]")
    origin = float(train_values[-1])
    simulation_steps = split_index + max_horizon - 1

    trajectories: list[np.ndarray] = []
    initial_opinions = case_initial_opinions(case.case_id, p0, n_agents=n_agents, seed=seed)
    for member, theta in enumerate(particles):
        params = {name: float(theta[index]) for index, name in enumerate(PARAM_NAMES)}
        member_seed = _derive_seed(seed, "forecast_noise", case.case_id, str(member))
        trajectory = simulate_observable(
            params,
            initial_opinions=initial_opinions,
            n_steps=simulation_steps,
            n_agents=n_agents,
            seed=member_seed,
            eta=eta,
        )
        if len(trajectory) != simulation_steps + 1:
            raise ValueError("simulator returned an unexpected trajectory length")
        if not np.isclose(float(trajectory[0]), p0, rtol=0.0, atol=1e-12):
            raise ValueError("simulation did not preserve the exact day-0 observable")
        trajectories.append(trajectory)
    ensemble = np.vstack(trajectories)
    validation_config = config.get("validation", {})
    if not isinstance(validation_config, Mapping):
        raise ValueError("config.validation must be a mapping")
    ensemble_strategy = (
        str(validation_config.get("ensemble_strategy", "posterior_mean")).strip().lower()
    )
    if ensemble_strategy not in {"posterior_mean", "posterior_median"}:
        raise ValueError(
            "validation.ensemble_strategy must be 'posterior_mean' or 'posterior_median'"
        )
    persistence_blend = float(validation_config.get("persistence_blend", 1.0))
    if not math.isfinite(persistence_blend) or not 0.0 <= persistence_blend <= 1.0:
        raise ValueError("validation.persistence_blend must lie in [0, 1]")
    if persistence_blend < 1.0:
        ensemble[:, split_index:] = (
            persistence_blend * ensemble[:, split_index:] + (1.0 - persistence_blend) * origin
        )
    if ensemble_strategy == "posterior_median":
        model_trajectory = np.asarray(
            [
                _weighted_quantile(ensemble[:, step], weights, 0.5)
                for step in range(ensemble.shape[1])
            ],
            dtype=np.float64,
        )
    else:
        model_trajectory = np.average(ensemble, axis=0, weights=weights)
    target_indices = split_index + np.asarray(horizons, dtype=int) - 1
    alpha = (1.0 - interval_confidence) / 2.0
    interval_calibration = validation_config.get("interval_calibration", {})
    if not isinstance(interval_calibration, Mapping):
        raise ValueError("validation.interval_calibration must be a mapping")
    interval_method = str(interval_calibration.get("method", "raw")).strip().lower()
    if interval_method == "conformal":
        lower_offset = float(interval_calibration["lower_offset"])
        upper_offset = float(interval_calibration["upper_offset"])
        if not math.isfinite(lower_offset) or not math.isfinite(upper_offset):
            raise ValueError("conformal interval offsets must be finite")
        if lower_offset > upper_offset:
            raise ValueError("conformal lower_offset must not exceed upper_offset")
        lower_full = model_trajectory[target_indices] + lower_offset
        upper_full = model_trajectory[target_indices] + upper_offset
    elif interval_method == "raw":
        lower_full = np.asarray(
            [_weighted_quantile(ensemble[:, step], weights, alpha) for step in target_indices]
        )
        upper_full = np.asarray(
            [_weighted_quantile(ensemble[:, step], weights, 1.0 - alpha) for step in target_indices]
        )
    else:
        raise ValueError("validation.interval_calibration.method must be 'raw' or 'conformal'")

    baselines = baseline_predictions(train_values, max_horizon, config)
    # Holdout values are first read only after every prediction and interval
    # has been produced from training/day-0 inputs.
    holdout_values = np.asarray(case.values, dtype=np.float64)[holdout_indices]
    train_scale = float(np.mean(np.abs(np.diff(train_values)))) if len(train_values) >= 2 else None
    horizon_rows: dict[str, Any] = {}
    horizon_actual: list[float] = []
    horizon_predicted: list[float] = []
    horizon_intervals: list[list[float]] = []
    horizon_samples: list[np.ndarray] = []
    selected_indices = np.asarray(horizons, dtype=int) - 1

    for horizon_index, horizon in enumerate(horizons):
        step = int(horizon)
        trajectory_index = split_index + step - 1
        actual = float(holdout_values[step - 1])
        prediction = float(model_trajectory[trajectory_index])
        interval = [float(lower_full[horizon_index]), float(upper_full[horizon_index])]
        member_values = ensemble[:, trajectory_index]
        horizon_actual.append(actual)
        horizon_predicted.append(prediction)
        horizon_intervals.append(interval)
        horizon_samples.append(member_values.copy())
        baseline_rows = {
            name: point_metrics(
                [actual],
                [float(values[step - 1])],
                mase_scale=train_scale,
                reference=origin,
            )
            for name, values in baselines.items()
        }
        horizon_rows[str(step)] = {
            "observed": actual,
            "model": point_metrics(
                [actual], [prediction], mase_scale=train_scale, reference=origin
            ),
            "baselines": baseline_rows,
            "ensemble": interval_metrics(
                [actual],
                [interval[0]],
                [interval[1]],
                samples=member_values,
                confidence=interval_confidence,
            ),
        }

    actual_vector = np.asarray(horizon_actual, dtype=np.float64)
    predicted_vector = np.asarray(horizon_predicted, dtype=np.float64)
    point = point_metrics(
        actual_vector,
        predicted_vector,
        mase_scale=train_scale,
        reference=origin,
    )
    baseline_point = {
        name: point_metrics(
            actual_vector,
            values[np.asarray(horizons, dtype=int) - 1],
            mase_scale=train_scale,
            reference=origin,
        )
        for name, values in baselines.items()
    }
    process = process_metrics(
        holdout_values[:max_horizon],
        model_trajectory[split_index : split_index + max_horizon],
    )
    subgroups = subgroup_metrics(
        case.extra,
        actual_vector,
        predicted_vector,
        indices=holdout_indices[selected_indices],
    )

    return {
        "case_id": case.case_id,
        "status": "ok",
        "split_index": int(split_index),
        "n_train": int(len(train_values)),
        "n_holdout": int(len(holdout_values)),
        "day0_p0": p0,
        "forecast_origin": origin,
        "target_variable": case.target_variable,
        "target_units": case.target_units,
        "observation_operator": case.observation_operator,
        "horizons": horizon_rows,
        "model": point,
        "baselines": baseline_point,
        "process": process,
        "subgroups": subgroups,
        "predictions": [float(value) for value in predicted_vector],
        "intervals": horizon_intervals,
        "observed": [float(value) for value in actual_vector],
        "dates": [str(case.dates[index]) for index in holdout_indices[selected_indices]],
        "model_trajectory": [float(value) for value in model_trajectory],
        "ensemble_trajectories": ensemble.tolist(),
        "ensemble_weights": [float(value) for value in weights],
        "baseline_predictions": {name: values.tolist() for name, values in baselines.items()},
        "ensemble_strategy": ensemble_strategy,
        "ensemble_sampling": str(validation_config.get("ensemble_sampling", "systematic")),
        "persistence_blend": persistence_blend,
        "interval_calibration": {
            "method": interval_method,
            "lower_offset": float(interval_calibration.get("lower_offset", 0.0)),
            "upper_offset": float(interval_calibration.get("upper_offset", 0.0)),
        },
        "day0_initialized": True,
        "leakage_detected": False,
        "_interval_samples": horizon_samples,
        "_interval_actual": actual_vector,
        "_interval_lower": np.asarray([row[0] for row in horizon_intervals], dtype=np.float64),
        "_interval_upper": np.asarray([row[1] for row in horizon_intervals], dtype=np.float64),
    }


def evaluate_temporal_holdout(
    cases: Sequence[CaseSeries] | CaseSeries,
    candidate: Mapping[str, Any],
    config: Mapping[str, Any],
    seed: int,
) -> dict[str, Any]:
    """Run blind chronological holdout forecasting and aggregate evidence.

    Only ``case.values[train_indices]`` reaches baseline fitting.  Simulation
    receives the shared day-0 latent state and runs through
    ``split_index + max(horizons) - 1``; holdout values are accessed only after
    predictions and intervals have been built. Unsupported operators and
    incomplete evidence appear in ``blocked`` and are excluded from every
    aggregate.
    """
    case_list = [cases] if isinstance(cases, CaseSeries) else list(cases)
    if isinstance(seed, bool) or not isinstance(seed, (int, np.integer)):
        raise ValueError("seed must be an integer")
    seed = int(seed)
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")

    blocked: list[dict[str, str]] = []
    supported: list[CaseSeries] = []
    for case in case_list:
        if not operator_supported(case):
            blocked.append(
                {
                    "case_id": case.case_id,
                    "reason": f"unsupported observation operator: {case.observation_operator}",
                }
            )
        else:
            supported.append(case)

    aggregate = _empty_aggregate()
    result: dict[str, Any] = {
        "cases": [],
        "aggregate": aggregate,
        "blocked": blocked,
        "status": "blocked" if not supported else "ok",
        "day0_initialized": None,
        "leakage_detected": None,
    }
    if not supported:
        aggregate["n_blocked"] = len(blocked)
        return result

    try:
        dataset = config.get("dataset", {})
        validation = config.get("validation", {})
        calibration = config.get("calibration", {})
        if not isinstance(dataset, Mapping) or not isinstance(validation, Mapping):
            raise ValueError("config.dataset and config.validation must be mappings")
        if not isinstance(calibration, Mapping):
            calibration = {}
        train_fraction = float(dataset.get("train_fraction", 0.7))
        min_train = int(dataset.get("min_train", 4))
        if not math.isfinite(train_fraction) or not 0.0 < train_fraction < 1.0:
            raise ValueError("dataset.train_fraction must lie strictly between zero and one")
        if min_train < 1:
            raise ValueError("dataset.min_train must be at least one")
        raw_horizons = validation.get("horizons", [1])
        if not isinstance(raw_horizons, (list, tuple)) or not raw_horizons:
            raise ValueError("validation.horizons must be a non-empty sequence")
        horizons = sorted({_positive_int(value, "horizon") for value in raw_horizons})
        n_agents = _positive_int(
            validation.get("n_agents", calibration.get("n_agents", 40)), "n_agents"
        )
        eta = float(validation.get("eta", calibration.get("eta", 0.1)))
        if not math.isfinite(eta) or eta <= 0.0:
            raise ValueError("simulation eta must be positive and finite")
        interval_confidence = float(
            validation.get("interval_confidence", validation.get("coverage", 0.9))
        )
        if not math.isfinite(interval_confidence) or not 0.0 < interval_confidence < 1.0:
            raise ValueError("interval confidence must lie strictly between zero and one")
        raw_ensemble_size = validation.get("ensemble_size")
        ensemble_size = (
            _positive_int(raw_ensemble_size, "ensemble_size")
            if raw_ensemble_size is not None
            else None
        )
        ensemble_sampling = str(validation.get("ensemble_sampling", "systematic")).strip().lower()
        if ensemble_sampling not in {"systematic", "weighted"}:
            raise ValueError("validation.ensemble_sampling must be 'systematic' or 'weighted'")
        if ensemble_sampling == "weighted":
            ensemble_size = None
        particles, weights = _candidate_particles(candidate, ensemble_size, seed)
    except (KeyError, TypeError, ValueError) as exc:
        for case in supported:
            blocked.append({"case_id": case.case_id, "reason": str(exc)})
        aggregate["n_blocked"] = len(blocked)
        result["status"] = "blocked"
        return result

    group_keys = {
        (case.target_variable, case.target_units, "".join(case.observation_operator.split()))
        for case in supported
    }
    if len(group_keys) > 1:
        reason = "cases do not share one target variable, units, and observation operator"
        for case in supported:
            blocked.append({"case_id": case.case_id, "reason": reason})
        aggregate["n_blocked"] = len(blocked)
        result["status"] = "blocked"
        return result

    scored: list[dict[str, Any]] = []
    for case in supported:
        try:
            row = _evaluate_supported_case(
                case,
                particles,
                weights,
                horizons=horizons,
                train_fraction=train_fraction,
                min_train=min_train,
                n_agents=n_agents,
                eta=eta,
                interval_confidence=interval_confidence,
                config=config,
                seed=seed,
            )
        except (KeyError, TypeError, ValueError, RuntimeError, np.linalg.LinAlgError) as exc:
            blocked.append({"case_id": case.case_id, "reason": str(exc)})
            continue
        scored.append(row)
        public_row = {key: value for key, value in row.items() if not key.startswith("_")}
        result["cases"].append(public_row)

    if scored:
        aggregate["model"] = _aggregate_point(scored, "model")
        # ``baselines`` is a mapping at case level, so aggregate persistence
        # and each named baseline explicitly.
        persistence_rows = [row["baselines"]["persistence"] for row in scored]
        aggregate["persistence"] = _aggregate_point(
            [{"persistence": value} for value in persistence_rows], "persistence"
        )
        aggregate["baselines"] = {
            name: _aggregate_point(
                [{"metrics": row["baselines"][name]} for row in scored], "metrics"
            )
            for name in _BASELINE_NAMES
        }
        model_mae = aggregate["model"]["mae"]
        persistence_mae = aggregate["persistence"]["mae"]
        aggregate["mae_ratio_vs_persistence"] = (
            float(model_mae / persistence_mae)
            if model_mae is not None and persistence_mae is not None and persistence_mae > 0.0
            else None
        )
        aggregate["directional_accuracy"] = aggregate["model"]["directional_accuracy"]
        process_rows = [row["process"] for row in scored]
        aggregate["process"] = {
            key: _mean_available(process_rows, key)
            for key in (
                "wasserstein",
                "symmetric_kl",
                "dtw_rmse",
                "direction_error",
                "distribution_wasserstein",
                "distribution_symmetric_kl",
            )
        }
        aggregate["process"]["n_cases"] = len(process_rows)
        actual_all = np.concatenate([row["_interval_actual"] for row in scored])
        lower_all = np.concatenate([row["_interval_lower"] for row in scored])
        upper_all = np.concatenate([row["_interval_upper"] for row in scored])
        sample_rows = [samples for row in scored for samples in row["_interval_samples"]]
        uncertainty = interval_metrics(
            actual_all,
            lower_all,
            upper_all,
            samples=sample_rows,
            confidence=interval_confidence,
        )
        uncertainty["n_intervals"] = int(len(actual_all))
        aggregate["uncertainty"] = uncertainty
        aggregate["ensemble"] = dict(uncertainty)
        aggregate["paired_case_test"] = paired_case_permutation_test(
            [row["model"]["mae"] for row in scored],
            [row["baselines"]["persistence"]["mae"] for row in scored],
            seed=seed,
        )
        aggregate["n_cases"] = len(scored)
        aggregate["day0_initialized"] = True
        aggregate["leakage_detected"] = False
        result["day0_initialized"] = True
        result["leakage_detected"] = False
        result["status"] = "partial" if blocked else "ok"
    else:
        result["status"] = "blocked"
    aggregate["n_blocked"] = len(blocked)
    return result


__all__ = [
    "baseline_predictions",
    "case_initial_opinions",
    "case_simulation_seed",
    "evaluate_temporal_holdout",
    "initial_opinions_from_p",
    "simulate_observable",
]

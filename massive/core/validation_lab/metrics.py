"""Leakage-safe statistical metrics for MASSIVE validation.

All public metric functions return ``None`` for quantities that cannot be
estimated from the supplied evidence.  In particular, empty inputs and
one-point forecasts never produce perfect scores.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import numpy as np
from scipy.stats import wasserstein_distance

_POINT_KEYS = ("mae", "rmse", "bias", "r2", "directional_accuracy", "mase")
_PROCESS_KEYS = (
    "wasserstein",
    "symmetric_kl",
    "dtw_rmse",
    "direction_error",
    "distribution_wasserstein",
    "distribution_symmetric_kl",
)
_INTERVAL_KEYS = ("coverage", "width", "ece", "interval_score", "crps")


def _vector(values: Any, name: str) -> np.ndarray:
    """Return a finite-or-nonfinite one-dimensional float array."""
    try:
        array = np.asarray(values, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if array.ndim == 0:
        return array.reshape(1)
    if array.ndim != 1:
        raise ValueError(f"{name} must be one-dimensional")
    return array


def _paired(actual: Any, predicted: Any) -> tuple[np.ndarray, np.ndarray]:
    observed = _vector(actual, "actual")
    forecast = _vector(predicted, "predicted")
    if observed.shape != forecast.shape:
        raise ValueError("actual and predicted must have the same shape")
    valid = np.isfinite(observed) & np.isfinite(forecast)
    return observed[valid], forecast[valid]


def _undefined(keys: Sequence[str]) -> dict[str, float | None]:
    return {key: None for key in keys}


def effective_sample_size(weights: Any) -> float:
    """Return Kish's effective sample size for non-negative importance weights."""
    vector = _vector(weights, "weights")
    if not np.all(np.isfinite(vector)) or np.any(vector < 0.0):
        raise ValueError("weights must be finite and non-negative")
    total = float(np.sum(vector))
    if total <= 0.0:
        raise ValueError("weights must have positive total mass")
    normalized = vector / total
    return float(1.0 / np.sum(np.square(normalized)))


def directional_accuracy(
    actual: Any,
    predicted: Any,
    reference: Any | None = None,
) -> float | None:
    """Return sign agreement for changes, with two zero changes correct.

    If ``reference`` is supplied, both series are compared with that common
    forecast origin.  This is useful for multi-horizon forecasts issued from
    one split.  Without it, first differences within each series are used.
    """
    observed = _vector(actual, "actual")
    forecast = _vector(predicted, "predicted")
    if observed.shape != forecast.shape:
        raise ValueError("actual and predicted must have the same shape")
    valid = np.isfinite(observed) & np.isfinite(forecast)
    if reference is None:
        if len(observed) < 2:
            return None
        observed_change = np.diff(observed)
        forecast_change = np.diff(forecast)
        change_valid = (
            valid[:-1] & valid[1:] & np.isfinite(observed_change) & np.isfinite(forecast_change)
        )
        observed_change = observed_change[change_valid]
        forecast_change = forecast_change[change_valid]
        if len(observed_change) == 0:
            return None
    else:
        origin = _vector(reference, "reference")
        if origin.size == 1:
            origin = np.full(observed.shape, float(origin[0]))
        elif origin.shape != observed.shape:
            raise ValueError("reference must be scalar or aligned with the forecasts")
        valid &= np.isfinite(origin)
        observed = observed[valid]
        forecast = forecast[valid]
        origin = origin[valid]
        if len(observed) == 0:
            return None
        observed_change = observed - origin
        forecast_change = forecast - origin
    return float(np.mean(np.sign(observed_change) == np.sign(forecast_change)))


def point_metrics(
    actual: Any,
    predicted: Any,
    mase_scale: Any | None = None,
    reference: Any | None = None,
) -> dict[str, float | None]:
    """Compute point-forecast metrics, returning ``None`` when undefined.

    ``mase_scale`` is the mean absolute first difference of a training
    series.  When omitted, the actual series supplies a naive scale if it
    has at least two nonconstant observations.
    """
    raw_actual = _vector(actual, "actual")
    raw_predicted = _vector(predicted, "predicted")
    observed, forecast = _paired(raw_actual, raw_predicted)
    if len(observed) == 0:
        return _undefined(_POINT_KEYS)

    error = forecast - observed
    mae = float(np.mean(np.abs(error)))
    rmse = float(np.sqrt(np.mean(error**2)))
    bias = float(np.mean(error))

    r2: float | None = None
    if len(observed) >= 2:
        total = float(np.sum((observed - np.mean(observed)) ** 2))
        if total > np.finfo(np.float64).eps:
            r2 = float(1.0 - np.sum(error**2) / total)

    if mase_scale is None:
        scale = float(np.mean(np.abs(np.diff(observed)))) if len(observed) >= 2 else None
    else:
        scale_array = _vector(mase_scale, "mase_scale")
        finite = scale_array[np.isfinite(scale_array)]
        scale = float(np.mean(finite)) if len(finite) else None
    mase = mae / scale if scale is not None and math.isfinite(scale) and scale > 0.0 else None

    if reference is None:
        direction = directional_accuracy(observed, forecast)
    else:
        origin = _vector(reference, "reference")
        if origin.size == 1:
            direction = directional_accuracy(observed, forecast, origin)
        else:
            if origin.shape != raw_actual.shape:
                raise ValueError("reference must be scalar or aligned with the forecasts")
            valid = np.isfinite(raw_actual) & np.isfinite(raw_predicted) & np.isfinite(origin)
            direction = directional_accuracy(raw_actual[valid], raw_predicted[valid], origin[valid])

    return {
        "mae": mae,
        "rmse": rmse,
        "bias": bias,
        "r2": r2,
        "directional_accuracy": direction,
        "mase": mase,
    }


def _clean_vector(values: Any, name: str) -> np.ndarray:
    array = _vector(values, name)
    return array[np.isfinite(array)]


def wasserstein_distance_1d(actual: Any, predicted: Any) -> float | None:
    """Return the one-dimensional Wasserstein-1 distance, or ``None``."""
    observed = _clean_vector(actual, "actual")
    forecast = _clean_vector(predicted, "predicted")
    if len(observed) == 0 or len(forecast) == 0:
        return None
    return float(wasserstein_distance(observed, forecast))


def symmetric_kl(
    actual: Any,
    predicted: Any,
    small_sample_threshold: int = 50,
    histogram_bins: int = 20,
) -> float | None:
    """Return symmetric KL using Gaussian-small or histogram-large estimates.

    The Gaussian estimate is used when either sample has fewer than
    ``small_sample_threshold`` observations.  Histogram estimates share
    common edges and additive smoothing.  Identical degenerate samples have
    zero divergence; a degenerate/nondegenerate comparison is undefined and
    returns ``None`` rather than an infinite JSON value.
    """
    observed = _clean_vector(actual, "actual")
    forecast = _clean_vector(predicted, "predicted")
    if len(observed) == 0 or len(forecast) == 0:
        return None
    if small_sample_threshold < 2 or histogram_bins < 1:
        raise ValueError("small_sample_threshold must be >= 2 and histogram_bins >= 1")
    if np.array_equal(observed, forecast):
        return 0.0

    if len(observed) < small_sample_threshold or len(forecast) < small_sample_threshold:
        mean_a = float(np.mean(observed))
        mean_b = float(np.mean(forecast))
        var_a = float(np.var(observed))
        var_b = float(np.var(forecast))
        if var_a <= np.finfo(np.float64).eps or var_b <= np.finfo(np.float64).eps:
            return None
        kl_ab = (
            math.log(math.sqrt(var_b) / math.sqrt(var_a))
            + (var_a + (mean_a - mean_b) ** 2) / (2.0 * var_b)
            - 0.5
        )
        kl_ba = (
            math.log(math.sqrt(var_a) / math.sqrt(var_b))
            + (var_b + (mean_a - mean_b) ** 2) / (2.0 * var_a)
            - 0.5
        )
        return float(max(0.0, kl_ab + kl_ba))

    low = float(min(np.min(observed), np.min(forecast)))
    high = float(max(np.max(observed), np.max(forecast)))
    if high - low <= np.finfo(np.float64).eps:
        return 0.0
    edges = np.linspace(low, high, histogram_bins + 1)
    p = np.histogram(observed, bins=edges)[0].astype(np.float64) + 1e-12
    q = np.histogram(forecast, bins=edges)[0].astype(np.float64) + 1e-12
    p /= np.sum(p)
    q /= np.sum(q)
    return float(max(0.0, np.sum(p * np.log(p / q)) + np.sum(q * np.log(q / p))))


def _resample_trajectory(values: np.ndarray, length: int) -> np.ndarray:
    if len(values) == length:
        return values
    if len(values) == 1:
        return np.full(length, float(values[0]))
    source = np.linspace(0.0, 1.0, len(values))
    target = np.linspace(0.0, 1.0, length)
    return np.interp(target, source, values)


def dtw_rmse(actual: Any, predicted: Any) -> float | None:
    """Return RMSE along the unconstrained minimum-cost DTW path."""
    observed = _clean_vector(actual, "actual")
    forecast = _clean_vector(predicted, "predicted")
    if len(observed) == 0 or len(forecast) == 0:
        return None
    n, m = len(observed), len(forecast)
    cost = np.full((n + 1, m + 1), np.inf, dtype=np.float64)
    cost[0, 0] = 0.0
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            local = (observed[i - 1] - forecast[j - 1]) ** 2
            cost[i, j] = local + min(cost[i - 1, j], cost[i, j - 1], cost[i - 1, j - 1])
    path: list[tuple[int, int]] = []
    i, j = n, m
    while i > 0 or j > 0:
        path.append((i, j))
        if i == 0:
            j -= 1
        elif j == 0:
            i -= 1
        else:
            candidates = (cost[i - 1, j], cost[i, j - 1], cost[i - 1, j - 1])
            move = int(np.argmin(candidates))
            if move == 0:
                i -= 1
            elif move == 1:
                j -= 1
            else:
                i -= 1
                j -= 1
    squared = [(observed[i - 1] - forecast[j - 1]) ** 2 for i, j in path if i > 0 and j > 0]
    return float(np.sqrt(np.mean(squared))) if squared else None


def direction_error(actual: Any, predicted: Any) -> float | None:
    """Return fraction of sign-disagreeing changes; two zero changes match."""
    observed = _clean_vector(actual, "actual")
    forecast = _clean_vector(predicted, "predicted")
    if len(observed) < 2 or len(forecast) < 2:
        return None
    forecast = _resample_trajectory(forecast, len(observed))
    return float(np.mean(np.sign(np.diff(observed)) != np.sign(np.diff(forecast))))


def process_metrics(
    observed_trajectory: Any,
    predicted_trajectory: Any,
    observed_samples: Any | None = None,
    predicted_samples: Any | None = None,
    *,
    sim_samples: Any | None = None,
    obs_samples: Any | None = None,
    small_sample_threshold: int = 50,
    histogram_bins: int = 20,
) -> dict[str, float | str | None]:
    """Compute trajectory and optional genuine-distribution process metrics."""
    if predicted_samples is None and sim_samples is not None:
        predicted_samples = sim_samples
    if observed_samples is None and obs_samples is not None:
        observed_samples = obs_samples

    observed = _clean_vector(observed_trajectory, "observed_trajectory")
    predicted = _clean_vector(predicted_trajectory, "predicted_trajectory")
    result: dict[str, float | str | None] = {
        "wasserstein": wasserstein_distance_1d(observed, predicted),
        "symmetric_kl": symmetric_kl(
            observed,
            predicted,
            small_sample_threshold=small_sample_threshold,
            histogram_bins=histogram_bins,
        ),
        "dtw_rmse": dtw_rmse(observed, predicted),
        "direction_error": direction_error(observed, predicted),
        "distribution_wasserstein": None,
        "distribution_symmetric_kl": None,
    }
    result["kl_divergence"] = result["symmetric_kl"]
    if len(observed) and len(predicted):
        result["kl_estimator"] = (
            "gaussian"
            if min(len(observed), len(predicted)) < small_sample_threshold
            else "histogram"
        )
    else:
        result["kl_estimator"] = None

    if observed_samples is not None and predicted_samples is not None:
        sample_observed = _clean_vector(observed_samples, "observed_samples")
        sample_predicted = _clean_vector(predicted_samples, "predicted_samples")
        result["distribution_wasserstein"] = wasserstein_distance_1d(
            sample_observed, sample_predicted
        )
        result["distribution_symmetric_kl"] = symmetric_kl(
            sample_observed,
            sample_predicted,
            small_sample_threshold=small_sample_threshold,
            histogram_bins=histogram_bins,
        )
        result["distribution_kl_estimator"] = (
            "gaussian"
            if min(len(sample_observed), len(sample_predicted)) < small_sample_threshold
            else "histogram" if len(sample_observed) and len(sample_predicted) else None
        )
    else:
        result["distribution_kl_estimator"] = None
    return result


def _sample_matrix(samples: Any, n_observations: int) -> np.ndarray:
    """Normalize per-observation samples to a rectangular NaN-padded matrix."""
    if isinstance(samples, np.ndarray):
        array = samples
    else:
        try:
            array = np.asarray(samples, dtype=np.float64)
        except (TypeError, ValueError) as exc:
            rows = [_vector(row, "samples") for row in samples]
            if len(rows) != n_observations:
                raise ValueError("samples must provide one row per observation") from exc
            width = max((len(row) for row in rows), default=0)
            matrix = np.full((n_observations, width), np.nan, dtype=np.float64)
            for index, row in enumerate(rows):
                matrix[index, : len(row)] = row
            return matrix
    if array.ndim == 1:
        if n_observations == 1:
            return array.reshape(1, -1)
        if len(array) == n_observations:
            return array.reshape(-1, 1)
        raise ValueError("samples must provide one row per observation")
    if array.ndim != 2:
        raise ValueError("samples must be one- or two-dimensional")
    if array.shape[0] == n_observations:
        return array
    if array.shape[1] == n_observations:
        return array.T
    raise ValueError("samples must provide one row per observation")


def empirical_crps(actual: Any, samples: Any) -> float | None:
    """Return the mean empirical CRPS over per-observation sample rows."""
    if samples is None:
        return None
    try:
        if np.asarray(samples).size == 0:
            return None
    except (TypeError, ValueError):
        pass
    observed = _vector(actual, "actual")
    matrix = _sample_matrix(samples, len(observed))
    scores: list[float] = []
    for value, row in zip(observed, matrix, strict=True):
        if not math.isfinite(float(value)):
            continue
        draw = np.sort(row[np.isfinite(row)])
        if len(draw) == 0:
            continue
        first = float(np.mean(np.abs(draw - value)))
        if len(draw) > 1:
            ranks = 2.0 * np.arange(1, len(draw) + 1) - len(draw) - 1.0
            second = float(np.sum(ranks * draw) / (len(draw) ** 2))
        else:
            second = 0.0
        scores.append(first - second)
    return float(np.mean(scores)) if scores else None


def interval_metrics(
    actual: Any,
    lower: Any,
    upper: Any,
    samples: Any | None = None,
    confidence: Any = 0.9,
    *,
    nominal_coverage: Any | None = None,
) -> dict[str, float | None]:
    """Compute coverage, width, 10-bin ECE, interval score, and optional CRPS.

    ECE bins the declared interval confidence into ten fixed bins and
    compares mean empirical coverage with mean declared confidence.  A scalar
    confidence therefore yields ``abs(coverage - confidence)`` while still
    using the same ten-bin implementation for varying confidence levels.
    """
    observed = _vector(actual, "actual")
    low = _vector(lower, "lower")
    high = _vector(upper, "upper")
    if observed.shape != low.shape or observed.shape != high.shape:
        raise ValueError("actual, lower, and upper must have the same shape")
    valid = np.isfinite(observed) & np.isfinite(low) & np.isfinite(high)
    if not np.any(valid):
        return _undefined(_INTERVAL_KEYS)
    if np.any(low[valid] > high[valid]):
        raise ValueError("lower interval bounds must not exceed upper bounds")

    if nominal_coverage is not None:
        if confidence != 0.9:
            raise ValueError("specify only one of confidence and nominal_coverage")
        confidence = nominal_coverage
    declared = _vector(confidence, "confidence")
    if declared.size == 1:
        declared = np.full(len(observed), float(declared[0]))
    elif declared.shape != observed.shape:
        raise ValueError("confidence must be scalar or aligned with actual")
    if np.any(~np.isfinite(declared)) or np.any(declared <= 0.0) or np.any(declared >= 1.0):
        raise ValueError("confidence must lie strictly between zero and one")
    observed, low, high = observed[valid], low[valid], high[valid]
    declared = declared[valid]
    if len(observed) == 0:
        return _undefined(_INTERVAL_KEYS)

    covered = (observed >= low) & (observed <= high)
    width = high - low
    alpha = 1.0 - declared
    penalty = np.where(observed < low, (2.0 / alpha) * (low - observed), 0.0) + np.where(
        observed > high, (2.0 / alpha) * (observed - high), 0.0
    )

    ece = 0.0
    bin_indices = np.minimum((declared * 10.0).astype(int), 9)
    for bin_index in range(10):
        mask = bin_indices == bin_index
        if np.any(mask):
            ece += float(np.mean(mask)) * abs(
                float(np.mean(covered[mask])) - float(np.mean(declared[mask]))
            )

    return {
        "coverage": float(np.mean(covered)),
        "width": float(np.mean(width)),
        "ece": float(ece),
        "interval_score": float(np.mean(width + penalty)),
        "crps": empirical_crps(observed, samples) if samples is not None else None,
    }


def _subgroup_columns(extra: Mapping[str, Any]) -> list[str]:
    return sorted(
        str(name)
        for name in extra
        if str(name).startswith("P_group_") or str(name).startswith("subgroup_")
    )


def subgroup_metrics(
    extra_or_case: Any,
    actual: Any | None = None,
    predicted: Any | None = None,
    *,
    indices: Sequence[int] | np.ndarray | None = None,
) -> dict[str, Any]:
    """Evaluate ``P_group_*`` targets or ``subgroup_*`` strata.

    ``P_group_*`` numeric columns are treated as observed subgroup targets
    and compared with the supplied overall prediction.  ``subgroup_*``
    columns may instead contain categorical labels, in which case the overall
    actual/predicted pair is stratified.  Missing evidence is reported as
    ``not_available`` rather than as a perfect subgroup score.
    """
    if hasattr(extra_or_case, "extra"):
        extra = extra_or_case.extra
    elif isinstance(extra_or_case, Mapping):
        extra = extra_or_case
    else:
        raise ValueError("extra_or_case must be a case or an extra-column mapping")
    if actual is None or predicted is None:
        raise ValueError("actual and predicted are required")
    observed = _vector(actual, "actual")
    forecast = _vector(predicted, "predicted")
    if observed.shape != forecast.shape:
        raise ValueError("actual and predicted must have the same shape")

    columns = _subgroup_columns(extra)
    if not columns:
        return {
            "status": "not_available",
            "reason": "no P_group_ or subgroup extra columns",
            "groups": {},
        }

    groups: dict[str, Any] = {}
    for name in columns:
        raw = np.asarray(extra[name])
        if indices is not None:
            raw = raw[np.asarray(indices, dtype=int)]
        if raw.ndim != 1 or len(raw) != len(observed):
            groups[name] = {
                "status": "not_available",
                "reason": "subgroup column is not aligned with predictions",
            }
            continue

        if name.startswith("P_group_"):
            try:
                group_actual = np.asarray(raw, dtype=np.float64)
            except (TypeError, ValueError):
                groups[name] = {
                    "status": "not_available",
                    "reason": "subgroup target is not numeric",
                }
                continue
            valid = np.isfinite(group_actual) & np.isfinite(observed) & np.isfinite(forecast)
            if not np.any(valid):
                groups[name] = {
                    "status": "not_available",
                    "reason": "no finite subgroup observations",
                }
                continue
            groups[name] = {
                "status": "ok",
                "kind": "observed_subgroup_target",
                "n": int(np.sum(valid)),
                **point_metrics(group_actual[valid], forecast[valid]),
            }
            continue

        labels = np.asarray([str(value) for value in raw], dtype=str)
        strata: dict[str, Any] = {}
        for label in sorted(set(labels.tolist())):
            mask = (labels == label) & np.isfinite(observed) & np.isfinite(forecast)
            if not np.any(mask):
                continue
            strata[label] = {
                "status": "ok",
                "n": int(np.sum(mask)),
                **point_metrics(observed[mask], forecast[mask]),
            }
        if strata:
            groups[name] = {"status": "ok", "kind": "categorical_strata", "groups": strata}
        else:
            groups[name] = {
                "status": "not_available",
                "reason": "no finite labeled subgroup observations",
            }

    available = [group for group in groups.values() if group.get("status") == "ok"]
    if not available:
        return {
            "status": "not_available",
            "reason": "subgroup columns contain no aligned finite evidence",
            "groups": groups,
        }
    return {"status": "ok", "groups": groups}


def paired_case_permutation_test(
    model_scores: Any,
    baseline_scores: Any | None = None,
    *,
    n_resamples: int = 10000,
    seed: int = 0,
) -> dict[str, Any]:
    """Two-sided paired sign-flip test on case-level score differences.

    Up to twenty cases uses the complete exact permutation distribution.
    Larger inputs use a reproducible Monte Carlo sign-flip approximation.
    """
    differences = _vector(model_scores, "model_scores")
    if baseline_scores is not None:
        baseline = _vector(baseline_scores, "baseline_scores")
        if differences.shape != baseline.shape:
            raise ValueError("model_scores and baseline_scores must have the same shape")
        differences = differences - baseline
    differences = differences[np.isfinite(differences)]
    n_cases = len(differences)
    if n_cases == 0:
        return {
            "status": "not_available",
            "p_value": None,
            "p": None,
            "statistic": None,
            "observed_statistic": None,
            "n_cases": 0,
            "method": None,
            "n_permutations": 0,
        }

    observed = float(np.mean(differences))
    tolerance = max(1e-12, abs(observed) * 1e-12)
    if n_cases <= 20:
        total = 1 << n_cases
        extreme = 0
        bit_positions = np.arange(n_cases, dtype=np.uint64)
        chunk_size = 65536
        for start in range(0, total, chunk_size):
            numbers = np.arange(start, min(start + chunk_size, total), dtype=np.uint64)
            signs = 1.0 - 2.0 * ((numbers[:, None] >> bit_positions) & 1).astype(np.float64)
            statistics = signs @ differences / n_cases
            extreme += int(np.sum(np.abs(statistics) >= abs(observed) - tolerance))
        p_value = extreme / total
        method = "exact_sign_flip"
        n_permutations = total
    else:
        if isinstance(n_resamples, bool) or not isinstance(n_resamples, int) or n_resamples < 1:
            raise ValueError("n_resamples must be a positive integer")
        rng = np.random.default_rng(seed)
        extreme = 0
        for start in range(0, n_resamples, 4096):
            size = min(4096, n_resamples - start)
            signs = rng.choice(np.array([-1.0, 1.0]), size=(size, n_cases))
            statistics = signs @ differences / n_cases
            extreme += int(np.sum(np.abs(statistics) >= abs(observed) - tolerance))
        p_value = (extreme + 1.0) / (n_resamples + 1.0)
        method = "monte_carlo_sign_flip"
        n_permutations = n_resamples
    return {
        "status": "ok",
        "p_value": float(p_value),
        "p": float(p_value),
        "statistic": "mean_paired_difference",
        "observed_statistic": observed,
        "n_cases": n_cases,
        "method": method,
        "n_permutations": n_permutations,
    }


def _bootstrap_statistic(
    values: np.ndarray, statistic: str | Callable[[np.ndarray], float]
) -> float:
    if callable(statistic):
        return float(statistic(values))
    if statistic == "mean":
        return float(np.mean(values))
    if statistic == "median":
        return float(np.median(values))
    if statistic == "std":
        return float(np.std(values))
    raise ValueError("statistic must be 'mean', 'median', 'std', or a callable")


def block_bootstrap_ci(
    values: Any,
    statistic: str | Callable[[np.ndarray], float] = "mean",
    n_resamples: int = 2000,
    block_length: int | None = None,
    confidence: float = 0.95,
    seed: int = 0,
) -> dict[str, Any]:
    """Percentile confidence interval from a circular moving-block bootstrap."""
    sample = _clean_vector(values, "values")
    n = len(sample)
    if isinstance(n_resamples, bool) or not isinstance(n_resamples, int) or n_resamples < 1:
        raise ValueError("n_resamples must be a positive integer")
    if not math.isfinite(confidence) or not 0.0 < confidence < 1.0:
        raise ValueError("confidence must lie strictly between zero and one")
    if block_length is None:
        length = max(1, int(math.ceil(n ** (1.0 / 3.0)))) if n else 1
    else:
        if isinstance(block_length, bool) or not isinstance(block_length, int) or block_length < 1:
            raise ValueError("block_length must be a positive integer")
        length = block_length
    if n < 2:
        return {
            "status": "not_available",
            "lower": None,
            "upper": None,
            "ci": [None, None],
            "point_estimate": None,
            "std": None,
            "n_resamples": 0,
            "block_length": length,
            "confidence": float(confidence),
            "method": "circular_moving_block",
        }
    length = min(length, n)
    n_blocks = int(math.ceil(n / length))
    rng = np.random.default_rng(seed)
    estimates: list[float] = []
    for start in range(0, n_resamples, 256):
        size = min(256, n_resamples - start)
        starts = rng.integers(0, n, size=(size, n_blocks))
        offsets = np.arange(length)
        indices = ((starts[:, :, None] + offsets) % n).reshape(size, -1)[:, :n]
        for row in indices:
            value = _bootstrap_statistic(sample[row], statistic)
            if math.isfinite(value):
                estimates.append(value)
    if not estimates:
        return {
            "status": "not_available",
            "lower": None,
            "upper": None,
            "ci": [None, None],
            "point_estimate": None,
            "std": None,
            "n_resamples": 0,
            "block_length": length,
            "confidence": float(confidence),
            "method": "circular_moving_block",
        }
    alpha = (1.0 - confidence) / 2.0
    lower, upper = np.quantile(np.asarray(estimates), [alpha, 1.0 - alpha])
    point = _bootstrap_statistic(sample, statistic)
    return {
        "status": "ok",
        "lower": float(lower),
        "upper": float(upper),
        "ci": [float(lower), float(upper)],
        "point_estimate": float(point) if math.isfinite(point) else None,
        "std": float(np.std(estimates)),
        "n_resamples": len(estimates),
        "block_length": length,
        "confidence": float(confidence),
        "method": "circular_moving_block",
    }


def holm_adjust(p_values: Any) -> list[float | None]:
    """Apply Holm's step-down family-wise error correction."""
    raw = _vector(p_values, "p_values")
    result: list[float | None] = [None] * len(raw)
    valid_indices = [
        index
        for index, value in enumerate(raw)
        if math.isfinite(float(value)) and 0.0 <= float(value) <= 1.0
    ]
    if not valid_indices:
        return result
    ordered = sorted(valid_indices, key=lambda index: (float(raw[index]), index))
    m = len(ordered)
    running = 0.0
    for rank, index in enumerate(ordered):
        running = max(running, (m - rank) * float(raw[index]))
        result[index] = float(min(1.0, running))
    return result


__all__ = [
    "block_bootstrap_ci",
    "direction_error",
    "directional_accuracy",
    "dtw_rmse",
    "effective_sample_size",
    "empirical_crps",
    "holm_adjust",
    "interval_metrics",
    "paired_case_permutation_test",
    "point_metrics",
    "process_metrics",
    "subgroup_metrics",
    "symmetric_kl",
    "wasserstein_distance_1d",
]

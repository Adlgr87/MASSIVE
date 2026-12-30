"""Train-only Tier-1 ABC-SMC calibration for MASSIVE opinion dynamics.

The public calibration entry point accepts only ``(case_id, train_values)``
pairs.  Holdout values and full case containers are deliberately neither
accepted nor imported.  Simulations reuse common random numbers for every
parameter candidate, and the distance uses only observable scalar summaries:
polarization trajectories and the final polarization (std of opinions).
"""

from __future__ import annotations

import hashlib
import json
import math
import operator
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from scipy.special import logsumexp
from scipy.stats import truncnorm

from massive.core.physics_calibration import (
    PARAM_NAMES,
    PHYSICS_RANGES,
    PhysicsParams,
    simulate_opinion_dynamics,
)
from massive.core.validation_lab.forecasting import (
    case_initial_opinions,
    case_simulation_seed,
)
from massive.core.validation_lab.metrics import effective_sample_size

_METHOD = "tier1_abc_smc"
_DISTRIBUTION_NAMES = {"truncated_normal", "truncnorm"}
_KERNEL_CHUNK_SIZE = 256
_LOW_ESS_FRACTION = 0.10
_LOW_ESS_MINIMUM = 2.0


@dataclass(frozen=True)
class _Prior:
    """Validated scalar truncated-normal prior."""

    name: str
    mean: float
    std: float
    minimum: float
    maximum: float

    @property
    def standardized_bounds(self) -> tuple[float, float]:
        return (
            (self.minimum - self.mean) / self.std,
            (self.maximum - self.mean) / self.std,
        )

    def sample(self, uniforms: np.ndarray) -> np.ndarray:
        """Inverse-CDF sample, avoiding rejection and boundary overshoot."""
        a, b = self.standardized_bounds
        safe_u = np.clip(
            np.asarray(uniforms, dtype=np.float64),
            np.finfo(np.float64).eps,
            1.0 - np.finfo(np.float64).eps,
        )
        values = truncnorm.ppf(safe_u, a, b, loc=self.mean, scale=self.std)
        return np.clip(values, self.minimum, self.maximum)

    def logpdf(self, values: np.ndarray) -> np.ndarray:
        """Log prior density, including truncation normalisation."""
        a, b = self.standardized_bounds
        return truncnorm.logpdf(values, a, b, loc=self.mean, scale=self.std)


def _integer(value: Any, name: str, minimum: int) -> int:
    try:
        result = operator.index(value)
    except TypeError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if result < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return int(result)


def _finite_float(value: Any, name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number")
    return result


def _first_present(mapping: Mapping[str, Any], names: Sequence[str]) -> Any:
    for name in names:
        if name in mapping:
            return mapping[name]
    raise KeyError(names[0])


def _parse_prior(name: str, raw: Any) -> _Prior:
    """Parse common mean/std/min/max prior spellings without defaulting strength."""
    if isinstance(raw, Mapping):
        distribution = str(raw.get("distribution", raw.get("dist", "truncated_normal")))
        if distribution.lower() not in _DISTRIBUTION_NAMES:
            raise ValueError(f"unsupported prior distribution for {name}: {distribution}")
        mean = _finite_float(_first_present(raw, ("mean", "loc", "mu")), f"{name}.mean")
        std = _finite_float(_first_present(raw, ("std", "scale", "sd", "sigma")), f"{name}.std")
        if "bounds" in raw:
            if any(key in raw for key in ("min", "lower", "max", "upper", "maximum")):
                raise ValueError(f"{name}.bounds cannot be combined with min/max bounds")
            bounds = raw["bounds"]
            if (
                not isinstance(bounds, Sequence)
                or isinstance(bounds, (str, bytes))
                or len(bounds) != 2
            ):
                raise ValueError(f"{name}.bounds must contain [min, max]")
            minimum, maximum = bounds
        else:
            if "min" in raw or "lower" in raw:
                minimum = _finite_float(_first_present(raw, ("min", "lower")), f"{name}.min")
            else:
                minimum = float(PHYSICS_RANGES[name][0])
            if "max" in raw or "upper" in raw or "maximum" in raw:
                maximum = _first_present(raw, ("max", "upper", "maximum"))
            else:
                maximum = PHYSICS_RANGES[name][1]
        minimum = _finite_float(minimum, f"{name}.min")
        maximum = _finite_float(maximum, f"{name}.max")
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and len(raw) == 4:
        mean, std, minimum, maximum = raw
        mean = _finite_float(mean, f"{name}.mean")
        std = _finite_float(std, f"{name}.std")
        minimum = _finite_float(minimum, f"{name}.min")
        maximum = _finite_float(maximum, f"{name}.max")
    else:
        raise ValueError(
            f"prior for {name} must be a mapping with mean/std/min/max "
            "or a four-element [mean, std, min, max] sequence"
        )

    canonical_min, canonical_max = PHYSICS_RANGES[name]
    if std <= 0.0:
        raise ValueError(f"{name}.std must be positive")
    if not minimum < maximum:
        raise ValueError(f"{name}.min must be less than {name}.max")
    if minimum < canonical_min or maximum > canonical_max:
        raise ValueError(
            f"{name} prior bounds [{minimum}, {maximum}] must lie within "
            f"PHYSICS_RANGES [{canonical_min}, {canonical_max}]"
        )
    standardized_bounds = ((minimum - mean) / std, (maximum - mean) / std)
    if not all(math.isfinite(bound) for bound in standardized_bounds):
        raise ValueError(f"{name} prior mean/std produce non-finite standardized bounds")
    return _Prior(name, mean, std, minimum, maximum)


def _parse_priors(priors: Mapping[str, Any]) -> tuple[_Prior, ...]:
    if not isinstance(priors, Mapping):
        raise ValueError("calibration.priors must be a mapping")
    specs: list[_Prior] = []
    for name in PARAM_NAMES:
        try:
            raw = priors[name]
        except KeyError as exc:
            raise ValueError(f"missing prior for {name}") from exc
        specs.append(_parse_prior(name, raw))
    return tuple(specs)


def sample_priors(n_samples: int, priors: Mapping, seed: int) -> np.ndarray:
    """Sample ordered ``(sigma, epsilon, lambda_social)`` truncated normals.

    Args:
        n_samples: Number of parameter vectors to draw.
        priors: Mapping keyed by :data:`PARAM_NAMES`.  Each value supplies
            ``mean`` and ``std`` (or ``loc``/``scale``) plus optional
            ``min``/``max`` bounds.  Bounds default to ``PHYSICS_RANGES``.
        seed: Deterministic NumPy seed.

    Returns:
        Array of shape ``(n_samples, 3)`` in canonical parameter order.
    """
    count = _integer(n_samples, "n_samples", 0)
    master_seed = _integer(seed, "seed", 0)
    specs = _parse_priors(priors)
    rng = np.random.default_rng(master_seed)
    samples = np.empty((count, len(PARAM_NAMES)), dtype=np.float64)
    for column, spec in enumerate(specs):
        samples[:, column] = spec.sample(rng.random(count))
    return samples


def _json_default(value: Any) -> Any:
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serialisable")


def _preregistration_hash(preregistration: Mapping[str, Any]) -> tuple[str, bool]:
    """Hash the canonical payload and verify an available seal.

    The canonical payload is the preregistration mapping without its ``seal``
    member, encoded as UTF-8 JSON with sorted keys and compact separators.
    """
    if not isinstance(preregistration, Mapping):
        raise ValueError("preregistration must be a mapping")
    payload = {key: value for key, value in preregistration.items() if key != "seal"}
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        default=_json_default,
    ).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()

    if "seal" not in preregistration:
        return digest, False
    seal = preregistration["seal"]
    if not isinstance(seal, Mapping):
        raise ValueError("preregistration seal must be a mapping")
    raw_digest = seal.get("sha256")
    if not isinstance(raw_digest, str) or not raw_digest.strip():
        raise ValueError("preregistration seal sha256 must be a non-empty string")
    expected = raw_digest.strip().lower()
    if expected != digest:
        raise ValueError(
            "preregistration seal sha256 mismatch: " f"expected {expected}, computed {digest}"
        )
    return digest, True


def _derive_seed(seed: int, *parts: str) -> int:
    """Derive a stable sub-seed without Python's process-randomised hash."""
    material = repr((int(seed), *parts)).encode("utf-8")
    return int.from_bytes(hashlib.sha256(material).digest()[:8], "big")


def _prepare_training_cases(
    training_cases: Sequence[tuple[str, np.ndarray]],
) -> list[tuple[str, np.ndarray]]:
    """Validate the intentionally narrow train-only input contract."""
    if isinstance(training_cases, (str, bytes)) or not isinstance(training_cases, Sequence):
        raise ValueError("training_cases must be a sequence of (case_id, train_values) tuples")
    prepared: list[tuple[str, np.ndarray]] = []
    seen: set[str] = set()
    for entry in training_cases:
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            raise ValueError("each training case must be exactly (case_id, train_values)")
        case_id, raw_values = entry
        if not isinstance(case_id, str) or not case_id.strip():
            raise ValueError("case_id must be a non-empty string")
        if case_id in seen:
            raise ValueError(f"duplicate training case_id: {case_id}")
        seen.add(case_id)
        values = np.asarray(raw_values, dtype=np.float64)
        if values.ndim != 1 or values.size == 0:
            raise ValueError(f"training values for {case_id} must be a non-empty 1-D array")
        if not np.all(np.isfinite(values)):
            raise ValueError(f"training values for {case_id} must be finite")
        if np.any(values < 0.0) or np.any(values > 1.0):
            raise ValueError(f"training polarization values for {case_id} must lie in [0, 1]")
        prepared.append((case_id, values.copy()))
    if not prepared:
        raise ValueError("at least one training case is required")
    return prepared


def _calibration_settings(config: Mapping[str, Any]) -> Mapping[str, Any]:
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    calibration = config.get("calibration")
    if not isinstance(calibration, Mapping):
        raise ValueError("config.calibration must be a mapping")
    return calibration


def _setting(calibration: Mapping[str, Any], key: str, default: Any) -> Any:
    if key in calibration:
        return calibration[key]
    nested = calibration.get("abc_smc", {})
    if not isinstance(nested, Mapping):
        raise ValueError("calibration.abc_smc must be a mapping")
    if key in nested:
        return nested[key]
    return default


def _distance_weights(calibration: Mapping[str, Any]) -> tuple[float, float]:
    raw = _setting(calibration, "distance_weights", {})
    if not isinstance(raw, Mapping):
        raise ValueError("distance_weights must be a mapping")
    trajectory = _finite_float(
        raw.get("trajectory_rmse", raw.get("rmse", 0.7)), "trajectory distance weight"
    )
    final_std = _finite_float(
        raw.get("final_std_error", raw.get("final_std", 0.3)), "final-std distance weight"
    )
    if trajectory < 0.0 or final_std < 0.0 or trajectory + final_std <= 0.0:
        raise ValueError("distance weights must be non-negative and not both zero")
    total = trajectory + final_std
    return trajectory / total, final_std / total


def _distance_metric(calibration: Mapping[str, Any]) -> str:
    metric = str(_setting(calibration, "distance_metric", "rmse")).strip().lower()
    if metric not in {"rmse", "mae"}:
        raise ValueError("calibration.distance_metric must be 'rmse' or 'mae'")
    return metric


@dataclass(frozen=True)
class _CaseContext:
    case_id: str
    observed: np.ndarray
    initial_opinions: np.ndarray
    simulation_seed: int
    eta: float
    trajectory_scale: float


def _build_case_context(
    case_id: str,
    observed: np.ndarray,
    n_agents: int,
    eta: float,
    seed: int,
) -> _CaseContext:
    initial = case_initial_opinions(case_id, float(observed[0]), n_agents=n_agents, seed=seed)
    observed_range = float(np.ptp(observed))
    # A constant observed trajectory has no range to normalise by; use the
    # natural polarization scale rather than amplifying round-off.
    trajectory_scale = observed_range if observed_range > 1e-12 else 1.0
    return _CaseContext(
        case_id=case_id,
        observed=observed,
        initial_opinions=initial,
        simulation_seed=case_simulation_seed(seed, case_id),
        eta=eta,
        trajectory_scale=trajectory_scale,
    )


def _simulate_context(
    theta: np.ndarray, context: _CaseContext, n_agents: int
) -> tuple[np.ndarray, np.ndarray]:
    params = PhysicsParams(
        sigma=float(theta[0]), epsilon=float(theta[1]), lambda_social=float(theta[2])
    )
    params.validate()
    trajectory, final_opinions = simulate_opinion_dynamics(
        sigma=params.sigma,
        epsilon=params.epsilon,
        lambda_social=params.lambda_social,
        n_agents=n_agents,
        n_steps=len(context.observed) - 1,
        initial_opinions=context.initial_opinions,
        seed=context.simulation_seed,
        eta=context.eta,
    )
    trajectory = np.asarray(trajectory, dtype=np.float64)
    final_opinions = np.asarray(final_opinions, dtype=np.float64)
    if trajectory.shape != context.observed.shape:
        raise RuntimeError(
            f"simulator returned trajectory shape {trajectory.shape} for "
            f"{context.case_id}; expected {context.observed.shape}"
        )
    if final_opinions.shape != (n_agents,):
        raise RuntimeError(
            f"simulator returned final-opinion shape {final_opinions.shape} for "
            f"{context.case_id}; expected {(n_agents,)}"
        )
    if not np.all(np.isfinite(trajectory)) or not np.all(np.isfinite(final_opinions)):
        raise RuntimeError(f"simulator returned non-finite values for {context.case_id}")
    return trajectory, final_opinions


def _distance_components(
    simulated_trajectory: np.ndarray,
    final_opinions: np.ndarray,
    context: _CaseContext,
    weights: tuple[float, float],
    metric: str,
) -> dict[str, float]:
    simulated = np.asarray(simulated_trajectory, dtype=np.float64)
    if simulated.shape != context.observed.shape:
        raise RuntimeError(
            f"simulator returned trajectory shape {simulated.shape} for "
            f"{context.case_id}; expected {context.observed.shape}"
        )
    rmse = float(np.sqrt(np.mean((simulated - context.observed) ** 2)))
    mae = float(np.mean(np.abs(simulated - context.observed)))
    normalized_rmse = rmse / context.trajectory_scale
    normalized_mae = mae / context.trajectory_scale
    simulated_final_std = float(np.std(final_opinions))
    final_std_error = abs(simulated_final_std - float(context.observed[-1]))
    trajectory_weight, final_std_weight = weights
    normalized_trajectory = normalized_rmse if metric == "rmse" else normalized_mae
    distance = trajectory_weight * normalized_trajectory + final_std_weight * final_std_error
    return {
        "trajectory_mae": mae,
        "trajectory_rmse": rmse,
        "normalized_trajectory_mae": normalized_mae,
        "normalized_trajectory_rmse": normalized_rmse,
        "final_std_error": final_std_error,
        "distance": float(distance),
    }


def _evaluate_particles(
    particles: np.ndarray,
    contexts: Sequence[_CaseContext],
    n_agents: int,
    weights: tuple[float, float],
    metric: str,
) -> tuple[np.ndarray, dict[str, dict[str, np.ndarray]]]:
    distances = np.empty(len(particles), dtype=np.float64)
    metrics: dict[str, dict[str, np.ndarray]] = {
        context.case_id: {
            "trajectory_mae": np.empty(len(particles), dtype=np.float64),
            "trajectory_rmse": np.empty(len(particles), dtype=np.float64),
            "normalized_trajectory_mae": np.empty(len(particles), dtype=np.float64),
            "normalized_trajectory_rmse": np.empty(len(particles), dtype=np.float64),
            "final_std_error": np.empty(len(particles), dtype=np.float64),
            "distance": np.empty(len(particles), dtype=np.float64),
        }
        for context in contexts
    }
    for particle_index, theta in enumerate(particles):
        case_distances: list[float] = []
        for context in contexts:
            trajectory, final_opinions = _simulate_context(theta, context, n_agents)
            components = _distance_components(trajectory, final_opinions, context, weights, metric)
            for name, value in components.items():
                metrics[context.case_id][name][particle_index] = value
            case_distances.append(components["distance"])
        distances[particle_index] = float(np.mean(case_distances))
    return distances, metrics


def _normalise_weights(log_weights: np.ndarray) -> np.ndarray:
    log_weights = np.asarray(log_weights, dtype=np.float64)
    if log_weights.ndim != 1 or log_weights.size == 0:
        raise FloatingPointError("importance weights must be a non-empty vector")
    if np.any(np.isnan(log_weights)) or np.any(np.isposinf(log_weights)):
        raise FloatingPointError("importance weights contain invalid log values")
    finite = np.isfinite(log_weights)
    if not np.any(finite):
        raise FloatingPointError("importance weights require at least one finite log value")
    normalizer = logsumexp(log_weights)
    if not math.isfinite(float(normalizer)):
        raise FloatingPointError("importance weights could not be normalised")
    # ``-inf`` denotes zero posterior mass and is valid when at least one
    # particle has finite log weight.
    weights = np.exp(log_weights - normalizer)
    weights /= np.sum(weights)
    return weights


def _ess(weights: np.ndarray) -> float:
    return effective_sample_size(weights) if len(weights) else 0.0


def _weighted_quantile(values: np.ndarray, weights: np.ndarray, quantile: float) -> float:
    """Return the inverse weighted CDF value at ``quantile``."""
    if not 0.0 <= quantile <= 1.0:
        raise ValueError("quantile must lie in [0, 1]")
    values = np.asarray(values, dtype=np.float64)
    weights = np.asarray(weights, dtype=np.float64)
    if values.ndim != 1 or weights.shape != values.shape:
        raise ValueError("values and weights must be one-dimensional with equal shape")
    if not np.all(np.isfinite(values)) or not np.all(np.isfinite(weights)):
        raise ValueError("values and weights must be finite")
    if np.any(weights < 0.0) or not np.any(weights > 0.0):
        raise ValueError("weights must be non-negative with positive total mass")

    positive = weights > 0.0
    order = np.argsort(values[positive], kind="mergesort")
    sorted_values = values[positive][order]
    sorted_weights = weights[positive][order]
    cumulative = np.cumsum(sorted_weights)
    cumulative /= cumulative[-1]
    if quantile == 1.0:
        return float(sorted_values[-1])
    index = int(np.searchsorted(cumulative, quantile, side="left"))
    return float(sorted_values[min(index, len(sorted_values) - 1)])


def _weighted_mean(values: np.ndarray, weights: np.ndarray) -> float:
    return float(np.dot(values, weights))


def _weighted_std(values: np.ndarray, weights: np.ndarray) -> float:
    mean = _weighted_mean(values, weights)
    return float(np.sqrt(np.dot(weights, (values - mean) ** 2)))


def _systematic_resample(weights: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Systematic resampling indices for a normalised weight vector."""
    count = len(weights)
    positions = (np.arange(count, dtype=np.float64) + rng.random()) / count
    cumulative = np.cumsum(weights)
    cumulative[-1] = 1.0
    return np.searchsorted(cumulative, positions, side="right")


def _reflect_into_bounds(values: np.ndarray, minimum: float, maximum: float) -> np.ndarray:
    """Reflect Gaussian proposals into an interval rather than clipping mass."""
    width = maximum - minimum
    folded = np.mod(values - minimum, 2.0 * width)
    return minimum + np.where(folded <= width, folded, 2.0 * width - folded)


def _kernel_bandwidths(
    previous: np.ndarray,
    previous_weights: np.ndarray,
    specs: Sequence[_Prior],
    kernel_scale: float,
) -> np.ndarray:
    mean = np.average(previous, axis=0, weights=previous_weights)
    centered = previous - mean
    variances = np.average(centered**2, axis=0, weights=previous_weights)
    weighted_std = np.sqrt(np.maximum(variances, 0.0))
    prior_std = np.array([spec.std for spec in specs], dtype=np.float64)
    widths = np.array([spec.maximum - spec.minimum for spec in specs], dtype=np.float64)
    bandwidth = np.maximum(kernel_scale * weighted_std, 1e-3 * prior_std)
    # Keeping kernels local makes the image sum used for the exact reflected
    # density rapidly convergent and prevents pathological boundary proposals.
    return np.minimum(bandwidth, widths / 4.0)


def _reflected_normal_logpdf_matrix(
    candidates: np.ndarray,
    means: np.ndarray,
    bandwidth: float,
    minimum: float,
    maximum: float,
) -> np.ndarray:
    """Exact folded-Gaussian density for every candidate/mean pair.

    Reflection in ``[minimum, maximum]`` is equivalent to a Gaussian mixture
    over mirror images spaced by twice the interval width.  The image sum is
    truncated only after twelve standard deviations.
    """
    width = maximum - minimum
    max_distance = max(abs(minimum - float(np.min(means))), abs(maximum - float(np.max(means))))
    image_count = int(math.ceil((max_distance + 12.0 * bandwidth) / (2.0 * width))) + 1
    images = np.arange(-image_count, image_count + 1, dtype=np.float64)
    shifts = 2.0 * width * images
    centers_primary = means[:, None] + shifts[None, :]
    centers_reflected = 2.0 * minimum - means[:, None] + shifts[None, :]
    log_normalizer = math.log(bandwidth * math.sqrt(2.0 * math.pi))

    def family_logsum(centers: np.ndarray) -> np.ndarray:
        standardized = (candidates[:, None, None] - centers[None, :, :]) / bandwidth
        return logsumexp(-0.5 * standardized**2 - log_normalizer, axis=2)

    primary = family_logsum(centers_primary)
    reflected = family_logsum(centers_reflected)
    # Keep both families at a boundary mean: each contributes half the mass.
    return np.logaddexp(primary, reflected)


def _log_prior(particles: np.ndarray, specs: Sequence[_Prior]) -> np.ndarray:
    total = np.zeros(len(particles), dtype=np.float64)
    for column, spec in enumerate(specs):
        total += spec.logpdf(particles[:, column])
    return total


def _log_mixture_kernel(
    particles: np.ndarray,
    previous: np.ndarray,
    previous_weights: np.ndarray,
    bandwidths: np.ndarray,
    specs: Sequence[_Prior],
) -> np.ndarray:
    total = np.zeros(len(particles), dtype=np.float64)
    log_weights = np.full(previous_weights.shape, -np.inf, dtype=np.float64)
    np.log(previous_weights, out=log_weights, where=previous_weights > 0.0)
    for column, spec in enumerate(specs):
        # Chunk the candidate axis so temporary kernel storage stays bounded
        # even when a caller configures a large particle population.
        for start in range(0, len(particles), _KERNEL_CHUNK_SIZE):
            stop = min(start + _KERNEL_CHUNK_SIZE, len(particles))
            log_kernels = _reflected_normal_logpdf_matrix(
                particles[start:stop, column],
                previous[:, column],
                float(bandwidths[column]),
                spec.minimum,
                spec.maximum,
            )
            total[start:stop] += logsumexp(log_kernels + log_weights[None, :], axis=1)
    return total


def _prior_summary(
    specs: Sequence[_Prior], samples: np.ndarray
) -> dict[str, dict[str, float | str]]:
    summary: dict[str, dict[str, float | str]] = {}
    for column, spec in enumerate(specs):
        values = samples[:, column]
        a, b = spec.standardized_bounds
        summary[spec.name] = {
            "distribution": "truncated_normal",
            "mean": spec.mean,
            "std": spec.std,
            "min": spec.minimum,
            "max": spec.maximum,
            "truncated_mean": float(truncnorm.mean(a, b, loc=spec.mean, scale=spec.std)),
            "truncated_std": math.sqrt(
                float(truncnorm.stats(a, b, loc=spec.mean, scale=spec.std)[1])
            ),
            "sample_mean": float(np.mean(values)),
            "sample_std": float(np.std(values)),
            "sample_q05": float(np.quantile(values, 0.05)),
            "sample_q95": float(np.quantile(values, 0.95)),
        }
    return summary


def _posterior_summary(samples: np.ndarray, weights: np.ndarray) -> dict[str, dict[str, Any]]:
    summary: dict[str, dict[str, Any]] = {}
    for column, name in enumerate(PARAM_NAMES):
        values = samples[:, column]
        q05 = _weighted_quantile(values, weights, 0.05)
        q50 = _weighted_quantile(values, weights, 0.50)
        q95 = _weighted_quantile(values, weights, 0.95)
        summary[name] = {
            "mean": _weighted_mean(values, weights),
            "median": q50,
            "std": _weighted_std(values, weights),
            "q05": q05,
            "q50": q50,
            "q95": q95,
            "ci_lower": q05,
            "ci_upper": q95,
            "ci_90": [q05, q95],
        }
    return summary


def _training_metrics(
    contexts: Sequence[_CaseContext],
    metrics: dict[str, dict[str, np.ndarray]],
    accepted_indices: np.ndarray,
    weights: np.ndarray,
) -> dict[str, dict[str, float | int]]:
    summary: dict[str, dict[str, float | int]] = {}
    for context in contexts:
        case_metrics = metrics[context.case_id]
        summary[context.case_id] = {
            "n_train": int(len(context.observed)),
            "trajectory_scale": float(context.trajectory_scale),
            "trajectory_mae": _weighted_mean(
                case_metrics["trajectory_mae"][accepted_indices], weights
            ),
            "trajectory_rmse": _weighted_mean(
                case_metrics["trajectory_rmse"][accepted_indices], weights
            ),
            "normalized_trajectory_mae": _weighted_mean(
                case_metrics["normalized_trajectory_mae"][accepted_indices], weights
            ),
            "normalized_trajectory_rmse": _weighted_mean(
                case_metrics["normalized_trajectory_rmse"][accepted_indices], weights
            ),
            "final_std_error": _weighted_mean(
                case_metrics["final_std_error"][accepted_indices], weights
            ),
            "distance": _weighted_mean(case_metrics["distance"][accepted_indices], weights),
        }
    return summary


def _candidate_base(
    specs: Sequence[_Prior],
    prior_samples: np.ndarray,
    preregistration_sha256: str,
    seal_verified: bool,
    seed: int,
) -> dict[str, Any]:
    return {
        "role": "calibrator",
        "method": _METHOD,
        "seed": int(seed),
        "preregistration_sha256": preregistration_sha256,
        "preregistration_seal_verified": bool(seal_verified),
        "data_boundary": "training_only",
        "common_random_numbers": True,
        "parameter_names": list(PARAM_NAMES),
        "n_samples": int(len(prior_samples)),
        "prior_summary": _prior_summary(specs, prior_samples),
        "posterior_summary": {},
        "params": None,
        "posterior_samples": np.empty((0, len(PARAM_NAMES)), dtype=np.float64),
        "weights": np.empty(0, dtype=np.float64),
        "distances": np.empty(0, dtype=np.float64),
        "ess": 0.0,
        "ess_history": [],
        "acceptance_rates": [],
        "tolerances": [],
        "distance_history": [],
        "training_metrics": {},
        "training_case_ids": [],
        "in_domain_mae": None,
        "ess_threshold": None,
        "low_ess": False,
        "calibration_diagnostics": {},
        "rounds_completed": 0,
        "status": "failed",
        "success": False,
        "failure": None,
    }


def _record_failure(
    candidate: dict[str, Any],
    reason: str,
    round_index: int,
    tolerance: float,
    candidate_distances: np.ndarray,
    n_candidates: int,
    n_accepted: int = 0,
) -> dict[str, Any]:
    finite_distances = candidate_distances[np.isfinite(candidate_distances)]
    acceptance_rate = n_accepted / n_candidates
    if reason == "no_particles_accepted":
        message = (
            f"ABC-SMC round {round_index + 1} accepted no particles at tolerance "
            f"{tolerance:.6g}; no best-particle or prior fallback was used."
        )
    else:
        message = (
            f"ABC-SMC round {round_index + 1} failed ({reason}) at tolerance "
            f"{tolerance:.6g}; no best-particle or prior fallback was used."
        )
    failure = {
        "reason": reason,
        "round": int(round_index),
        "round_number": int(round_index + 1),
        "tolerance": float(tolerance),
        "n_candidates": int(n_candidates),
        "n_accepted": int(n_accepted),
        "acceptance_rate": float(acceptance_rate),
        "min_distance": float(np.min(finite_distances)) if finite_distances.size else None,
        "median_distance": float(np.median(finite_distances)) if finite_distances.size else None,
        "message": message,
    }
    candidate["status"] = "failed"
    candidate["success"] = False
    candidate["failure"] = failure
    candidate["ess_history"].append(0.0)
    candidate["acceptance_rates"].append(float(acceptance_rate))
    candidate["tolerances"].append(float(tolerance))
    candidate["distance_history"].append(
        {
            "round": int(round_index),
            "tolerance": float(tolerance),
            "n_candidates": int(n_candidates),
            "n_accepted": int(n_accepted),
            "acceptance_rate": float(acceptance_rate),
            "ess": 0.0,
            "min_distance": failure["min_distance"],
            "median_distance": failure["median_distance"],
            "distances": np.asarray(candidate_distances, dtype=np.float64).copy(),
        }
    )
    return candidate


def _abc_smc_tier1(
    training_cases: Sequence[tuple[str, np.ndarray]],
    config: Mapping,
    preregistration: Mapping,
    seed: int,
) -> dict:
    """Run deterministic, weighted Tier-1 ABC-SMC on training values only.

    Round zero samples the configured truncated-normal priors.  If an explicit
    initial tolerance is configured it is applied immediately; otherwise all
    prior particles are retained with uniform weights.  Later rounds use
    systematic resampling, diagonally adaptive Gaussian perturbations with
    boundary reflection, an adaptive quantile of the current proposal
    distances, and exact importance weights proportional to
    ``prior(theta) / mixture_kernel(theta | previous)``.

    Args:
        training_cases: Only ``(case_id, train_values)`` pairs.  Full series,
            holdout arrays, and case containers are not part of this API.
        config: Configuration containing strong priors at
            ``config['calibration']['priors']`` and optional ABC settings.
        preregistration: Sealed protocol mapping.  A canonical payload hash is
            computed and checked against ``seal['sha256']`` when present.
        seed: Master seed for priors, resampling, perturbations, initial
            conditions, and common simulation random numbers.

    Returns:
        Candidate dictionary with posterior particles, normalised importance
        weights, diagnostics, and training-only metrics.  If a round accepts no
        particles, ``status`` is ``"failed"`` and ``params`` is ``None``.
    """
    master_seed = _integer(seed, "seed", 0)
    calibration = _calibration_settings(config)
    if "priors" not in calibration:
        raise ValueError("config.calibration.priors is required")
    specs = _parse_priors(calibration["priors"])
    preregistration_sha256, seal_verified = _preregistration_hash(preregistration)
    cases = _prepare_training_cases(training_cases)

    n_samples = _integer(_setting(calibration, "n_samples", 128), "n_samples", 1)
    n_rounds = _integer(_setting(calibration, "n_rounds", 3), "n_rounds", 1)
    n_agents = _integer(_setting(calibration, "n_agents", 40), "n_agents", 2)
    eta = _finite_float(_setting(calibration, "eta", 0.1), "eta")
    if eta <= 0.0:
        raise ValueError("eta must be positive")
    tolerance_quantile = _finite_float(
        _setting(
            calibration,
            "tolerance_quantile",
            _setting(calibration, "target_acceptance", 0.5),
        ),
        "tolerance_quantile",
    )
    if not 0.0 < tolerance_quantile <= 1.0:
        raise ValueError("tolerance_quantile must lie in (0, 1]")
    kernel_scale = _finite_float(
        _setting(calibration, "kernel_scale", _setting(calibration, "perturbation_scale", 1.0)),
        "kernel_scale",
    )
    if kernel_scale <= 0.0:
        raise ValueError("kernel_scale must be positive")
    distance_weights = _distance_weights(calibration)
    distance_metric = _distance_metric(calibration)

    contexts = [
        _build_case_context(case_id, values, n_agents, eta, master_seed)
        for case_id, values in cases
    ]
    prior_samples = sample_priors(n_samples, calibration["priors"], master_seed)
    candidate = _candidate_base(
        specs, prior_samples, preregistration_sha256, seal_verified, master_seed
    )
    candidate["n_rounds"] = n_rounds
    candidate["n_agents"] = n_agents
    candidate["training_case_ids"] = [context.case_id for context in contexts]

    initial_tolerance_raw = _setting(
        calibration, "initial_tolerance", _setting(calibration, "tolerance", None)
    )
    initial_tolerance = (
        None
        if initial_tolerance_raw is None
        else _finite_float(initial_tolerance_raw, "initial_tolerance")
    )
    if initial_tolerance is not None and initial_tolerance < 0.0:
        raise ValueError("initial_tolerance must be non-negative")

    proposal_rng = np.random.default_rng(_derive_seed(master_seed, "abc_proposals"))

    particles = prior_samples
    previous_particles = particles
    previous_weights = np.full(n_samples, 1.0 / n_samples, dtype=np.float64)
    previous_distances = np.empty(0, dtype=np.float64)
    previous_tolerance = initial_tolerance
    previous_bandwidths = np.empty(len(PARAM_NAMES), dtype=np.float64)

    for round_index in range(n_rounds):
        candidate_distances, metrics = _evaluate_particles(
            particles, contexts, n_agents, distance_weights, distance_metric
        )

        if round_index == 0:
            tolerance = (
                float(np.max(candidate_distances))
                if initial_tolerance is None
                else float(initial_tolerance)
            )
        else:
            adaptive = _weighted_quantile(
                candidate_distances,
                np.full(len(candidate_distances), 1.0 / len(candidate_distances)),
                tolerance_quantile,
            )
            if previous_tolerance is None:
                raise RuntimeError("previous tolerance is required after round zero")
            tolerance = min(float(previous_tolerance), adaptive)

        accepted_mask = candidate_distances <= tolerance
        accepted_indices = np.flatnonzero(accepted_mask)
        if accepted_indices.size == 0:
            return _record_failure(
                candidate,
                "no_particles_accepted",
                round_index,
                tolerance,
                candidate_distances,
                len(particles),
            )

        accepted_particles = particles[accepted_indices].copy()
        accepted_distances = candidate_distances[accepted_indices].copy()
        if round_index == 0:
            accepted_weights = np.full(len(accepted_indices), 1.0 / len(accepted_indices))
        else:
            log_prior = _log_prior(accepted_particles, specs)
            log_mixture = _log_mixture_kernel(
                accepted_particles,
                previous_particles,
                previous_weights,
                previous_bandwidths,
                specs,
            )
            log_importance = log_prior - log_mixture
            try:
                accepted_weights = _normalise_weights(log_importance)
            except FloatingPointError:
                return _record_failure(
                    candidate,
                    "invalid_importance_weights",
                    round_index,
                    tolerance,
                    candidate_distances,
                    len(particles),
                    len(accepted_indices),
                )

        round_ess = _ess(accepted_weights)
        acceptance_rate = len(accepted_indices) / len(particles)
        candidate["ess_history"].append(round_ess)
        candidate["acceptance_rates"].append(float(acceptance_rate))
        candidate["tolerances"].append(float(tolerance))
        candidate["distance_history"].append(
            {
                "round": int(round_index),
                "tolerance": float(tolerance),
                "n_candidates": int(len(particles)),
                "n_accepted": int(len(accepted_indices)),
                "acceptance_rate": float(acceptance_rate),
                "ess": round_ess,
                "min_distance": float(np.min(accepted_distances)),
                "median_distance": float(np.median(candidate_distances)),
                "distances": candidate_distances.copy(),
            }
        )
        candidate["rounds_completed"] = round_index + 1

        previous_particles = accepted_particles
        previous_weights = accepted_weights
        previous_distances = accepted_distances
        previous_tolerance = tolerance
        previous_bandwidths = _kernel_bandwidths(
            previous_particles, previous_weights, specs, kernel_scale
        )

        if round_index + 1 < n_rounds:
            resample_indices = _systematic_resample(previous_weights, proposal_rng)
            parents = previous_particles[resample_indices]
            perturbations = proposal_rng.normal(size=parents.shape) * previous_bandwidths
            particles = parents + perturbations
            for column, spec in enumerate(specs):
                particles[:, column] = _reflect_into_bounds(
                    particles[:, column], spec.minimum, spec.maximum
                )

    posterior_samples = previous_particles
    posterior_weights = previous_weights
    posterior_summary = _posterior_summary(posterior_samples, posterior_weights)
    params = {name: float(posterior_summary[name]["median"]) for name in PARAM_NAMES}
    training_metrics = _training_metrics(contexts, metrics, accepted_indices, posterior_weights)
    in_domain_mae = float(
        np.mean([case_metrics["trajectory_mae"] for case_metrics in training_metrics.values()])
    )

    candidate.update(
        {
            "status": "ok",
            "success": True,
            "failure": None,
            "params": params,
            "posterior_samples": posterior_samples.copy(),
            "weights": posterior_weights.copy(),
            "distances": previous_distances.copy(),
            "ess": _ess(posterior_weights),
            "posterior_summary": posterior_summary,
            "training_metrics": training_metrics,
            "training_distance": _weighted_mean(previous_distances, posterior_weights),
            "in_domain_mae": in_domain_mae,
            "kernel_bandwidths": previous_bandwidths.tolist(),
            "distance_metric": distance_metric,
            "distance_weights": {
                "trajectory": float(distance_weights[0]),
                "final_std": float(distance_weights[1]),
            },
        }
    )
    return candidate


def _finalize_candidate_diagnostics(candidate: dict[str, Any]) -> dict[str, Any]:
    weights = np.asarray(candidate.get("weights", []), dtype=np.float64)
    ess = _ess(weights)
    n_particles = len(weights)
    ess_threshold = (
        max(_LOW_ESS_MINIMUM, _LOW_ESS_FRACTION * n_particles) if n_particles else _LOW_ESS_MINIMUM
    )
    success = candidate.get("success") is True
    low_ess = bool(success and ess < ess_threshold)
    raw_in_domain = candidate.get("in_domain_mae")
    try:
        in_domain_mae = float(raw_in_domain) if raw_in_domain is not None else None
    except (TypeError, ValueError):
        in_domain_mae = None
    if in_domain_mae is not None and not math.isfinite(in_domain_mae):
        in_domain_mae = None

    if not success:
        status = "FAIL"
    elif low_ess or in_domain_mae is None or in_domain_mae < 0.0:
        status = "BLOCKED"
    else:
        status = "PASS"

    candidate["ess"] = ess
    candidate["ess_threshold"] = float(ess_threshold)
    candidate["low_ess"] = low_ess
    candidate["calibration_diagnostics"] = {
        "status": status,
        "ess": ess,
        "ess_threshold": float(ess_threshold),
        "ess_fraction": float(ess / n_particles) if n_particles else 0.0,
        "low_ess": low_ess,
        "acceptance_rates": list(candidate.get("acceptance_rates", [])),
        "distance_history": list(candidate.get("distance_history", [])),
        "tolerances": list(candidate.get("tolerances", [])),
        "failure": candidate.get("failure"),
        "training_metrics": candidate.get("training_metrics", {}),
        "in_domain_mae": in_domain_mae,
        "rounds_completed": int(candidate.get("rounds_completed", 0)),
    }
    return candidate


def _synthetic_settings(
    config: Mapping[str, Any],
) -> tuple[bool, dict[str, Any], Mapping[str, Any]]:
    """Normalize optional synthetic-recovery settings without mutating config."""
    calibration = _calibration_settings(config)
    top_level = config.get("synthetic", {})
    if not isinstance(top_level, Mapping):
        raise ValueError("config.synthetic must be a mapping")
    synthetic: dict[str, Any] = dict(top_level)

    raw = calibration.get("synthetic", calibration.get("synthetic_parameter_recovery"))
    if raw is None:
        configured = False
    elif isinstance(raw, (bool, np.bool_)):
        configured = bool(raw)
    elif isinstance(raw, Mapping):
        configured = raw.get("enabled", True) is not False
        synthetic.update({key: value for key, value in raw.items() if key != "enabled"})
    else:
        raise ValueError("calibration.synthetic must be a boolean or mapping")

    if "recovery" in calibration:
        recovery = calibration["recovery"]
    elif "recovery" in synthetic:
        recovery = synthetic["recovery"]
    else:
        recovery = config.get("recovery", {})
    if not isinstance(recovery, Mapping):
        raise ValueError("recovery settings must be a mapping")
    return configured, synthetic, recovery


def _attach_synthetic_recovery(
    candidate: dict[str, Any], config: Mapping[str, Any], seed: int
) -> None:
    try:
        configured, _, _ = _synthetic_settings(config)
    except (KeyError, TypeError, ValueError) as exc:
        candidate["synthetic_recovery"] = {
            "synthetic": True,
            "data_kind": "synthetic",
            "status": "BLOCKED",
            "passed": False,
            "recovered": None,
            "truth": None,
            "failure": {"reason": "invalid_synthetic_configuration", "message": str(exc)},
        }
        return
    if not configured:
        return

    try:
        recovery = synthetic_parameter_recovery(config, seed)
    except Exception as exc:
        candidate["synthetic_recovery"] = {
            "synthetic": True,
            "data_kind": "synthetic",
            "status": "BLOCKED",
            "passed": False,
            "recovered": None,
            "truth": None,
            "failure": {"reason": "synthetic_recovery_error", "message": str(exc)},
        }
        return
    if not isinstance(recovery, Mapping):
        candidate["synthetic_recovery"] = {
            "synthetic": True,
            "data_kind": "synthetic",
            "status": "BLOCKED",
            "passed": False,
            "recovered": None,
            "truth": None,
            "failure": {
                "reason": "invalid_synthetic_recovery_result",
                "message": "synthetic_parameter_recovery returned a non-mapping result",
            },
        }
        return

    normalized = dict(recovery)
    recovery_status = str(recovery.get("status", "")).strip().upper()
    if recovery_status == "BLOCKED":
        status = "BLOCKED"
    elif recovery_status in {"PASS", "PASSED", "OK", "SUCCESS"} or recovery.get("passed") is True:
        status = "PASS"
    else:
        status = "FAIL"
    normalized["status"] = status
    normalized["recovered"] = recovery.get("posterior_median")
    normalized["truth"] = recovery.get("truth")
    candidate["synthetic_recovery"] = normalized


def abc_smc_tier1(
    training_cases: Sequence[tuple[str, np.ndarray]],
    config: Mapping,
    preregistration: Mapping,
    seed: int,
) -> dict:
    """Run deterministic train-only ABC-SMC and attach validation diagnostics.

    The fitter never receives holdout values.  When ``calibration.synthetic``
    is enabled, a separately labelled synthetic parameter-recovery result is
    attached as ``synthetic_recovery`` for downstream gating.
    """
    candidate = _abc_smc_tier1(training_cases, config, preregistration, seed)
    _finalize_candidate_diagnostics(candidate)
    _attach_synthetic_recovery(candidate, config, seed)
    return candidate


def synthetic_parameter_recovery(config: Mapping, seed: int) -> dict:
    """Generate labelled synthetic training data and test parameter recovery.

    Truth defaults to the configured prior means, making the default recovery
    check well behaved rather than tuning against holdout data.  The synthetic
    series uses the same initial-condition helper, simulator, case seed, and
    common-random-number convention as :func:`abc_smc_tier1`.
    """
    master_seed = _integer(seed, "seed", 0)
    calibration = _calibration_settings(config)
    if "priors" not in calibration:
        raise ValueError("config.calibration.priors is required")
    specs = _parse_priors(calibration["priors"])

    _configured, synthetic, recovery = _synthetic_settings(config)
    max_normalized_error = _finite_float(
        recovery.get("max_normalized_error", 0.35), "recovery.max_normalized_error"
    )
    if max_normalized_error < 0.0:
        raise ValueError("recovery.max_normalized_error must be non-negative")
    raw_require_coverage = recovery.get("require_coverage", True)
    if not isinstance(raw_require_coverage, (bool, np.bool_)):
        raise ValueError("recovery.require_coverage must be a boolean")
    require_coverage = bool(raw_require_coverage)

    raw_truth = synthetic.get("truth", synthetic.get("true_params", {}))
    if not isinstance(raw_truth, Mapping):
        raise ValueError("synthetic truth must be a parameter mapping")
    truth = {
        name: _finite_float(raw_truth.get(name, spec.mean), f"synthetic truth {name}")
        for name, spec in zip(PARAM_NAMES, specs, strict=True)
    }
    for name, spec in zip(PARAM_NAMES, specs, strict=True):
        if not spec.minimum <= truth[name] <= spec.maximum:
            raise ValueError(
                f"synthetic truth {name}={truth[name]} lies outside the configured "
                f"prior bounds [{spec.minimum}, {spec.maximum}]"
            )
    PhysicsParams(**truth).validate()

    n_agents = _integer(
        synthetic.get("n_agents", _setting(calibration, "n_agents", 40)), "n_agents", 2
    )
    n_steps = _integer(synthetic.get("n_steps", 12), "n_steps", 1)
    eta = _finite_float(synthetic.get("eta", _setting(calibration, "eta", 0.1)), "eta")
    if eta <= 0.0:
        raise ValueError("eta must be positive")
    initial_polarization = _finite_float(
        synthetic.get("initial_polarization", _setting(calibration, "initial_polarization", 0.35)),
        "initial_polarization",
    )
    if not 0.0 <= initial_polarization <= 1.0:
        raise ValueError("initial_polarization must lie in [0, 1]")
    case_id = synthetic.get("case_id", "synthetic_recovery")
    if not isinstance(case_id, str) or not case_id.strip():
        raise ValueError("synthetic.case_id must be a non-empty string")
    initial = case_initial_opinions(
        case_id, initial_polarization, n_agents=n_agents, seed=master_seed
    )
    synthetic_trajectory, _ = simulate_opinion_dynamics(
        sigma=truth["sigma"],
        epsilon=truth["epsilon"],
        lambda_social=truth["lambda_social"],
        n_agents=n_agents,
        n_steps=n_steps,
        initial_opinions=initial,
        seed=case_simulation_seed(master_seed, case_id),
        eta=eta,
    )

    candidate = _abc_smc_tier1(
        [(case_id, synthetic_trajectory)], config, preregistration={}, seed=master_seed
    )
    _finalize_candidate_diagnostics(candidate)
    result: dict[str, Any] = {
        "synthetic": True,
        "data_kind": "synthetic",
        "seed": master_seed,
        "truth": truth,
        "posterior_median": None,
        "intervals_90": {},
        "coverage_90": {},
        "coverage_90_fraction": 0.0,
        "parameter_error": {},
        "normalized_parameter_error": {},
        "passed": False,
        "status": "failed",
        "pass_fail": "FAIL",
        "candidate": candidate,
    }
    if not candidate["success"]:
        result["failure"] = candidate["failure"]
        return result

    posterior_median = dict(candidate["params"])
    intervals = {
        name: [
            float(candidate["posterior_summary"][name]["ci_lower"]),
            float(candidate["posterior_summary"][name]["ci_upper"]),
        ]
        for name in PARAM_NAMES
    }
    coverage = {
        name: bool(intervals[name][0] <= truth[name] <= intervals[name][1]) for name in PARAM_NAMES
    }
    absolute_error = {name: abs(posterior_median[name] - truth[name]) for name in PARAM_NAMES}
    normalized_error = {
        name: absolute_error[name] / (spec.maximum - spec.minimum)
        for name, spec in zip(PARAM_NAMES, specs, strict=True)
    }
    coverage_fraction = float(np.mean(list(coverage.values())))
    passed = max(normalized_error.values()) <= max_normalized_error and (
        all(coverage.values()) if require_coverage else True
    )
    failure = None
    if not passed:
        failure = {
            "reason": "recovery_threshold_not_met",
            "max_normalized_error": max(normalized_error.values()),
            "max_normalized_error_threshold": max_normalized_error,
            "coverage_90": coverage,
            "require_coverage": require_coverage,
            "message": "synthetic parameter recovery did not meet the configured criteria",
        }

    result.update(
        {
            "posterior_median": posterior_median,
            "intervals_90": intervals,
            "coverage_90": coverage,
            "coverage_90_fraction": coverage_fraction,
            "parameter_error": absolute_error,
            "normalized_parameter_error": normalized_error,
            "max_normalized_error_threshold": max_normalized_error,
            "require_coverage": require_coverage,
            "passed": bool(passed),
            "status": "passed" if passed else "failed",
            "pass_fail": "PASS" if passed else "FAIL",
            "failure": failure,
        }
    )
    return result


__all__ = ["sample_priors", "abc_smc_tier1", "synthetic_parameter_recovery"]

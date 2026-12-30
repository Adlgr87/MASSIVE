"""Mechanism-level validation probes for MASSIVE.

The functions in this module separate three kinds of evidence:

* deterministic numerical controls (Morris elementary effects, LOD identity,
  uint8 quantisation, and synthetic assimilation stress tests);
* real experiment-registry evidence; and
* explicitly blocked evidence when a capability or real corpus is missing.

Synthetic probes are labelled as such and never satisfy the real-experiment
registry gate.
"""

from __future__ import annotations

import csv
import hashlib
import importlib
import json
import math
import operator
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import numpy as np
from scipy import sparse
from scipy.stats import ks_2samp, wasserstein_distance
from scipy.stats import t as student_t

from massive.core.physics_calibration import (
    PARAM_NAMES,
    PHYSICS_RANGES,
    simulate_opinion_dynamics,
)
from massive.core.validation_lab.forecasting import (
    case_initial_opinions,
    case_simulation_seed,
)

_EXPERIMENT_FIELDS = (
    "experiment_id",
    "mechanism",
    "expected_sign",
    "control_mean",
    "treatment_mean",
    "n_control",
    "n_treatment",
    "source",
    "license",
    "doi_or_url",
    "effect_size",
    "sample_size",
    "status",
)
_SYNTHETIC_MARKERS = (
    "synthetic",
    "test-only",
    "test_only",
    "fixture",
    "mock",
    "dummy",
    "generated",
)
_PLACEHOLDER_SOURCES = {
    "unknown",
    "n/a",
    "na",
    "none",
    "unavailable",
    "tbd",
    "x",
    "-",
    "placeholder",
    "not provided",
    "not available",
    "null",
}


def _integer(value: Any, name: str, minimum: int) -> int:
    try:
        result = operator.index(value)
    except TypeError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if isinstance(value, (bool, np.bool_)) or result < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return int(result)


def _finite_float(value: Any, name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number")
    return result


def _optional_float(value: Any, name: str) -> float | None:
    if value is None or value == "":
        return None
    return _finite_float(value, name)


def _section(config: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    mechanisms = config.get("mechanisms")
    if isinstance(mechanisms, Mapping):
        nested = mechanisms.get(name)
        if isinstance(nested, Mapping):
            return nested
    nested = config.get(name)
    return nested if isinstance(nested, Mapping) else config


def _derive_seed(seed: int, *parts: str) -> int:
    material = repr((int(seed), *parts)).encode("utf-8")
    return int.from_bytes(hashlib.sha256(material).digest()[:8], "big")


def _verdict(status: str, reason: str, **extra: Any) -> dict[str, Any]:
    result = {
        "status": status,
        "gate": {"status": status, "reason": reason},
        "reason": reason,
    }
    result.update(extra)
    return result


def _mean(values: Sequence[float]) -> float | None:
    finite = [float(value) for value in values if math.isfinite(float(value))]
    return float(np.mean(finite)) if finite else None


def _weighted_mean_std(values: np.ndarray, counts: np.ndarray) -> tuple[float, float]:
    array = np.asarray(values, dtype=np.float64)
    weights = np.asarray(counts, dtype=np.float64)
    if array.ndim != 1 or weights.ndim != 1 or array.size != weights.size or array.size == 0:
        raise ValueError("weighted mean/std require non-empty aligned 1-D arrays")
    if not np.all(np.isfinite(array)) or not np.all(np.isfinite(weights)):
        raise ValueError("weighted mean/std inputs must be finite")
    if np.any(weights < 0) or float(weights.sum()) <= 0.0:
        raise ValueError("weighted mean/std weights must be non-negative with positive sum")
    mean = float(np.average(array, weights=weights))
    variance = float(np.average((array - mean) ** 2, weights=weights))
    return mean, float(math.sqrt(max(variance, 0.0)))


def _prepare_training_cases(
    training_cases: Sequence[tuple[str, np.ndarray]],
) -> list[tuple[str, np.ndarray]]:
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
            raise ValueError(f"training values for {case_id} must lie in [0, 1]")
        prepared.append((case_id, values.copy()))
    return prepared


def _base_parameters(base_params: Mapping[str, Any]) -> dict[str, float]:
    if not isinstance(base_params, Mapping):
        raise ValueError("base_params must be a mapping")
    nested = base_params.get("params")
    source = nested if isinstance(nested, Mapping) else base_params
    missing = [name for name in PARAM_NAMES if name not in source]
    if missing:
        raise ValueError(f"base_params is missing: {', '.join(missing)}")
    return {name: _finite_float(source[name], f"base_params.{name}") for name in PARAM_NAMES}


def _morris_bounds(config: Mapping[str, Any]) -> dict[str, tuple[float, float]]:
    raw = config.get("bounds", config.get("ranges", {}))
    if not isinstance(raw, Mapping):
        raise ValueError("sensitivity bounds must be a mapping")
    bounds: dict[str, tuple[float, float]] = {}
    for name in PARAM_NAMES:
        default = PHYSICS_RANGES[name]
        value = raw.get(name, default)
        if isinstance(value, Mapping):
            lower = _finite_float(value.get("min", value.get("lower", default[0])), f"{name}.min")
            upper = _finite_float(value.get("max", value.get("upper", default[1])), f"{name}.max")
        elif (
            isinstance(value, Sequence) and not isinstance(value, (str, bytes)) and len(value) == 2
        ):
            lower = _finite_float(value[0], f"{name}.min")
            upper = _finite_float(value[1], f"{name}.max")
        else:
            raise ValueError(f"bounds for {name} must be [min, max] or a mapping")
        if not lower < upper:
            raise ValueError(f"bounds for {name} must satisfy min < max")
        bounds[name] = (lower, upper)
    return bounds


def _distance_weights(config: Mapping[str, Any]) -> tuple[float, float]:
    raw = config.get("distance_weights", {})
    if not isinstance(raw, Mapping):
        raise ValueError("sensitivity.distance_weights must be a mapping")
    trajectory = _finite_float(raw.get("trajectory_rmse", 0.7), "trajectory distance weight")
    final_std = _finite_float(raw.get("final_std_error", 0.3), "final-std distance weight")
    if trajectory < 0.0 or final_std < 0.0 or trajectory + final_std <= 0.0:
        raise ValueError("distance weights must be non-negative and not both zero")
    return trajectory / (trajectory + final_std), final_std / (trajectory + final_std)


def _morris_response(
    theta: np.ndarray,
    contexts: Sequence[dict[str, Any]],
    n_agents: int,
    eta: float,
    distance_weights: tuple[float, float],
) -> float:
    """Return the mean training-only trajectory/final-std distance."""
    case_distances: list[float] = []
    for context in contexts:
        trajectory, final_opinions = simulate_opinion_dynamics(
            sigma=float(theta[0]),
            epsilon=float(theta[1]),
            lambda_social=float(theta[2]),
            n_agents=n_agents,
            n_steps=len(context["observed"]) - 1,
            initial_opinions=context["initial_opinions"],
            seed=context["simulation_seed"],
            eta=eta,
        )
        simulated = np.asarray(trajectory, dtype=np.float64)
        if simulated.shape != context["observed"].shape:
            raise RuntimeError(
                f"simulator returned trajectory shape {simulated.shape} for "
                f"{context['case_id']}; expected {context['observed'].shape}"
            )
        rmse = float(np.sqrt(np.mean((simulated - context["observed"]) ** 2)))
        normalized_rmse = rmse / context["trajectory_scale"]
        final_std_error = abs(float(np.std(final_opinions)) - float(context["observed"][-1]))
        trajectory_weight, final_std_weight = distance_weights
        case_distances.append(
            trajectory_weight * normalized_rmse + final_std_weight * final_std_error
        )
    return float(np.mean(case_distances))


def morris_sensitivity(
    training_cases: Sequence[tuple[str, np.ndarray]],
    base_params: Mapping[str, Any],
    config: Mapping[str, Any],
    seed: int,
) -> dict[str, Any]:
    """Compute Morris one-at-a-time elementary effects for the three physics parameters.

    ``n_trajectories`` independent Morris trajectories are drawn on a
    ``grid_levels`` grid over ``PHYSICS_RANGES`` (or explicit ``bounds``).
    Every candidate uses common random numbers and only the supplied training
    slices.  The response is the same training-only distance used by the
    calibrator: a weighted sum of normalised trajectory RMSE and final
    polarisation error.

    For each parameter the report contains ``mu``, ``mu_star``, ``sigma``,
    ``elasticity``, ``rank`` and ``fragile``.  Elasticity is the mean absolute
    elementary effect scaled at the base point,
    ``mu_star * abs(base_value / base_response)``; ``fragile`` is true exactly
    when its absolute value exceeds one.  A PASS means the diagnostic ran;
    it is not evidence that the model mechanisms are empirically valid.
    """
    settings = _section(config, "sensitivity")
    cases = _prepare_training_cases(training_cases)
    if not cases:
        return _verdict("BLOCKED", "Morris sensitivity requires at least one training case")
    base = _base_parameters(base_params)
    bounds = _morris_bounds(settings)
    n_trajectories = _integer(settings.get("n_trajectories", 8), "n_trajectories", 1)
    grid_levels = _integer(settings.get("grid_levels", 6), "grid_levels", 2)
    n_agents = _integer(settings.get("n_agents", 40), "n_agents", 2)
    eta = _finite_float(settings.get("eta", 0.1), "eta")
    if eta <= 0.0:
        raise ValueError("eta must be positive")
    master_seed = _integer(seed, "seed", 0)
    weights = _distance_weights(settings)

    contexts: list[dict[str, Any]] = []
    for case_id, observed in cases:
        observed_range = float(np.ptp(observed))
        contexts.append(
            {
                "case_id": case_id,
                "observed": observed,
                "initial_opinions": case_initial_opinions(
                    case_id, float(observed[0]), n_agents=n_agents, seed=master_seed
                ),
                "simulation_seed": case_simulation_seed(master_seed, case_id),
                "trajectory_scale": observed_range if observed_range > 1e-12 else 1.0,
            }
        )

    response_cache: dict[tuple[float, ...], float] = {}

    def response(theta: np.ndarray) -> float:
        key = tuple(float(value) for value in theta)
        if key not in response_cache:
            response_cache[key] = _morris_response(theta, contexts, n_agents, eta, weights)
        return response_cache[key]

    base_theta = np.array([base[name] for name in PARAM_NAMES], dtype=np.float64)
    try:
        base_response = response(base_theta)
    except Exception as exc:
        return _verdict(
            "FAIL",
            f"Morris base simulation failed: {exc}",
            seed=master_seed,
            base_params=base,
            metrics={},
        )
    if not math.isfinite(base_response):
        return _verdict(
            "FAIL",
            "Morris base simulation returned a non-finite response",
            seed=master_seed,
            base_params=base,
            metrics={},
        )

    rng = np.random.default_rng(_derive_seed(master_seed, "morris_design"))
    lower = np.array([bounds[name][0] for name in PARAM_NAMES], dtype=np.float64)
    upper = np.array([bounds[name][1] for name in PARAM_NAMES], dtype=np.float64)
    grid_step = (upper - lower) / float(grid_levels - 1)
    effects: dict[str, list[float]] = {name: [] for name in PARAM_NAMES}

    try:
        for _ in range(n_trajectories):
            indices = rng.integers(0, grid_levels, size=len(PARAM_NAMES))
            theta = lower + indices.astype(np.float64) * grid_step
            current_response = response(theta)
            for column in rng.permutation(len(PARAM_NAMES)):
                candidate = theta.copy()
                if candidate[column] + grid_step[column] <= upper[column] + 1e-15:
                    candidate[column] = min(upper[column], candidate[column] + grid_step[column])
                else:
                    candidate[column] = max(lower[column], candidate[column] - grid_step[column])
                actual_delta = float(candidate[column] - theta[column])
                if actual_delta == 0.0:
                    raise RuntimeError(f"zero Morris step for {PARAM_NAMES[column]}")
                candidate_response = response(candidate)
                effect = (candidate_response - current_response) / actual_delta
                if not math.isfinite(effect):
                    raise FloatingPointError("non-finite Morris elementary effect")
                effects[PARAM_NAMES[column]].append(float(effect))
                theta = candidate
                current_response = candidate_response
    except Exception as exc:
        return _verdict(
            "FAIL",
            f"Morris simulation failed: {exc}",
            seed=master_seed,
            base_params=base,
            metrics={},
        )

    sensitivity: dict[str, dict[str, Any]] = {}
    for name in PARAM_NAMES:
        values = np.asarray(effects[name], dtype=np.float64)
        mu = float(np.mean(values))
        mu_star = float(np.mean(np.abs(values)))
        sigma = float(np.std(values, ddof=1 if values.size > 1 else 0))
        if abs(base_response) > 1e-12 and abs(base[name]) > 0.0:
            elasticity = float(mu_star * abs(base[name] / base_response))
        else:
            elasticity = None
        sensitivity[name] = {
            "mu": mu,
            "mu_star": mu_star,
            "sigma": sigma,
            "elasticity": elasticity,
            "fragile": bool(elasticity is not None and abs(elasticity) > 1.0),
        }

    ranking = sorted(PARAM_NAMES, key=lambda name: (-sensitivity[name]["mu_star"], name))
    for rank, name in enumerate(ranking, start=1):
        sensitivity[name]["rank"] = rank

    return _verdict(
        "PASS",
        "Morris OAT elementary effects computed; ranking is descriptive, not an empirical gate",
        seed=master_seed,
        method="morris_oat",
        parameter_names=list(PARAM_NAMES),
        base_params=base,
        base_response=base_response,
        n_trajectories=n_trajectories,
        grid_levels=grid_levels,
        bounds={name: list(bounds[name]) for name in PARAM_NAMES},
        training_case_ids=[case_id for case_id, _ in cases],
        elementary_effects=effects,
        sensitivity=sensitivity,
        parameters=sensitivity,
        ranking=ranking,
        metrics={name: dict(sensitivity[name]) for name in PARAM_NAMES},
        limitations=[
            "Morris ranking is a finite-difference model diagnostic, not real-world mechanism validation.",
            "Elasticity is scaled at the base point; fragile means |elasticity| > 1.",
        ],
    )


def _aggregate_layers(layers: np.ndarray, labels: np.ndarray, counts: np.ndarray) -> np.ndarray:
    """Row-normalised aggregation of micro adjacency matrices to clusters."""
    layers = np.asarray(layers, dtype=np.float64)
    labels = np.asarray(labels, dtype=np.int64)
    counts = np.asarray(counts, dtype=np.float64)
    n_agents = labels.size
    n_clusters = counts.size
    if n_agents == n_clusters:
        return layers.copy()
    membership = np.zeros((n_agents, n_clusters), dtype=np.float64)
    membership[np.arange(n_agents), labels] = 1.0
    aggregated = np.empty((layers.shape[0], n_clusters, n_clusters), dtype=np.float64)
    for index, layer in enumerate(layers):
        aggregated[index] = (membership.T @ layer @ membership) / counts[:, None]
    return aggregated


def _aggregate_theta(theta: np.ndarray, labels: np.ndarray, counts: np.ndarray) -> np.ndarray:
    theta = np.asarray(theta, dtype=np.float64)
    labels = np.asarray(labels, dtype=np.int64)
    counts = np.asarray(counts, dtype=np.float64)
    if labels.size == counts.size:
        return theta.copy()
    membership = np.zeros((labels.size, counts.size), dtype=np.float64)
    membership[np.arange(labels.size), labels] = 1.0
    return (membership.T @ theta) / counts[:, None]


def _sign_with_tolerance(value: float, tolerance: float) -> int:
    if value > tolerance:
        return 1
    if value < -tolerance:
        return -1
    return 0


def _trajectory_sign_agreement(
    reference: np.ndarray, approximate: np.ndarray, tolerance: float
) -> float:
    reference_array = np.asarray(reference, dtype=np.float64)
    approximate_array = np.asarray(approximate, dtype=np.float64)
    if reference_array.shape != approximate_array.shape:
        raise ValueError("trajectory sign agreement requires aligned trajectories")
    if reference_array.size == 0:
        return 1.0
    reference_sign = np.array([_sign_with_tolerance(v, tolerance) for v in reference_array])
    approximate_sign = np.array([_sign_with_tolerance(v, tolerance) for v in approximate_array])
    return float(np.mean(reference_sign == approximate_sign))


def _trajectory_direction_sign_agreement(
    reference: np.ndarray, approximate: np.ndarray, tolerance: float
) -> float:
    reference_delta = np.diff(np.asarray(reference, dtype=np.float64))
    approximate_delta = np.diff(np.asarray(approximate, dtype=np.float64))
    if reference_delta.size == 0:
        return 1.0
    reference_sign = np.array([_sign_with_tolerance(v, tolerance) for v in reference_delta])
    approximate_sign = np.array([_sign_with_tolerance(v, tolerance) for v in approximate_delta])
    return float(np.mean(reference_sign == approximate_sign))


def _legacy_lod_engine_comparison(config: Mapping[str, Any], seed: int) -> dict[str, Any]:
    """Secondary, non-gating MultilayerEngine/MassiveSimEngine diagnostic.

    Both engines receive the same initial state, count-weighted theta, coupling,
    dt, layer weights and random seed.  Micro layer adjacency matrices are
    row-normalised and aggregated to clusters, so the sweep measures clustering
    compression rather than unrelated network resampling.  ``M=N`` is an exact
    identity control; at least one ``M<N`` sweep is required.

    Final distributions are formed with
    ``np.repeat(cluster_opinions, cluster_counts)``.  Wasserstein and KS compare
    the MassiveSimEngine float32-reported distribution against a float32-cast
    micro reference; float64 state identity is checked separately.  Trajectory
    sign agreement compares the signs of first differences (direction), while
    ``level_sign_agreement`` separately compares mean-opinion level signs.
    Summary approximation bias is signed LOD-minus-micro error averaged over
    all ``M<N`` runs and seeds.
    """
    settings = _section(config, "lod")
    try:
        multilayer_module = importlib.import_module("multilayer_engine")
        massive_module = importlib.import_module("massive_engine")
        multilayer_engine = multilayer_module.MultilayerEngine
        massive_engine = massive_module.MassiveSimEngine
    except Exception as exc:
        return _verdict(
            "BLOCKED",
            f"LOD engines are unavailable: {exc}",
            capability_available=False,
            metrics={},
            limitations=[f"LOD engines are unavailable: {exc}"],
        )

    n_agents = _integer(settings.get("n_agents", 80), "n_agents", 2)
    steps = _integer(settings.get("steps", 8), "steps", 1)
    n_seeds = _integer(settings.get("n_seeds", 3), "n_seeds", 1)
    raw_clusters = settings.get("m_clusters", [max(1, n_agents // 4), n_agents])
    if isinstance(raw_clusters, (int, np.integer)) and not isinstance(raw_clusters, bool):
        raw_clusters = [raw_clusters]
    if not isinstance(raw_clusters, Sequence) or isinstance(raw_clusters, (str, bytes)):
        raise ValueError("lod.m_clusters must be an integer or a sequence of integers")
    m_clusters: list[int] = []
    for raw in raw_clusters:
        value = _integer(raw, "m_clusters", 1)
        if value > n_agents:
            raise ValueError(f"m_clusters values must be <= n_agents ({n_agents})")
        if value not in m_clusters:
            m_clusters.append(value)
    if n_agents not in m_clusters:
        m_clusters.append(n_agents)
    sweep_clusters = [value for value in m_clusters if value < n_agents]
    if not sweep_clusters:
        return _verdict(
            "BLOCKED",
            "LOD equivalence requires at least one M<N sweep in addition to the M=N control",
            n_agents=n_agents,
            m_clusters=m_clusters,
            metrics={},
        )

    max_wasserstein = _finite_float(settings.get("max_wasserstein", 0.05), "max_wasserstein")
    min_sign_agreement = _finite_float(
        settings.get("min_sign_agreement", 0.90), "min_sign_agreement"
    )
    if max_wasserstein < 0.0:
        raise ValueError("max_wasserstein must be non-negative")
    if not 0.0 <= min_sign_agreement <= 1.0:
        raise ValueError("min_sign_agreement must lie in [0, 1]")
    coupling = _finite_float(settings.get("coupling", 0.3), "coupling")
    dt = _finite_float(settings.get("dt", 0.01), "dt")
    if dt <= 0.0:
        raise ValueError("dt must be positive")
    layer_weights = settings.get("layer_weights", (0.4, 0.3, 0.3))
    sign_tolerance = _finite_float(settings.get("sign_tolerance", 1e-12), "sign_tolerance")
    if sign_tolerance < 0.0:
        raise ValueError("sign_tolerance must be non-negative")
    master_seed = _integer(seed, "seed", 0)
    seeds = [master_seed] + [
        _derive_seed(master_seed, "lod_replicate", str(index)) for index in range(1, n_seeds)
    ]

    runs: list[dict[str, Any]] = []
    identity_controls: list[dict[str, Any]] = []
    try:
        for replicate_seed in seeds:
            micro = multilayer_engine(
                N=n_agents,
                layer_weights=layer_weights,
                coupling=coupling,
                dt=dt,
                seed=replicate_seed,
            )
            # Use the dense kernel on both sides.  This removes sparse/dense
            # summation-order differences from the M=N identity control.
            micro._layers_sparse = [layer.toarray() for layer in micro._layers_sparse]
            x0 = micro.x.copy()
            theta = micro.theta.copy()
            layers = micro._layers_flat.copy()
            micro_history = micro.run(steps=steps)
            micro_trajectory = np.array(
                [
                    np.average(snapshot[:, 0], weights=np.ones(n_agents, dtype=np.float64))
                    for snapshot in micro_history
                ],
                dtype=np.float64,
            )
            micro_final = np.asarray(micro_history[-1][:, 0], dtype=np.float64)
            micro_mean = float(np.mean(micro_final))
            micro_std = float(np.std(micro_final))

            for n_clusters in m_clusters:
                massive = massive_engine(
                    N=n_agents,
                    M=n_clusters,
                    K=5,
                    quantize=False,
                    event_driven=False,
                    use_gpu=False,
                    layer_weights=layer_weights,
                    coupling=coupling,
                    dt=dt,
                    seed=replicate_seed,
                    lod_mode="aggregated",
                    agent_states=x0,
                )
                labels = np.asarray(massive._cluster_labels, dtype=np.int64)
                counts = np.asarray(massive._counts, dtype=np.int64)
                massive._theta = _aggregate_theta(theta, labels, counts)
                massive._layers_flat = _aggregate_layers(layers, labels, counts)
                massive._layers_csr = [sparse.csr_matrix(layer) for layer in massive._layers_flat]
                massive._adj_csr = massive_module.combine_layers_csr(massive._layers_flat)
                result = massive.run(steps=steps)

                cluster_opinions = np.asarray(result["cluster_opinions"], dtype=np.float64)
                cluster_counts = np.asarray(result["cluster_counts"], dtype=np.int64)
                distribution = np.repeat(cluster_opinions, cluster_counts)
                lod_trajectory = np.asarray(massive._opinion_history, dtype=np.float64)
                lod_mean, lod_std = _weighted_mean_std(cluster_opinions, cluster_counts)
                count_sum = int(cluster_counts.sum())
                count_conserved = count_sum == n_agents and distribution.size == n_agents
                reference_distribution = micro_final.astype(np.float32)
                wasserstein = float(wasserstein_distance(reference_distribution, distribution))
                wasserstein_float64 = float(wasserstein_distance(micro_final, distribution))
                ks = float(ks_2samp(reference_distribution, distribution).statistic)
                trajectory_mae = float(np.mean(np.abs(micro_trajectory - lod_trajectory)))
                sign_agreement = _trajectory_direction_sign_agreement(
                    micro_trajectory, lod_trajectory, sign_tolerance
                )
                level_sign_agreement = _trajectory_sign_agreement(
                    micro_trajectory, lod_trajectory, sign_tolerance
                )
                signed_bias = {
                    "mean": lod_mean - micro_mean,
                    "std": lod_std - micro_std,
                    "trajectory_mae": trajectory_mae,
                    "wasserstein": wasserstein,
                    "ks": ks,
                }
                run = {
                    "seed": replicate_seed,
                    "m_clusters": n_clusters,
                    "compression_ratio": float(n_agents / n_clusters),
                    "count_sum": count_sum,
                    "distribution_size": int(distribution.size),
                    "count_conserved": bool(count_conserved),
                    "micro_weighted_mean": micro_mean,
                    "micro_weighted_std": micro_std,
                    "lod_weighted_mean": lod_mean,
                    "lod_weighted_std": lod_std,
                    "wasserstein": wasserstein,
                    "wasserstein_float64_reference": wasserstein_float64,
                    "ks": ks,
                    "trajectory_mae": trajectory_mae,
                    "sign_agreement": sign_agreement,
                    "level_sign_agreement": level_sign_agreement,
                    "approximation_bias": signed_bias,
                }
                if n_clusters == n_agents:
                    state_exact = bool(np.array_equal(micro_history[-1], massive._x))
                    trajectory_exact = bool(np.array_equal(micro_trajectory, lod_trajectory))
                    distribution_exact = bool(np.array_equal(reference_distribution, distribution))
                    reported_trajectory_exact = bool(
                        np.array_equal(
                            micro_trajectory.astype(np.float32),
                            np.asarray(result["opinion_history"], dtype=np.float32),
                        )
                    )
                    identity_exact = all(
                        (
                            state_exact,
                            trajectory_exact,
                            distribution_exact,
                            reported_trajectory_exact,
                        )
                    )
                    control = {
                        "seed": replicate_seed,
                        "m_clusters": n_clusters,
                        "state_exact_float64": state_exact,
                        "trajectory_exact_float64": trajectory_exact,
                        "distribution_exact_float32": distribution_exact,
                        "reported_trajectory_exact_float32": reported_trajectory_exact,
                        "identity_exact": identity_exact,
                        "max_abs_state_difference": float(
                            np.max(np.abs(micro_history[-1] - massive._x))
                        ),
                        "count_sum": count_sum,
                        "count_conserved": bool(count_conserved),
                    }
                    identity_controls.append(control)
                    run["identity_control"] = control
                runs.append(run)
    except Exception as exc:
        return _verdict(
            "BLOCKED",
            f"LOD execution failed: {exc}",
            capability_available=True,
            seed=master_seed,
            n_agents=n_agents,
            m_clusters=m_clusters,
            runs=runs,
            metrics={},
            limitations=[f"LOD execution failed before a complete comparison: {exc}"],
        )

    sweep_runs = [run for run in runs if run["m_clusters"] < n_agents]
    identity_exact = bool(identity_controls) and all(
        control["identity_exact"] for control in identity_controls
    )
    count_conservation = bool(runs) and all(run["count_conserved"] for run in runs)
    finite_metrics = all(
        math.isfinite(float(run[key]))
        for run in sweep_runs
        for key in (
            "wasserstein",
            "ks",
            "trajectory_mae",
            "sign_agreement",
            "level_sign_agreement",
        )
    )
    max_w1 = max((float(run["wasserstein"]) for run in sweep_runs), default=None)
    min_sign = min((float(run["sign_agreement"]) for run in sweep_runs), default=None)
    mean_w1 = _mean([float(run["wasserstein"]) for run in sweep_runs])
    mean_trajectory_mae = _mean([float(run["trajectory_mae"]) for run in sweep_runs])
    max_trajectory_mae = max((float(run["trajectory_mae"]) for run in sweep_runs), default=None)
    approximation_bias = {
        "definition": "signed LOD-minus-micro error, averaged equally over M<N runs and seeds",
        "n_runs": len(sweep_runs),
        "mean": _mean([run["approximation_bias"]["mean"] for run in sweep_runs]),
        "std": _mean([run["approximation_bias"]["std"] for run in sweep_runs]),
        "trajectory_mae": mean_trajectory_mae,
        "wasserstein": mean_w1,
        "ks": _mean([float(run["ks"]) for run in sweep_runs]),
        "max_wasserstein": max_w1,
        "min_sign_agreement": min_sign,
    }
    identity_control = {
        "n_controls": len(identity_controls),
        "all_exact": identity_exact,
        "max_abs_state_difference": max(
            (control["max_abs_state_difference"] for control in identity_controls), default=None
        ),
        "seeds": [control["seed"] for control in identity_controls],
    }
    metrics = {
        "identity_exact": identity_exact,
        "count_conservation": count_conservation,
        "n_identity_controls": len(identity_controls),
        "n_sweep_runs": len(sweep_runs),
        "max_wasserstein": max_w1,
        "mean_wasserstein": mean_w1,
        "min_sign_agreement": min_sign,
        "mean_trajectory_mae": mean_trajectory_mae,
        "max_trajectory_mae": max_trajectory_mae,
        "approximation_bias": approximation_bias,
    }
    thresholds = {
        "max_wasserstein": max_wasserstein,
        "min_sign_agreement": min_sign_agreement,
    }
    if not identity_exact:
        status = "FAIL"
        reason = "M=N identity control is not exact"
    elif not count_conservation:
        status = "FAIL"
        reason = "LOD cluster counts do not conserve the micro population"
    elif not finite_metrics:
        status = "FAIL"
        reason = "LOD produced non-finite distribution or trajectory metrics"
    elif max_w1 is None or min_sign is None:
        status = "BLOCKED"
        reason = "LOD sweep produced no metrics"
    elif max_w1 > max_wasserstein or min_sign < min_sign_agreement:
        status = "FAIL"
        reason = "LOD sweep exceeded the preregistered Wasserstein or sign-agreement threshold"
    else:
        status = "PASS"
        reason = "M=N identity is exact and all M<N LOD runs meet the configured thresholds"

    return _verdict(
        status,
        reason,
        capability_available=True,
        seed=master_seed,
        seeds=seeds,
        n_agents=n_agents,
        m_clusters=m_clusters,
        sweep_clusters=sweep_clusters,
        steps=steps,
        coupling=coupling,
        dt=dt,
        identity_control=identity_control,
        identity_exact=identity_exact,
        count_conservation=count_conservation,
        thresholds=thresholds,
        runs=runs,
        approximation_bias=approximation_bias,
        metrics=metrics,
        limitations=[
            "M<N uses k-means state aggregation, count-weighted theta, and row-normalised micro-adjacency aggregation; it is synthetic simulation evidence.",
            "Wasserstein/KS use the MassiveSimEngine float32-reported distribution and a float32-cast micro reference; float64 state identity is checked separately.",
            "Approximation bias includes clustering and collapsed-topology effects and must not be interpreted as real-world forecast error.",
        ],
    )


def _restore_exact_polarization(values: np.ndarray, target: float) -> np.ndarray:
    """Rescale a bounded latent vector while preserving its standardized shape."""
    array = np.asarray(values, dtype=np.float64).ravel()
    if array.size == 0 or not np.all(np.isfinite(array)):
        raise ValueError("initial opinions must be non-empty and finite")
    if not math.isfinite(target) or target < 0.0:
        raise ValueError("target polarization must be finite and non-negative")
    if np.isclose(float(np.std(array)), target, rtol=0.0, atol=1e-12):
        return array.copy()
    centered = array - float(np.mean(array))
    if float(np.std(centered)) <= np.finfo(np.float64).eps:
        raise ValueError("cannot restore polarization of a constant latent vector")

    def achieved(scale: float) -> float:
        return float(np.std(np.clip(centered * scale, -1.0, 1.0)))

    low, high = 0.0, 1.0
    while achieved(high) < target and high < 1e12:
        high *= 2.0
    if achieved(high) < target:
        raise ValueError("target polarization is infeasible for the aggregated latent vector")
    for _ in range(100):
        middle = (low + high) / 2.0
        if achieved(middle) < target:
            low = middle
        else:
            high = middle
    restored = np.clip(centered * high, -1.0, 1.0)
    if not np.isclose(float(np.std(restored)), target, rtol=0.0, atol=1e-10):
        raise RuntimeError("failed to restore exact aggregate day-0 polarization")
    return restored


def _balanced_opinion_clusters(initial: np.ndarray, n_clusters: int) -> np.ndarray:
    """Deterministic contiguous clusters, with singleton identity when M=N."""
    n_agents = initial.size
    if n_clusters == n_agents:
        return np.arange(n_agents, dtype=np.int64)
    if not 1 <= n_clusters < n_agents:
        raise ValueError("compressed cluster count must satisfy 1 <= M < N")
    order = np.argsort(initial, kind="stable")
    labels = np.empty(n_agents, dtype=np.int64)
    labels[order] = np.minimum(np.arange(n_agents) * n_clusters // n_agents, n_clusters - 1)
    return labels


def lod_equivalence(
    base_params: Mapping[str, Any] | None,
    config: Mapping[str, Any],
    seed: int,
) -> dict[str, Any]:
    """Compare compact micro ``N`` and aggregated ``M`` opinion dynamics.

    Both sides call :func:`simulate_opinion_dynamics`, the same compact engine
    used by calibration and forecasting. ``base_params`` must be the candidate
    parameter mapping so the fidelity gate validates the calibrated model rather
    than unrelated default physics. Aggregation is performed only on the
    initial opinions: cluster means become the M initial agent opinions, while
    population counts are retained to expand final distributions. Compact
    parameters and random seed are shared. Polarization is the observable on
    both sides, with day zero explicitly pinned to the common requested value.

    ``M=N`` uses singleton clusters and must reproduce the micro trajectory and
    final distribution exactly. At least one ``M<N`` sweep is required. The
    optional ``engine_diagnostic`` runs the legacy multilayer comparison but
    never changes this gate's status. This is numerical evidence, not real-world
    mechanism validation.
    """
    settings = _section(config, "lod")
    n_agents = _integer(settings.get("n_agents", 80), "n_agents", 2)
    steps = _integer(settings.get("steps", 8), "steps", 1)
    n_seeds = _integer(settings.get("n_seeds", 3), "n_seeds", 1)
    raw_clusters = settings.get("m_clusters", [max(1, n_agents // 4), n_agents])
    if isinstance(raw_clusters, (int, np.integer)) and not isinstance(raw_clusters, bool):
        raw_clusters = [raw_clusters]
    if not isinstance(raw_clusters, Sequence) or isinstance(raw_clusters, (str, bytes)):
        raise ValueError("lod.m_clusters must be an integer or a sequence of integers")
    m_clusters: list[int] = []
    for raw in raw_clusters:
        value = _integer(raw, "m_clusters", 1)
        if value > n_agents:
            raise ValueError(f"m_clusters values must be <= n_agents ({n_agents})")
        if value not in m_clusters:
            m_clusters.append(value)
    if n_agents not in m_clusters:
        m_clusters.append(n_agents)
    sweep_clusters = [value for value in m_clusters if value < n_agents]
    if not sweep_clusters:
        return _verdict(
            "BLOCKED",
            "LOD equivalence requires at least one M<N sweep in addition to the M=N control",
            n_agents=n_agents,
            m_clusters=m_clusters,
            metrics={},
        )

    max_wasserstein = _finite_float(settings.get("max_wasserstein", 0.05), "max_wasserstein")
    min_sign_agreement = _finite_float(
        settings.get("min_sign_agreement", 0.90), "min_sign_agreement"
    )
    max_polarization_error = _finite_float(
        settings.get("max_polarization_error", 0.10), "max_polarization_error"
    )
    if max_wasserstein < 0.0 or max_polarization_error < 0.0:
        raise ValueError("LOD maximum errors must be non-negative")
    if not 0.0 <= min_sign_agreement <= 1.0:
        raise ValueError("min_sign_agreement must lie in [0, 1]")
    initial_polarization = _finite_float(
        settings.get("initial_polarization", 0.35), "initial_polarization"
    )
    if not 0.0 <= initial_polarization <= 1.0:
        raise ValueError("initial_polarization must lie in [0, 1]")
    physics = _base_parameters(base_params) if base_params is not None else {}
    sigma = _finite_float(physics.get("sigma", settings.get("sigma", 0.05)), "sigma")
    epsilon = _finite_float(physics.get("epsilon", settings.get("epsilon", 0.25)), "epsilon")
    lambda_social = _finite_float(
        physics.get("lambda_social", settings.get("lambda_social", 0.5)), "lambda_social"
    )
    eta = _finite_float(settings.get("eta", 0.1), "eta")
    if sigma < 0.0 or epsilon <= 0.0 or not 0.0 <= lambda_social <= 1.0 or eta <= 0.0:
        raise ValueError("require sigma >= 0, epsilon > 0, lambda_social in [0, 1], eta > 0")
    sign_tolerance = _finite_float(settings.get("sign_tolerance", 1e-12), "sign_tolerance")
    if sign_tolerance < 0.0:
        raise ValueError("sign_tolerance must be non-negative")
    master_seed = _integer(seed, "seed", 0)
    seeds = [master_seed] + [
        _derive_seed(master_seed, "lod_replicate", str(index)) for index in range(1, n_seeds)
    ]

    # Use the forecasting initializer to guarantee the same exact day-zero
    # polarization convention as the calibration/forecasting compact family.
    from massive.core.validation_lab.forecasting import initial_opinions_from_p

    runs: list[dict[str, Any]] = []
    identity_controls: list[dict[str, Any]] = []
    try:
        for replicate_seed in seeds:
            initial_seed = _derive_seed(master_seed, "lod_initial", str(replicate_seed))
            noise_seed = _derive_seed(master_seed, "lod_noise", str(replicate_seed))
            micro_initial = initial_opinions_from_p(
                initial_polarization, n_agents=n_agents, seed=initial_seed
            )
            micro_trajectory, micro_final = simulate_opinion_dynamics(
                sigma=sigma,
                epsilon=epsilon,
                lambda_social=lambda_social,
                n_agents=n_agents,
                n_steps=steps,
                initial_opinions=micro_initial,
                seed=noise_seed,
                eta=eta,
            )
            micro_trajectory = np.asarray(micro_trajectory, dtype=np.float64)
            micro_final = np.asarray(micro_final, dtype=np.float64)
            expected_shape = (steps + 1,)
            if micro_trajectory.shape != expected_shape or micro_final.shape != (n_agents,):
                raise RuntimeError("compact micro simulator returned unexpected shapes")
            if not np.all(np.isfinite(micro_trajectory)) or not np.all(np.isfinite(micro_final)):
                raise FloatingPointError("compact micro simulator returned non-finite values")
            if not np.isclose(
                float(micro_trajectory[0]), initial_polarization, rtol=0.0, atol=1e-10
            ):
                raise RuntimeError("compact micro simulator did not preserve day-0 polarization")
            micro_mean = float(np.mean(micro_final))
            micro_std = float(np.std(micro_final))

            for n_clusters in m_clusters:
                labels = _balanced_opinion_clusters(micro_initial, n_clusters)
                counts = np.bincount(labels, minlength=n_clusters).astype(np.int64)
                cluster_initial = (
                    np.bincount(labels, weights=micro_initial, minlength=n_clusters) / counts
                )
                cluster_initial = _restore_exact_polarization(cluster_initial, initial_polarization)
                aggregate_trajectory, aggregate_final = simulate_opinion_dynamics(
                    sigma=sigma,
                    epsilon=epsilon,
                    lambda_social=lambda_social,
                    n_agents=n_clusters,
                    n_steps=steps,
                    initial_opinions=cluster_initial,
                    seed=noise_seed,
                    eta=eta,
                )
                aggregate_trajectory = np.asarray(aggregate_trajectory, dtype=np.float64)
                aggregate_final = np.asarray(aggregate_final, dtype=np.float64)
                if aggregate_trajectory.shape != expected_shape or aggregate_final.shape != (
                    n_clusters,
                ):
                    raise RuntimeError("compact aggregate simulator returned unexpected shapes")
                if not np.all(np.isfinite(aggregate_trajectory)) or not np.all(
                    np.isfinite(aggregate_final)
                ):
                    raise FloatingPointError(
                        "compact aggregate simulator returned non-finite values"
                    )
                if not np.isclose(
                    float(aggregate_trajectory[0]), initial_polarization, rtol=0.0, atol=1e-10
                ):
                    raise RuntimeError(
                        "compact aggregate simulator did not preserve day-0 polarization"
                    )
                distribution = np.repeat(aggregate_final, counts)
                count_sum = int(counts.sum())
                count_conserved = count_sum == n_agents and distribution.size == n_agents
                lod_mean, lod_std = _weighted_mean_std(aggregate_final, counts)
                wasserstein = float(wasserstein_distance(micro_final, distribution))
                ks = float(ks_2samp(micro_final, distribution).statistic)
                polarization_mae = float(np.mean(np.abs(micro_trajectory - aggregate_trajectory)))
                sign_agreement = _trajectory_direction_sign_agreement(
                    micro_trajectory, aggregate_trajectory, sign_tolerance
                )
                level_sign_agreement = _trajectory_sign_agreement(
                    micro_trajectory, aggregate_trajectory, sign_tolerance
                )
                day_zero_exact = bool(
                    np.isclose(
                        float(micro_trajectory[0]),
                        float(aggregate_trajectory[0]),
                        rtol=0.0,
                        atol=1e-10,
                    )
                    and np.isclose(
                        float(micro_trajectory[0]), initial_polarization, rtol=0.0, atol=1e-10
                    )
                    and np.isclose(
                        float(aggregate_trajectory[0]), initial_polarization, rtol=0.0, atol=1e-10
                    )
                )
                run = {
                    "seed": replicate_seed,
                    "m_clusters": n_clusters,
                    "compression_ratio": float(n_agents / n_clusters),
                    "count_sum": count_sum,
                    "distribution_size": int(distribution.size),
                    "count_conserved": bool(count_conserved),
                    "day_zero_polarization": float(micro_trajectory[0]),
                    "aggregate_day_zero_polarization": float(aggregate_trajectory[0]),
                    "micro_simulator_day_zero": float(micro_trajectory[0]),
                    "aggregate_simulator_day_zero": float(aggregate_trajectory[0]),
                    "day_zero_polarization_exact": day_zero_exact,
                    "micro_weighted_mean": micro_mean,
                    "micro_weighted_std": micro_std,
                    "lod_weighted_mean": lod_mean,
                    "lod_weighted_std": lod_std,
                    "micro_polarization_trajectory": micro_trajectory.tolist(),
                    "lod_polarization_trajectory": aggregate_trajectory.tolist(),
                    "polarization_mae": polarization_mae,
                    "max_polarization_error": float(
                        np.max(np.abs(micro_trajectory - aggregate_trajectory))
                    ),
                    "wasserstein": wasserstein,
                    "ks": ks,
                    "trajectory_mae": polarization_mae,
                    "sign_agreement": sign_agreement,
                    "level_sign_agreement": level_sign_agreement,
                    "approximation_bias": {
                        "mean": lod_mean - micro_mean,
                        "std": lod_std - micro_std,
                        "trajectory_mae": polarization_mae,
                        "wasserstein": wasserstein,
                        "ks": ks,
                    },
                }
                if n_clusters == n_agents:
                    state_exact = bool(np.array_equal(micro_final, aggregate_final))
                    trajectory_exact = bool(np.array_equal(micro_trajectory, aggregate_trajectory))
                    distribution_exact = bool(np.array_equal(micro_final, distribution))
                    control = {
                        "seed": replicate_seed,
                        "m_clusters": n_clusters,
                        "state_exact_float64": state_exact,
                        "trajectory_exact_float64": trajectory_exact,
                        "distribution_exact_float64": distribution_exact,
                        "identity_exact": state_exact and trajectory_exact and distribution_exact,
                        "max_abs_state_difference": float(
                            np.max(np.abs(micro_final - aggregate_final))
                        ),
                        "count_sum": count_sum,
                        "count_conserved": bool(count_conserved),
                    }
                    identity_controls.append(control)
                    run["identity_control"] = control
                runs.append(run)
    except Exception as exc:
        return _verdict(
            "BLOCKED",
            f"LOD execution failed: {exc}",
            capability_available=True,
            seed=master_seed,
            n_agents=n_agents,
            m_clusters=m_clusters,
            runs=runs,
            metrics={},
            limitations=[f"LOD execution failed before a complete comparison: {exc}"],
        )

    sweep_runs = [run for run in runs if run["m_clusters"] < n_agents]
    identity_exact = bool(identity_controls) and all(
        control["identity_exact"] for control in identity_controls
    )
    count_conservation = bool(runs) and all(run["count_conserved"] for run in runs)
    day_zero_exact = bool(runs) and all(run["day_zero_polarization_exact"] for run in runs)
    finite_metrics = all(
        math.isfinite(float(run[key]))
        for run in sweep_runs
        for key in ("wasserstein", "ks", "polarization_mae", "sign_agreement")
    )
    max_w1 = max((float(run["wasserstein"]) for run in sweep_runs), default=None)
    min_sign = min((float(run["sign_agreement"]) for run in sweep_runs), default=None)
    max_polarization_mae = max(
        (float(run["max_polarization_error"]) for run in sweep_runs), default=None
    )
    mean_w1 = _mean([float(run["wasserstein"]) for run in sweep_runs])
    mean_trajectory_mae = _mean([float(run["polarization_mae"]) for run in sweep_runs])
    approximation_bias = {
        "definition": "signed compact-LOD-minus-micro error, averaged equally over M<N runs and seeds",
        "n_runs": len(sweep_runs),
        "mean": _mean([run["approximation_bias"]["mean"] for run in sweep_runs]),
        "std": _mean([run["approximation_bias"]["std"] for run in sweep_runs]),
        "trajectory_mae": mean_trajectory_mae,
        "wasserstein": mean_w1,
        "ks": _mean([float(run["ks"]) for run in sweep_runs]),
        "max_wasserstein": max_w1,
        "min_sign_agreement": min_sign,
    }
    identity_control = {
        "n_controls": len(identity_controls),
        "all_exact": identity_exact,
        "max_abs_state_difference": max(
            (control["max_abs_state_difference"] for control in identity_controls), default=None
        ),
        "seeds": [control["seed"] for control in identity_controls],
    }
    metrics = {
        "identity_exact": identity_exact,
        "day_zero_polarization_exact": day_zero_exact,
        "count_conservation": count_conservation,
        "n_identity_controls": len(identity_controls),
        "n_sweep_runs": len(sweep_runs),
        "max_wasserstein": max_w1,
        "mean_wasserstein": mean_w1,
        "min_sign_agreement": min_sign,
        "mean_polarization_mae": mean_trajectory_mae,
        "max_polarization_error": max_polarization_mae,
        "approximation_bias": approximation_bias,
    }
    thresholds = {
        "max_wasserstein": max_wasserstein,
        "min_sign_agreement": min_sign_agreement,
        "max_polarization_error": max_polarization_error,
    }
    if not identity_exact:
        status, reason = "FAIL", "M=N compact identity control is not exact"
    elif not day_zero_exact:
        status, reason = "FAIL", "Micro and aggregate day-zero polarization differ"
    elif not count_conservation:
        status, reason = "FAIL", "LOD cluster counts do not conserve the micro population"
    elif not finite_metrics:
        status, reason = "FAIL", "LOD produced non-finite distribution or trajectory metrics"
    elif max_w1 is None or min_sign is None or max_polarization_mae is None:
        status, reason = "BLOCKED", "LOD sweep produced no metrics"
    elif (
        max_w1 > max_wasserstein
        or min_sign < min_sign_agreement
        or max_polarization_mae > max_polarization_error
    ):
        status = "FAIL"
        reason = "Compact LOD sweep exceeded a preregistered distribution or polarization threshold"
    else:
        status = "PASS"
        reason = "Compact M=N identity is exact and all M<N runs meet the configured thresholds"

    result = _verdict(
        status,
        reason,
        capability_available=True,
        engine="simulate_opinion_dynamics",
        seed=master_seed,
        seeds=seeds,
        n_agents=n_agents,
        m_clusters=m_clusters,
        sweep_clusters=sweep_clusters,
        steps=steps,
        initial_polarization=initial_polarization,
        physics={"sigma": sigma, "epsilon": epsilon, "lambda_social": lambda_social, "eta": eta},
        physics_source="candidate" if base_params is not None else "defaults",
        identity_control=identity_control,
        identity_exact=identity_exact,
        day_zero_polarization_exact=day_zero_exact,
        count_conservation=count_conservation,
        thresholds=thresholds,
        runs=runs,
        approximation_bias=approximation_bias,
        metrics=metrics,
        limitations=[
            "Micro and aggregate sides use the calibration/forecasting compact engine with shared parameters and noise seed.",
            "Aggregation replaces each initial cluster by its count-weighted mean and expands final opinions by cluster counts; this is synthetic numerical evidence.",
            "Day-zero polarization is pinned to the shared requested observable value; within-cluster opinion heterogeneity is collapsed at later times.",
        ],
    )
    if bool(settings.get("engine_diagnostic", False)):
        diagnostic = _legacy_lod_engine_comparison(config, seed)
        diagnostic["status"] = "DIAGNOSTIC"
        diagnostic["gate"] = {"status": "DIAGNOSTIC", "reason": "Secondary diagnostic; not gated"}
        result["engine_diagnostic"] = diagnostic
    return result


def _quantization_codes(quantize_state: Any, values: np.ndarray, dimension: str) -> np.ndarray:
    if dimension == "opinion":
        state = np.column_stack([values, np.zeros_like(values)])
        return quantize_state(state)[:, 0]
    state = np.column_stack([np.zeros_like(values), values])
    return quantize_state(state)[:, 1]


def quantization_dead_zone_probe(config: Mapping[str, Any], seed: int) -> dict[str, Any]:
    """Measure uint8 dead zones for perturbations over configured ``dt_values``.

    The analytical half-bin is ``range / (2 * 255)``: ``1/255`` for bipolar
    opinion and ``1/510`` for unipolar state dimensions.  Empirically, uniform
    interior values receive ``+dt`` and ``-dt`` perturbations and the fraction
    whose uint8 code is unchanged is reported.  The analytical unchanged
    fraction for an interior uniform value is ``max(0, 1 - dt/bin_width)``.
    """
    settings = _section(config, "quantization")
    try:
        massive_module = importlib.import_module("massive_engine")
        quantize_state = massive_module.quantize_state
    except Exception as exc:
        return _verdict(
            "BLOCKED",
            f"Quantization capability is unavailable: {exc}",
            capability_available=False,
            metrics={},
            limitations=[f"Quantization capability is unavailable: {exc}"],
        )
    raw_dt = settings.get("dt_values", [0.1, 0.01, 0.001])
    if not isinstance(raw_dt, Sequence) or isinstance(raw_dt, (str, bytes)) or not raw_dt:
        raise ValueError("quantization.dt_values must be a non-empty sequence")
    dt_values = [_finite_float(value, "dt_values") for value in raw_dt]
    if any(value <= 0.0 for value in dt_values):
        raise ValueError("dt_values must be positive")
    n_samples = _integer(settings.get("n_samples", 4096), "n_samples", 1)
    master_seed = _integer(seed, "seed", 0)
    rng = np.random.default_rng(_derive_seed(master_seed, "quantization_probe"))
    dimensions = {
        "opinion": {"lower": -1.0, "upper": 1.0, "range": 2.0},
        "unipolar": {"lower": 0.0, "upper": 1.0, "range": 1.0},
    }
    half_bins = {name: float(spec["range"] / (2.0 * 255.0)) for name, spec in dimensions.items()}
    bin_widths = {name: float(spec["range"] / 255.0) for name, spec in dimensions.items()}
    rows: list[dict[str, Any]] = []
    for dt_value in dt_values:
        by_dimension: dict[str, dict[str, float]] = {}
        for name, spec in dimensions.items():
            lower, upper = spec["lower"], spec["upper"]
            if 2.0 * dt_value < spec["range"]:
                base = rng.uniform(lower + dt_value, upper - dt_value, n_samples)
            else:
                base = rng.uniform(lower, upper, n_samples)
            plus = np.clip(base + dt_value, lower, upper)
            minus = np.clip(base - dt_value, lower, upper)
            base_codes = _quantization_codes(quantize_state, base, name)
            plus_codes = _quantization_codes(quantize_state, plus, name)
            minus_codes = _quantization_codes(quantize_state, minus, name)
            unchanged = float(
                (np.mean(base_codes == plus_codes) + np.mean(base_codes == minus_codes)) / 2.0
            )
            if name == "opinion":
                reconstructed = -1.0 + base_codes.astype(np.float64) * (2.0 / 255.0)
            else:
                reconstructed = base_codes.astype(np.float64) / 255.0
            max_roundtrip_error = float(np.max(np.abs(base - reconstructed)))
            by_dimension[name] = {
                "bin_width": bin_widths[name],
                "analytical_half_bin": half_bins[name],
                "analytical_unchanged_fraction": float(max(0.0, 1.0 - dt_value / bin_widths[name])),
                "empirical_unchanged_fraction": unchanged,
                "max_roundtrip_error": max_roundtrip_error,
                "n_samples": n_samples,
                "n_perturbations": 2 * n_samples,
            }
        rows.append(
            {
                "dt": dt_value,
                "analytical_half_bin": half_bins["opinion"],
                "analytical_half_bins": half_bins,
                "empirical_unchanged_fraction": float(
                    np.mean([row["empirical_unchanged_fraction"] for row in by_dimension.values()])
                ),
                "analytical_unchanged_fraction": float(
                    np.mean([row["analytical_unchanged_fraction"] for row in by_dimension.values()])
                ),
                "sub_half_bin": bool(dt_value <= half_bins["opinion"]),
                "by_dimension": by_dimension,
            }
        )
    empirical_mean = float(np.mean([row["empirical_unchanged_fraction"] for row in rows]))
    max_roundtrip_error = max(
        row["max_roundtrip_error"] for entry in rows for row in entry["by_dimension"].values()
    )
    metrics = {
        "half_bin": half_bins["opinion"],
        "analytical_half_bins": half_bins,
        "mean_empirical_unchanged_fraction": empirical_mean,
        "max_roundtrip_error": max_roundtrip_error,
        "n_dt_values": len(rows),
    }
    dimension_passed = {
        name: all(
            float(row["by_dimension"][name]["max_roundtrip_error"]) <= float(half_bins[name]) + 1e-6
            for row in rows
        )
        for name in dimensions
    }
    metrics["max_roundtrip_error_by_dimension"] = {
        name: max(float(row["by_dimension"][name]["max_roundtrip_error"]) for row in rows)
        for name in dimensions
    }
    metrics["passed_by_dimension"] = dimension_passed
    passed = all(dimension_passed.values())
    return _verdict(
        "PASS" if passed else "FAIL",
        (
            "Quantization half-bin control passed"
            if passed
            else "Quantization round-trip exceeded a dimension-specific analytical half-bin"
        ),
        capability_available=True,
        seed=master_seed,
        method="uint8_uniform_interior_perturbation",
        analytical_half_bin=half_bins["opinion"],
        half_bin=half_bins["opinion"],
        analytical_half_bins=half_bins,
        empirical_unchanged_fraction=empirical_mean,
        dt_values=dt_values,
        probes=rows,
        metrics=metrics,
        limitations=[
            "The empirical fraction is a deterministic Monte Carlo probe over uniform interior values, not a dynamic-fidelity test.",
            "Analytical unchanged fractions assume perturbations do not clip at domain boundaries.",
        ],
    )


def assimilation_robustness(config: Mapping[str, Any], seed: int) -> dict[str, Any]:
    """Stress the optional EnKF workflow with clean, noisy and corrupted observations.

    A smooth synthetic observable and a biased synthetic model history are
    generated locally.  Observations are clean, Gaussian-noisy, or noisy with
    the configured fraction (10% by default) replaced by clipped outliers.
    ``massive_core.data_assimilation.workflow.assimilate_history_observations``
    is called for every condition with common random numbers.

    MAE is measured against the clean observable.  ``divergence`` is the
    absolute final-time error.  This is explicitly synthetic smoke evidence;
    it never counts as real-world assimilation validation.
    """
    settings = _section(config, "assimilation")
    if not bool(settings.get("enabled", True)):
        return _verdict(
            "BLOCKED",
            "Assimilation capability is disabled by configuration",
            capability_available=False,
            synthetic=True,
            data_kind="synthetic",
            metrics={},
        )
    try:
        workflow = importlib.import_module("massive_core.data_assimilation.workflow")
        assimilate = workflow.assimilate_history_observations
    except Exception as exc:
        return _verdict(
            "BLOCKED",
            f"Assimilation capability is unavailable: {exc}",
            capability_available=False,
            synthetic=True,
            data_kind="synthetic",
            metrics={},
            limitations=[f"Assimilation capability is unavailable: {exc}"],
        )

    n_steps = _integer(settings.get("n_steps", 30), "n_steps", 2)
    n_ensemble = _integer(settings.get("n_ensemble", 40), "n_ensemble", 2)
    observation_variance = _finite_float(
        settings.get("observation_variance", 0.0009), "observation_variance"
    )
    noise_std = _finite_float(settings.get("noise_std", 0.03), "noise_std")
    corrupt_fraction = _finite_float(settings.get("corrupt_fraction", 0.10), "corrupt_fraction")
    ensemble_spread = _finite_float(settings.get("ensemble_spread", 0.03), "ensemble_spread")
    model_bias = _finite_float(settings.get("model_bias", 0.08), "model_bias")
    require_corruption_divergence = bool(settings.get("require_corruption_divergence", True))
    corruption_magnitude = _finite_float(
        settings.get("corruption_magnitude", max(0.5, 10.0 * noise_std)),
        "corruption_magnitude",
    )
    if observation_variance <= 0.0:
        raise ValueError("observation_variance must be positive")
    if noise_std < 0.0:
        raise ValueError("noise_std must be non-negative")
    if not 0.0 <= corrupt_fraction < 1.0:
        raise ValueError("corrupt_fraction must lie in [0, 1)")
    if ensemble_spread < 0.0:
        raise ValueError("ensemble_spread must be non-negative")
    if corruption_magnitude <= 0.0:
        raise ValueError("corruption_magnitude must be positive")
    master_seed = _integer(seed, "seed", 0)

    time = np.linspace(0.0, 1.0, n_steps, dtype=np.float64)
    offset = _finite_float(settings.get("offset", 0.15), "offset")
    drift = _finite_float(settings.get("drift", 0.20), "drift")
    amplitude = _finite_float(settings.get("amplitude", 0.10), "amplitude")
    cycles = _finite_float(settings.get("cycles", 1.0), "cycles")
    phase = _finite_float(settings.get("phase", 0.0), "phase")
    clean = np.clip(
        offset + drift * time + amplitude * np.sin(2.0 * np.pi * cycles * time + phase), -1.0, 1.0
    )
    model_history = np.clip(clean + model_bias, -1.0, 1.0)
    history = [{"opinion": float(value)} for value in model_history]
    rng = np.random.default_rng(_derive_seed(master_seed, "assimilation_observations"))
    noisy = clean + rng.normal(0.0, noise_std, size=n_steps)
    noisy = np.clip(noisy, -1.0, 1.0)
    corrupt = noisy.copy()
    observable_steps = np.arange(1, n_steps, dtype=np.int64)
    n_corrupt = int(round(corrupt_fraction * observable_steps.size))
    if corrupt_fraction > 0.0 and observable_steps.size:
        n_corrupt = max(1, n_corrupt)
    n_corrupt = min(n_corrupt, observable_steps.size)
    corrupt_indices = (
        np.sort(rng.choice(observable_steps, size=n_corrupt, replace=False))
        if n_corrupt
        else np.array([], dtype=np.int64)
    )
    if corrupt_indices.size:
        directions = rng.choice(np.array([-1.0, 1.0]), size=corrupt_indices.size)
        corrupt[corrupt_indices] = np.clip(
            clean[corrupt_indices] + directions * corruption_magnitude, -1.0, 1.0
        )
    conditions = {"clean": clean, "noisy": noisy, "corrupt": corrupt}
    baseline_mae = float(np.mean(np.abs(model_history - clean)))
    baseline_final_divergence = float(abs(model_history[-1] - clean[-1]))
    condition_results: dict[str, dict[str, Any]] = {}
    try:
        for name, observations in conditions.items():
            result = assimilate(
                history,
                {int(step): float(observations[step]) for step in observable_steps},
                observation_variance=observation_variance,
                n_ensemble=n_ensemble,
                ensemble_spread=ensemble_spread,
                seed=master_seed,
            )
            assimilated = np.asarray(result.assimilated_mean, dtype=np.float64)
            if assimilated.shape != (n_steps, 1):
                raise RuntimeError(
                    f"assimilation returned shape {assimilated.shape}; expected {(n_steps, 1)}"
                )
            if not np.all(np.isfinite(assimilated)):
                raise FloatingPointError("assimilation returned non-finite values")
            estimate = assimilated[:, 0]
            mae = float(np.mean(np.abs(estimate - clean)))
            final_divergence = float(abs(estimate[-1] - clean[-1]))
            condition_results[name] = {
                "mae": mae,
                "divergence": final_divergence,
                "final_divergence": final_divergence,
                "max_divergence": float(np.max(np.abs(estimate - clean))),
                "mae_vs_observations": float(np.mean(np.abs(estimate - observations))),
                "improvement_over_baseline_mae": baseline_mae - mae,
                "observation_steps": [int(step) for step in result.observation_steps],
                "n_corrupt_observations": n_corrupt if name == "corrupt" else 0,
            }
    except Exception as exc:
        return _verdict(
            "BLOCKED",
            f"Assimilation workflow failed: {exc}",
            capability_available=True,
            synthetic=True,
            data_kind="synthetic",
            seed=master_seed,
            conditions=condition_results,
            metrics={},
            limitations=[f"Assimilation workflow failed: {exc}"],
        )

    clean_improves = condition_results["clean"]["mae"] < baseline_mae
    noisy_improves = condition_results["noisy"]["mae"] < baseline_mae
    corruption_increases_divergence = (
        condition_results["corrupt"]["final_divergence"]
        > condition_results["clean"]["final_divergence"]
    )
    corruption_gate_required = bool(require_corruption_divergence and n_corrupt > 0)
    passed = (
        clean_improves
        and noisy_improves
        and (not corruption_gate_required or corruption_increases_divergence)
    )
    if passed:
        reason = (
            "Synthetic clean/noisy assimilation improves and configured corruption "
            "worsens final divergence"
        )
    elif not corruption_gate_required or corruption_increases_divergence:
        reason = "Synthetic clean/noisy assimilation did not improve over the biased model history"
    else:
        reason = "Synthetic corruption did not worsen final divergence as required"
    metrics = {
        "baseline_mae": baseline_mae,
        "baseline_final_divergence": baseline_final_divergence,
        "clean_mae": condition_results["clean"]["mae"],
        "noisy_mae": condition_results["noisy"]["mae"],
        "corrupt_mae": condition_results["corrupt"]["mae"],
        "clean_divergence": condition_results["clean"]["divergence"],
        "noisy_divergence": condition_results["noisy"]["divergence"],
        "corrupt_divergence": condition_results["corrupt"]["divergence"],
        "clean_improves": clean_improves,
        "noisy_improves": noisy_improves,
        "corruption_increases_final_divergence": corruption_increases_divergence,
        "corruption_gate_required": corruption_gate_required,
    }
    return _verdict(
        "PASS" if passed else "FAIL",
        reason,
        capability_available=True,
        synthetic=True,
        data_kind="synthetic",
        seed=master_seed,
        observable={
            "name": "opinion",
            "units": "bipolar opinion",
            "n_steps": n_steps,
            "clean_values": clean.tolist(),
            "model_history": model_history.tolist(),
        },
        config={
            "n_ensemble": n_ensemble,
            "observation_variance": observation_variance,
            "noise_std": noise_std,
            "corrupt_fraction": corrupt_fraction,
            "corruption_magnitude": corruption_magnitude,
            "require_corruption_divergence": require_corruption_divergence,
            "ensemble_spread": ensemble_spread,
            "model_bias": model_bias,
        },
        corrupt_indices=corrupt_indices.tolist(),
        baseline={"mae": baseline_mae, "final_divergence": baseline_final_divergence},
        conditions=condition_results,
        metrics=metrics,
        limitations=[
            "All observations and the model history are synthetic; this is a capability/stress probe only.",
            "Corruption is injected at deterministic randomly selected observation steps and is not real-world evidence.",
        ],
    )


def _normalise_expected_sign(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("expected_sign must be a direction, not a boolean")
    if isinstance(value, (int, float, np.integer, np.floating)):
        number = _finite_float(value, "expected_sign")
        if number > 0:
            return 1
        if number < 0:
            return -1
        return 0
    text = str(value).strip().lower()
    mapping = {
        "+": 1,
        "positive": 1,
        "increase": 1,
        "increases": 1,
        "up": 1,
        "1": 1,
        "-": -1,
        "negative": -1,
        "decrease": -1,
        "decreases": -1,
        "down": -1,
        "-1": -1,
        "0": 0,
        "zero": 0,
        "none": 0,
        "no change": 0,
        "no_change": 0,
    }
    if text not in mapping:
        raise ValueError(f"unsupported expected_sign: {value!r}")
    return mapping[text]


def _count_value(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if not math.isfinite(number) or number < 1 or not number.is_integer():
        raise ValueError(f"{name} must be a positive integer")
    return int(number)


def _is_synthetic_experiment(row: Mapping[str, Any]) -> bool:
    for key in ("synthetic", "is_synthetic", "test_only"):
        if key in row:
            value = row[key]
            if isinstance(value, str):
                if value.strip().lower() in {"true", "yes", "1"}:
                    return True
            elif bool(value):
                return True
    for key in ("data_kind", "source_type"):
        value = str(row.get(key, "")).strip().lower()
        if value and any(marker in value for marker in _SYNTHETIC_MARKERS):
            return True
    source = str(row.get("source", "")).strip()
    license_text = str(row.get("license", "")).strip()
    if source.lower() in _PLACEHOLDER_SOURCES:
        return True
    source_text = source.lower()
    license_text = license_text.lower()
    return any(marker in source_text for marker in _SYNTHETIC_MARKERS) or any(
        marker in license_text for marker in _SYNTHETIC_MARKERS
    )


def _is_placeholder_metadata(value: Any) -> bool:
    text = str(value).strip().lower()
    if text in _PLACEHOLDER_SOURCES or len(text) < 2:
        return True
    return len(set(text)) == 1 or any(marker in text for marker in _SYNTHETIC_MARKERS)


def _verifiable_reference(row: Mapping[str, Any]) -> str | None:
    """Return a syntactically verifiable DOI or HTTP(S) research locator."""
    candidates = [row.get(field) for field in ("doi_or_url", "doi", "url", "source")]
    for raw in candidates:
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)", "", text, flags=re.I)
        if re.fullmatch(r"10\.\d{4,9}/\S+", doi):
            return doi
        parsed = urlparse(text)
        if (
            parsed.scheme.lower() in {"http", "https"}
            and parsed.hostname
            and "." in parsed.hostname
        ):
            return text
    return None


def _declared_real_status(row: Mapping[str, Any]) -> tuple[bool, str | None]:
    status = str(row.get("status", "")).strip().lower().replace("-", "_").replace(" ", "_")
    if status in {"real", "empirical", "observed"}:
        return True, None
    if status in {"synthetic", "test_only", "fixture", "mock", "dummy", "generated"}:
        return False, None
    return False, f"status must explicitly declare real or synthetic, got {row.get('status')!r}"


def _effect_size_and_ci(
    control_mean: float,
    treatment_mean: float,
    n_control: int,
    n_treatment: int,
    control_std: float | None,
    treatment_std: float | None,
) -> dict[str, Any]:
    difference = float(treatment_mean - control_mean)
    result: dict[str, Any] = {
        "difference": difference,
        "hedges_g": None,
        "ci_lower": None,
        "ci_upper": None,
        "ci_95": [None, None],
        "hedges_g_ci_lower": None,
        "hedges_g_ci_upper": None,
        "hedges_g_ci_95": [None, None],
        "variance_assumption": "unavailable",
        "effect_size_identified": False,
        "difference_ci_identified": False,
    }
    degrees_freedom = n_control + n_treatment - 2
    if control_std is not None and treatment_std is not None:
        variance_control = control_std**2
        variance_treatment = treatment_std**2
        assumption = "reported_sample_std"
    elif (
        control_std is None
        and treatment_std is None
        and 0.0 <= control_mean <= 1.0
        and 0.0 <= treatment_mean <= 1.0
    ):
        # Binary/proportion outcomes identify their variance from the mean.
        # This is labelled explicitly and is never used for unbounded outcomes.
        variance_control = control_mean * (1.0 - control_mean)
        variance_treatment = treatment_mean * (1.0 - treatment_mean)
        if n_control > 1:
            variance_control *= n_control / (n_control - 1.0)
        if n_treatment > 1:
            variance_treatment *= n_treatment / (n_treatment - 1.0)
        assumption = "bernoulli_from_means"
    else:
        result["effect_size_reason"] = (
            "group standard deviations are absent and means are not bounded proportions"
        )
        return result

    result["variance_assumption"] = assumption
    if degrees_freedom <= 0:
        result["effect_size_reason"] = (
            "at least three total observations are required for a pooled variance"
        )
        return result
    pooled_variance = (
        (n_control - 1) * variance_control + (n_treatment - 1) * variance_treatment
    ) / degrees_freedom
    pooled_std = math.sqrt(max(pooled_variance, 0.0))
    standard_error = pooled_std * math.sqrt(1.0 / n_control + 1.0 / n_treatment)
    if standard_error > 0.0:
        critical = float(student_t.ppf(0.975, degrees_freedom))
        lower = difference - critical * standard_error
        upper = difference + critical * standard_error
        result.update(
            {
                "ci_lower": float(lower),
                "ci_upper": float(upper),
                "ci_95": [float(lower), float(upper)],
                "difference_ci_identified": True,
            }
        )
    if degrees_freedom >= 2 and pooled_std > 0.0:
        log_correction = (
            math.lgamma(degrees_freedom / 2.0)
            - 0.5 * math.log(degrees_freedom / 2.0)
            - math.lgamma((degrees_freedom - 1.0) / 2.0)
        )
        correction = math.exp(log_correction)
        hedges_g = float(difference / pooled_std * correction)
        hedges_se = correction * math.sqrt(
            (n_control + n_treatment) / (n_control * n_treatment)
            + hedges_g**2 / (2.0 * degrees_freedom)
        )
        g_lower = hedges_g - 1.96 * hedges_se
        g_upper = hedges_g + 1.96 * hedges_se
        result.update(
            {
                "hedges_g": hedges_g,
                "hedges_g_ci_lower": float(g_lower),
                "hedges_g_ci_upper": float(g_upper),
                "hedges_g_ci_95": [float(g_lower), float(g_upper)],
                "small_sample_correction": float(correction),
                "effect_size_identified": True,
            }
        )
    else:
        result["effect_size_reason"] = (
            "Hedges g is undefined for zero pooled variance or insufficient degrees of freedom"
        )
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON constant is not allowed: {value}")


def _load_registry(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw = path.read_bytes()
    provenance = {
        "path": str(path),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "format": path.suffix.lower() or "unknown",
    }
    if path.suffix.lower() == ".json":
        payload = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_json_constant)
        if isinstance(payload, Mapping):
            rows = payload.get("experiments", payload.get("rows", payload.get("data")))
        else:
            rows = payload
        if not isinstance(rows, list):
            raise ValueError("JSON registry must be a list or contain an experiments/rows list")
        provenance["format"] = "json"
        return rows, provenance
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            return [], provenance
        reader.fieldnames = [field.strip() for field in reader.fieldnames]
        rows = list(reader)
    provenance["format"] = "csv"
    return rows, provenance


def _registry_numbers_match(left: Any, right: Any) -> bool:
    try:
        return math.isclose(float(left), float(right), rel_tol=1e-12, abs_tol=1e-12)
    except (TypeError, ValueError):
        return False


def evaluate_experiment_provenance(
    path: str | Path,
    registry_path: str | Path | None = None,
) -> dict[str, Any]:
    """Audit curated experiment provenance and optionally bind it to a registry."""

    provenance_path = Path(path)
    base: dict[str, Any] = {
        "path": str(provenance_path),
        "sha256": None,
        "format": "json",
        "registry_path": str(registry_path) if registry_path is not None else None,
    }
    try:
        raw = provenance_path.read_bytes()
        payload = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_json_constant)
        base["sha256"] = hashlib.sha256(raw).hexdigest()
    except Exception as exc:
        return _verdict(
            "BLOCKED",
            f"Experiment provenance could not be loaded: {exc}",
            **base,
            errors=[str(exc)],
            metrics={"n_sources": 0, "n_experiments": 0},
        )

    errors: list[str] = []
    if not isinstance(payload, Mapping):
        return _verdict(
            "BLOCKED",
            "Experiment provenance must be a JSON object",
            **base,
            errors=["provenance root must be an object"],
            metrics={"n_sources": 0, "n_experiments": 0},
        )

    required_top = {"schema_version", "registry", "sources", "experiments"}
    missing_top = sorted(required_top - set(payload))
    if missing_top:
        errors.append("missing top-level fields: " + ", ".join(missing_top))
    sources = payload.get("sources")
    experiments = payload.get("experiments")
    if not isinstance(sources, Mapping) or not sources:
        errors.append("sources must be a non-empty object")
        sources = {}
    if not isinstance(experiments, Mapping) or not experiments:
        errors.append("experiments must be a non-empty object")
        experiments = {}

    source_fields = ("citation", "doi_or_url", "license", "license_evidence")
    for source_id, source in sorted(sources.items()):
        if not isinstance(source, Mapping):
            errors.append(f"source {source_id!r} must be an object")
            continue
        missing = [field for field in source_fields if field not in source]
        if missing:
            errors.append(f"source {source_id!r} is missing: {', '.join(missing)}")
            continue
        for field in source_fields:
            value = source.get(field)
            if not isinstance(value, str) or _is_placeholder_metadata(value):
                errors.append(f"source {source_id!r} has placeholder {field}")
        if _verifiable_reference({"doi_or_url": source.get("doi_or_url")}) is None:
            errors.append(f"source {source_id!r} has no verifiable DOI/HTTP(S) locator")

    experiment_fields = (
        "source_id",
        "design",
        "control",
        "treatment",
        "outcome",
        "effect_size_metric",
        "evidence_location",
        "evidence",
        "sample_size_notes",
        "extraction_notes",
        "extracted_values",
    )
    for experiment_id, experiment in sorted(experiments.items()):
        if not isinstance(experiment, Mapping):
            errors.append(f"experiment {experiment_id!r} must be an object")
            continue
        missing = [field for field in experiment_fields if field not in experiment]
        if missing:
            errors.append(f"experiment {experiment_id!r} is missing: {', '.join(missing)}")
            continue
        source_id = experiment.get("source_id")
        if not isinstance(source_id, str) or source_id not in sources:
            errors.append(f"experiment {experiment_id!r} references unknown source {source_id!r}")
        for field in experiment_fields:
            if field in {"source_id", "extracted_values"}:
                continue
            value = experiment.get(field)
            if not isinstance(value, str) or _is_placeholder_metadata(value):
                errors.append(f"experiment {experiment_id!r} has placeholder {field}")
        extracted = experiment.get("extracted_values")
        if not isinstance(extracted, Mapping):
            errors.append(f"experiment {experiment_id!r} extracted_values must be an object")
            continue
        required_values = (
            "control_mean",
            "treatment_mean",
            "n_control",
            "n_treatment",
            "effect_size",
            "sample_size",
        )
        missing_values = [field for field in required_values if field not in extracted]
        if missing_values:
            errors.append(
                f"experiment {experiment_id!r} extracted_values is missing: "
                + ", ".join(missing_values)
            )

    registry_rows: list[dict[str, Any]] = []
    registry_hash: str | None = None
    if registry_path is not None:
        try:
            registry_rows, registry_provenance = _load_registry(Path(registry_path))
            registry_hash = registry_provenance.get("sha256")
            base["registry_sha256"] = registry_hash
        except Exception as exc:
            errors.append(f"registry could not be loaded for provenance binding: {exc}")
        else:
            if not registry_rows:
                errors.append("registry has no experiment rows")

    if registry_rows:
        by_id: dict[str, dict[str, Any]] = {}
        for index, row in enumerate(registry_rows, start=1):
            if not isinstance(row, Mapping):
                errors.append(f"registry row {index} must be an object")
                continue
            experiment_id = str(row.get("experiment_id", "")).strip()
            if not experiment_id:
                errors.append(f"registry row {index} has no experiment_id")
                continue
            if experiment_id in by_id:
                errors.append(f"duplicate registry experiment_id {experiment_id!r}")
                continue
            by_id[experiment_id] = row
        provenance_ids = {str(key) for key in experiments}
        registry_ids = set(by_id)
        for experiment_id in sorted(registry_ids - provenance_ids):
            errors.append(f"registry experiment {experiment_id!r} has no provenance entry")
        for experiment_id in sorted(provenance_ids - registry_ids):
            errors.append(f"provenance experiment {experiment_id!r} has no registry row")
        for experiment_id in sorted(registry_ids & provenance_ids):
            row = by_id[experiment_id]
            experiment = experiments.get(experiment_id)
            if not isinstance(experiment, Mapping):
                continue
            source_id = experiment.get("source_id")
            if not isinstance(source_id, str):
                continue
            source = sources.get(source_id, {})
            if not isinstance(source, Mapping):
                continue
            if str(row.get("license", "")).strip() != str(source.get("license", "")).strip():
                errors.append(f"experiment {experiment_id!r} license disagrees with provenance")
            if str(row.get("provenance_id", "")).strip() != experiment_id:
                errors.append(
                    f"experiment {experiment_id!r} provenance_id disagrees with provenance"
                )
            if (
                str(row.get("effect_size_metric", "")).strip()
                != str(experiment.get("effect_size_metric", "")).strip()
            ):
                errors.append(
                    f"experiment {experiment_id!r} effect_size_metric disagrees with provenance"
                )
            row_reference = str(row.get("doi_or_url", "")).strip()
            source_reference = str(source.get("doi_or_url", "")).strip()
            if row_reference != source_reference:
                errors.append(f"experiment {experiment_id!r} locator disagrees with provenance")
            extracted = experiment.get("extracted_values", {})
            if not isinstance(extracted, Mapping):
                continue
            for field in (
                "control_mean",
                "treatment_mean",
                "n_control",
                "n_treatment",
                "effect_size",
                "sample_size",
            ):
                if field not in extracted or not _registry_numbers_match(
                    row.get(field), extracted[field]
                ):
                    errors.append(f"experiment {experiment_id!r} {field} disagrees with provenance")

    metrics = {
        "n_sources": len(sources),
        "n_experiments": len(experiments),
        "n_registry_rows": len(registry_rows),
        "n_errors": len(errors),
    }
    if errors:
        return _verdict(
            "BLOCKED",
            f"Experiment provenance audit failed with {len(errors)} error(s)",
            **base,
            errors=errors,
            metrics=metrics,
        )
    return _verdict(
        "PASS",
        "Experiment provenance is complete and bound to the registry",
        **base,
        errors=[],
        metrics=metrics,
    )


def evaluate_experiment_registry(
    path: str | Path,
    min_experiments: int = 10,
    min_sign_accuracy: float = 0.7,
    provenance_path: str | Path | None = None,
) -> dict[str, Any]:
    """Audit a CSV/JSON experiment registry without inventing missing evidence.

    Required fields are ``experiment_id``, ``mechanism``, ``expected_sign``,
    ``control_mean``, ``treatment_mean``, ``n_control``, ``n_treatment``,
    ``source``, ``license``, ``doi_or_url``, ``effect_size``, ``sample_size``
    and ``status``. Real rows must explicitly declare ``status=real``, provide
    non-placeholder source/license metadata and a syntactically valid DOI or
    HTTP(S) URL, a finite numeric effect size, and a positive integer sample
    size. Locators are checked structurally, not resolved over the network.
    Hedges g and confidence intervals use reported
    ``control_std``/``treatment_std`` when supplied.  For bounded proportions
    without standard deviations, a Bernoulli variance is derived from the means
    and explicitly labelled; unbounded outcomes without standard deviations
    have no identified effect size.

    Rows labelled synthetic/test-only are reported separately and never satisfy
    the real-evidence gate.  Fewer than ``min_experiments`` real rows, no real
    sources, an empty registry, malformed input, or a failed optional
    ``provenance_path`` audit returns BLOCKED.  When supplied, provenance must
    cover every registry row and reproduce its locator, license, means, counts,
    effect size, and sample size.
    """
    minimum = _integer(min_experiments, "min_experiments", 1)
    accuracy_threshold = _finite_float(min_sign_accuracy, "min_sign_accuracy")
    if not 0.0 <= accuracy_threshold <= 1.0:
        raise ValueError("min_sign_accuracy must lie in [0, 1]")
    registry_path = Path(path)
    base: dict[str, Any] = {
        "min_experiments": minimum,
        "min_sign_accuracy": accuracy_threshold,
    }
    provenance_audit = (
        evaluate_experiment_provenance(provenance_path, registry_path=registry_path)
        if provenance_path is not None
        else None
    )
    if provenance_audit is not None:
        base["provenance_audit"] = provenance_audit
    try:
        rows, provenance = _load_registry(registry_path)
    except Exception as exc:
        return _verdict(
            "BLOCKED",
            f"Experiment registry could not be loaded: {exc}",
            **base,
            experiments=[],
            invalid_rows=[],
            provenance={
                "path": str(registry_path),
                "sha256": None,
                "format": registry_path.suffix.lower(),
            },
            metrics={
                "n_experiments": 0,
                "n_real_experiments": 0,
                "n_synthetic_experiments": 0,
                "sign_accuracy": None,
                "real_sign_accuracy": None,
                "synthetic_sign_accuracy": None,
            },
            limitations=[f"Experiment registry could not be loaded: {exc}"],
        )

    base["provenance"] = provenance
    base["n_rows"] = len(rows)
    if not rows:
        return _verdict(
            "BLOCKED",
            "Experiment registry is empty; real experiment evidence is required",
            **base,
            experiments=[],
            invalid_rows=[],
            metrics={
                "n_experiments": 0,
                "n_real_experiments": 0,
                "n_synthetic_experiments": 0,
                "sign_accuracy": None,
                "real_sign_accuracy": None,
                "synthetic_sign_accuracy": None,
            },
            limitations=["No experiment rows were supplied; no evidence was fabricated."],
        )

    normalised_rows: list[dict[str, Any]] = []
    for raw_row in rows:
        if isinstance(raw_row, Mapping):
            normalised_rows.append({str(key).strip(): value for key, value in raw_row.items()})
        else:
            normalised_rows.append({})
    id_counts = Counter(
        str(row.get("experiment_id", "")).strip()
        for row in normalised_rows
        if str(row.get("experiment_id", "")).strip()
    )
    missing_fields = [
        field for field in _EXPERIMENT_FIELDS if not any(field in row for row in normalised_rows)
    ]
    if missing_fields:
        return _verdict(
            "BLOCKED",
            "Experiment registry is missing required fields: " + ", ".join(missing_fields),
            **base,
            experiments=[],
            invalid_rows=[],
            missing_fields=missing_fields,
            metrics={
                "n_experiments": 0,
                "n_real_experiments": 0,
                "n_synthetic_experiments": 0,
                "sign_accuracy": None,
                "real_sign_accuracy": None,
                "synthetic_sign_accuracy": None,
            },
            limitations=["Registry schema is incomplete; no rows were fabricated or imputed."],
        )

    valid: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for index, row in enumerate(normalised_rows, start=1):
        reasons: list[str] = []
        missing = [
            field
            for field in _EXPERIMENT_FIELDS
            if field not in row or row[field] is None or str(row[field]).strip() == ""
        ]
        if missing:
            reasons.append("missing fields: " + ", ".join(missing))
        experiment_id = str(row.get("experiment_id", "")).strip()
        if experiment_id and id_counts[experiment_id] > 1:
            reasons.append("duplicate experiment_id")
        if reasons:
            invalid.append({"row": index, "experiment_id": experiment_id, "reasons": reasons})
            continue
        try:
            declared_real, status_error = _declared_real_status(row)
            if status_error:
                raise ValueError(status_error)
            synthetic_marker = _is_synthetic_experiment(row)
            if declared_real and synthetic_marker:
                raise ValueError("real status conflicts with synthetic/test-only metadata")
            if declared_real:
                if _is_placeholder_metadata(row["source"]):
                    raise ValueError("source is a placeholder or synthetic label")
                if _is_placeholder_metadata(row["license"]):
                    raise ValueError("license is a placeholder or synthetic label")
                reference = _verifiable_reference(row)
                if reference is None:
                    raise ValueError(
                        "a verifiable DOI or HTTP(S) URL is required for real evidence"
                    )
            else:
                reference = _verifiable_reference(row)
            effect_size = _finite_float(row["effect_size"], "effect_size")
            sample_size = _count_value(row["sample_size"], "sample_size")
            expected_sign = _normalise_expected_sign(row["expected_sign"])
            control_mean = _finite_float(row["control_mean"], "control_mean")
            treatment_mean = _finite_float(row["treatment_mean"], "treatment_mean")
            n_control = _count_value(row["n_control"], "n_control")
            n_treatment = _count_value(row["n_treatment"], "n_treatment")
            control_std = _optional_float(row.get("control_std"), "control_std")
            treatment_std = _optional_float(row.get("treatment_std"), "treatment_std")
            if control_std is not None and control_std < 0.0:
                raise ValueError("control_std must be non-negative")
            if treatment_std is not None and treatment_std < 0.0:
                raise ValueError("treatment_std must be non-negative")
            effect = _effect_size_and_ci(
                control_mean,
                treatment_mean,
                n_control,
                n_treatment,
                control_std,
                treatment_std,
            )
            difference = effect["difference"]
            observed_sign = 1 if difference > 0.0 else -1 if difference < 0.0 else 0
            synthetic = synthetic_marker or not declared_real
            valid.append(
                {
                    "experiment_id": experiment_id,
                    "mechanism": str(row["mechanism"]).strip(),
                    "expected_sign": expected_sign,
                    "observed_sign": observed_sign,
                    "sign_correct": observed_sign == expected_sign,
                    "control_mean": control_mean,
                    "treatment_mean": treatment_mean,
                    "n_control": n_control,
                    "n_treatment": n_treatment,
                    "control_std": control_std,
                    "treatment_std": treatment_std,
                    "source": str(row["source"]).strip(),
                    "license": str(row["license"]).strip(),
                    "doi_or_url": str(row.get("doi_or_url", "")).strip(),
                    "reference": reference,
                    "reference_verified_online": False,
                    "declared_status": str(row["status"]).strip(),
                    "effect_size": effect_size,
                    "effect_size_metric": str(row.get("effect_size_metric", "")).strip(),
                    "provenance_id": str(row.get("provenance_id", "")).strip(),
                    "sample_size": sample_size,
                    "source_kind": (
                        "synthetic_or_test_only" if synthetic else "registry_declared_real"
                    ),
                    "synthetic": synthetic,
                    **effect,
                }
            )
        except (TypeError, ValueError) as exc:
            invalid.append({"row": index, "experiment_id": experiment_id, "reasons": [str(exc)]})

    real = [row for row in valid if not row["synthetic"]]
    synthetic_rows = [row for row in valid if row["synthetic"]]

    def accuracy(rows_to_check: Sequence[Mapping[str, Any]]) -> float | None:
        if not rows_to_check:
            return None
        return float(np.mean([bool(row["sign_correct"]) for row in rows_to_check]))

    sign_accuracy = accuracy(valid)
    real_sign_accuracy = accuracy(real)
    synthetic_sign_accuracy = accuracy(synthetic_rows)
    real_g = [float(row["effect_size"]) for row in real]
    real_hedges_g = [float(row["hedges_g"]) for row in real if row["hedges_g"] is not None]
    effect_size_metrics = Counter(row["effect_size_metric"] or "unspecified" for row in real)
    homogeneous_effects = (
        bool(real)
        and all(row["effect_size_metric"] for row in real)
        and len(effect_size_metrics) == 1
    )
    metrics = {
        "n_experiments": len(valid),
        "n_real_experiments": len(real),
        "n_synthetic_experiments": len(synthetic_rows),
        "n_invalid_rows": len(invalid),
        "n_sign_correct": sum(bool(row["sign_correct"]) for row in valid),
        "n_real_sign_correct": sum(bool(row["sign_correct"]) for row in real),
        "sign_accuracy": sign_accuracy,
        "real_sign_accuracy": real_sign_accuracy,
        "synthetic_sign_accuracy": synthetic_sign_accuracy,
        "mean_effect_size": float(np.mean(real_g)) if real_g and homogeneous_effects else None,
        "mean_hedges_g": (
            float(np.mean(real_hedges_g)) if real_hedges_g and homogeneous_effects else None
        ),
        "effect_size_metrics": dict(sorted(effect_size_metrics.items())),
        "n_effect_size_metrics": len(effect_size_metrics),
        "pooled_effect_size_reported": bool(real_g) and homogeneous_effects,
        "n_real_effect_sizes": len(real_g),
        "min_experiments": minimum,
        "min_sign_accuracy": accuracy_threshold,
    }
    limitations = [
        "Real evidence requires declared real status, non-placeholder source/license metadata, a structurally valid DOI/URL, numeric effect_size and positive sample_size; locators were not independently resolved.",
        "Synthetic/test-only rows are reported separately and cannot satisfy the real-experiment gate.",
    ]
    if len(effect_size_metrics) > 1:
        limitations.append(
            "Effect-size metrics are heterogeneous; no pooled mean effect size is reported."
        )
    if any(row["variance_assumption"] == "bernoulli_from_means" for row in valid):
        limitations.append(
            "Some Hedges g/CI values use an explicitly labelled Bernoulli variance derived from bounded means."
        )
    if any(row["hedges_g"] is None for row in valid):
        limitations.append(
            "Some effect sizes are unidentified because group variability was not supplied."
        )

    if not real:
        status = "BLOCKED"
        reason = "No real experiment sources are present; synthetic/test-only rows cannot validate mechanisms"
    elif len(real) < minimum:
        status = "BLOCKED"
        reason = f"Only {len(real)} real experiments are available; at least {minimum} are required"
    elif real_sign_accuracy is None:
        status = "BLOCKED"
        reason = "Real experiment sign accuracy is unavailable"
    elif real_sign_accuracy < accuracy_threshold:
        status = "FAIL"
        reason = (
            f"Real experiment sign accuracy {real_sign_accuracy:.3f} is below "
            f"the required {accuracy_threshold:.3f}"
        )
    else:
        status = "PASS"
        reason = (
            f"Real experiment sign accuracy {real_sign_accuracy:.3f} meets "
            f"the required {accuracy_threshold:.3f}"
        )
    if provenance_audit is not None and provenance_audit["status"] != "PASS":
        status = "BLOCKED"
        reason = "Experiment provenance audit failed; registry evidence is not fully traceable"
        limitations.append("Provenance errors: " + "; ".join(provenance_audit.get("errors", [])))
    if invalid:
        limitations.append(f"{len(invalid)} malformed or duplicate registry rows were excluded.")
    return _verdict(
        status,
        reason,
        **base,
        experiments=valid,
        invalid_rows=invalid,
        metrics=metrics,
        limitations=limitations,
    )


__all__ = [
    "morris_sensitivity",
    "lod_equivalence",
    "quantization_dead_zone_probe",
    "assimilation_robustness",
    "evaluate_experiment_registry",
    "evaluate_experiment_provenance",
]

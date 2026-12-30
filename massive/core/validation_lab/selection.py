"""Nested train-only selection for the MASSIVE validation protocol.

The public entry point accepts only ``(case_id, train_values)`` pairs.  It
builds rolling-origin folds inside those training series, compares calibration
objectives and ensemble strategies with leave-one-fold-out selection, and fits
conformal interval offsets from out-of-fold residuals.  Final holdout values
are neither accepted nor imported.
"""

from __future__ import annotations

import copy
import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from massive.core.validation_lab.calibration import abc_smc_tier1
from massive.core.validation_lab.data import CaseSeries
from massive.core.validation_lab.forecasting import _weighted_quantile, evaluate_temporal_holdout
from massive.core.validation_lab.metrics import interval_metrics, point_metrics

_DEFAULT_HORIZONS = (1, 2, 3)
_BLEND_GRID = (0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.50, 1.0)


@dataclass(frozen=True)
class InnerFold:
    case_id: str
    origin: int
    values: np.ndarray
    horizons: tuple[int, ...]

    @property
    def fold_id(self) -> str:
        return f"{self.case_id}@{self.origin}"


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
        if values.ndim != 1 or values.size < 5 or not np.all(np.isfinite(values)):
            raise ValueError(
                f"training values for {case_id} must be a finite 1-D array with >=5 points"
            )
        if np.any(values < 0.0) or np.any(values > 1.0):
            raise ValueError(f"training values for {case_id} must lie in [0, 1]")
        prepared.append((case_id, values.copy()))
    if not prepared:
        raise ValueError("at least one training case is required")
    return prepared


def build_inner_folds(
    training_cases: Sequence[tuple[str, np.ndarray]],
    *,
    horizons: Sequence[int] = _DEFAULT_HORIZONS,
    min_train: int = 4,
    folds_per_case: int = 3,
) -> list[InnerFold]:
    """Build rolling-origin folds wholly inside the supplied training arrays."""
    cases = _prepare_training_cases(training_cases)
    if isinstance(min_train, bool) or not isinstance(min_train, int) or min_train < 2:
        raise ValueError("min_train must be an integer >= 2")
    if (
        isinstance(folds_per_case, bool)
        or not isinstance(folds_per_case, int)
        or folds_per_case < 1
    ):
        raise ValueError("folds_per_case must be a positive integer")
    if not horizons or any(
        isinstance(h, bool) or not isinstance(h, int) or h < 1 for h in horizons
    ):
        raise ValueError("horizons must contain positive integers")
    ordered_horizons = tuple(sorted(set(int(h) for h in horizons)))
    folds: list[InnerFold] = []
    for case_id, values in cases:
        if len(values) <= min_train:
            raise ValueError(f"case {case_id!r} needs more than {min_train} training points")
        origins = sorted(
            {
                max(min_train, len(values) - offset)
                for offset in range(1, folds_per_case + 1)
                if len(values) - offset >= min_train
            }
        )
        for origin in origins:
            available = tuple(h for h in ordered_horizons if h <= len(values) - origin)
            if not available:
                continue
            folds.append(
                InnerFold(
                    case_id=case_id,
                    origin=origin,
                    values=values[: origin + max(available)].copy(),
                    horizons=available,
                )
            )
    if not folds:
        raise ValueError("no inner walk-forward folds could be constructed")
    return folds


def calibration_candidates() -> list[dict[str, Any]]:
    """Return the preregistered train-only calibration grid."""
    return [
        {
            "name": "abc_rmse_final_2r",
            "distance_metric": "rmse",
            "distance_weights": {"trajectory_rmse": 0.7, "final_std_error": 0.3},
            "n_rounds": 2,
        },
        {
            "name": "abc_rmse_final_3r",
            "distance_metric": "rmse",
            "distance_weights": {"trajectory_rmse": 0.7, "final_std_error": 0.3},
            "n_rounds": 3,
        },
        {
            "name": "abc_mae_final_2r",
            "distance_metric": "mae",
            "distance_weights": {"trajectory_rmse": 0.7, "final_std_error": 0.3},
            "n_rounds": 2,
        },
        {
            "name": "abc_mae_final_3r",
            "distance_metric": "mae",
            "distance_weights": {"trajectory_rmse": 0.7, "final_std_error": 0.3},
            "n_rounds": 3,
        },
        {
            "name": "abc_rmse_traj_2r",
            "distance_metric": "rmse",
            "distance_weights": {"trajectory_rmse": 1.0, "final_std_error": 0.0},
            "n_rounds": 2,
        },
        {
            "name": "abc_mae_traj_2r",
            "distance_metric": "mae",
            "distance_weights": {"trajectory_rmse": 1.0, "final_std_error": 0.0},
            "n_rounds": 2,
        },
        {
            "name": "abc_prior_1r",
            "distance_metric": "rmse",
            "distance_weights": {"trajectory_rmse": 0.7, "final_std_error": 0.3},
            "n_rounds": 1,
        },
    ]


def ensemble_candidates() -> list[dict[str, Any]]:
    """Return sampling, point-summary, and persistence-blend candidates."""
    output: list[dict[str, Any]] = []
    for sampling in ("systematic", "weighted"):
        for strategy in ("posterior_mean", "posterior_median"):
            for blend in _BLEND_GRID:
                output.append(
                    {
                        "name": f"{sampling}:{strategy}:blend={blend:.2f}",
                        "ensemble_sampling": sampling,
                        "ensemble_strategy": strategy,
                        "persistence_blend": float(blend),
                    }
                )
    return output


def _fold_case(fold: InnerFold) -> CaseSeries:
    return CaseSeries(
        case_id=fold.case_id,
        country="TRAIN",
        target_variable="polarization_index",
        target_units="index",
        observation_operator="std(opinion)",
        dates=np.asarray([f"2020-{index + 1:02d}-01" for index in range(len(fold.values))]),
        values=fold.values,
        extra={},
        meta={},
        path=Path("inner_train_only.csv"),
    )


def _calibration_training(
    training_cases: Sequence[tuple[str, np.ndarray]], fold: InnerFold
) -> list[tuple[str, np.ndarray]]:
    output = [
        (case_id, values.copy()) for case_id, values in training_cases if case_id != fold.case_id
    ]
    output.append((fold.case_id, fold.values[: fold.origin].copy()))
    return output


def _forecast_sampling_row(
    training_cases: Sequence[tuple[str, np.ndarray]],
    fold: InnerFold,
    base_config: Mapping[str, Any],
    calibration: Mapping[str, Any],
    sampling: str,
    seed: int,
) -> dict[str, Any]:
    config = copy.deepcopy(dict(base_config))
    calibration_config = config.setdefault("calibration", {})
    calibration_config.update(
        {
            "n_samples": int(calibration.get("n_samples", 48)),
            "n_rounds": int(calibration["n_rounds"]),
            "distance_metric": calibration["distance_metric"],
            "distance_weights": copy.deepcopy(calibration["distance_weights"]),
            "synthetic": {"enabled": False},
        }
    )
    validation_config = config.setdefault("validation", {})
    validation_config.update(
        {
            "horizons": list(fold.horizons),
            "ensemble_size": int(validation_config.get("ensemble_size", 24)),
            "n_agents": int(
                validation_config.get("n_agents", calibration_config.get("n_agents", 40))
            ),
            "ensemble_sampling": sampling,
            "ensemble_strategy": "posterior_mean",
            "persistence_blend": 1.0,
            "interval_calibration": {"method": "raw"},
        }
    )
    config["dataset"] = {
        "train_fraction": fold.origin / len(fold.values),
        "min_train": fold.origin,
    }
    candidate = abc_smc_tier1(_calibration_training(training_cases, fold), config, {}, seed=seed)
    result = evaluate_temporal_holdout(_fold_case(fold), candidate, config, seed=seed)
    if result.get("status") not in {"ok", "partial"} or not result.get("cases"):
        raise RuntimeError(f"inner forecast failed for {fold.fold_id}: {result.get('blocked')}")
    return result["cases"][0]


def _candidate_rows_for_fold(
    training_cases: Sequence[tuple[str, np.ndarray]],
    fold: InnerFold,
    base_config: Mapping[str, Any],
    calibration: Mapping[str, Any],
    seed: int,
) -> list[dict[str, Any]]:
    actual = np.asarray(
        fold.values[fold.origin : fold.origin + max(fold.horizons)], dtype=np.float64
    )
    origin_value = float(fold.values[fold.origin - 1])
    persistence = np.full(len(actual), origin_value, dtype=np.float64)
    output: list[dict[str, Any]] = []
    for sampling in ("systematic", "weighted"):
        row = _forecast_sampling_row(training_cases, fold, base_config, calibration, sampling, seed)
        ensemble = np.asarray(row["ensemble_trajectories"], dtype=np.float64)
        weights = np.asarray(row["ensemble_weights"], dtype=np.float64)
        split_index = int(row["split_index"])
        target_indices = split_index + np.asarray(fold.horizons, dtype=int) - 1
        raw_intervals = np.asarray(row["intervals"], dtype=np.float64)
        base_predictions = {
            "posterior_mean": np.asarray(row["predictions"], dtype=np.float64),
            "posterior_median": np.asarray(
                [_weighted_quantile(ensemble[:, index], weights, 0.5) for index in target_indices],
                dtype=np.float64,
            ),
        }
        for ensemble_candidate in ensemble_candidates():
            if ensemble_candidate["ensemble_sampling"] != sampling:
                continue
            strategy = ensemble_candidate["ensemble_strategy"]
            blend = float(ensemble_candidate["persistence_blend"])
            prediction = blend * base_predictions[strategy] + (1.0 - blend) * origin_value
            lower = blend * raw_intervals[:, 0] + (1.0 - blend) * origin_value
            upper = blend * raw_intervals[:, 1] + (1.0 - blend) * origin_value
            point = point_metrics(actual, prediction, reference=origin_value)
            mae = point["mae"]
            rmse = point["rmse"]
            if mae is None or rmse is None:
                raise RuntimeError(f"point metrics unavailable for {fold.fold_id}")
            output.append(
                {
                    "candidate": f"{calibration['name']}|{ensemble_candidate['name']}",
                    "calibration": calibration["name"],
                    "ensemble_sampling": sampling,
                    "ensemble_strategy": strategy,
                    "persistence_blend": blend,
                    "fold_id": fold.fold_id,
                    "case_id": fold.case_id,
                    "origin": fold.origin,
                    "horizons": list(fold.horizons),
                    "actual": actual.tolist(),
                    "prediction": prediction.tolist(),
                    "persistence": persistence.tolist(),
                    "raw_lower": lower.tolist(),
                    "raw_upper": upper.tolist(),
                    "mae": float(mae),
                    "rmse": float(rmse),
                    "directional_accuracy": point["directional_accuracy"],
                }
            )
    output.append(
        {
            "candidate": "persistence",
            "calibration": "persistence",
            "ensemble_sampling": "none",
            "ensemble_strategy": "persistence",
            "persistence_blend": 0.0,
            "fold_id": fold.fold_id,
            "case_id": fold.case_id,
            "origin": fold.origin,
            "horizons": list(fold.horizons),
            "actual": actual.tolist(),
            "prediction": persistence.tolist(),
            "persistence": persistence.tolist(),
            "raw_lower": persistence.tolist(),
            "raw_upper": persistence.tolist(),
            "mae": float(np.mean(np.abs(persistence - actual))),
            "rmse": float(np.sqrt(np.mean((persistence - actual) ** 2))),
            "directional_accuracy": point_metrics(actual, persistence, reference=origin_value)[
                "directional_accuracy"
            ],
        }
    )
    return output


def _mean(values: Sequence[float]) -> float:
    finite = [float(value) for value in values if math.isfinite(float(value))]
    if not finite:
        raise ValueError("cannot average an empty or non-finite sequence")
    return float(np.mean(finite))


def _best_candidate(rows: Sequence[Mapping[str, Any]]) -> str:
    names = sorted({str(row["candidate"]) for row in rows})
    if not names:
        raise ValueError("cannot select from an empty candidate set")
    scores = {
        name: _mean([float(row["mae"]) for row in rows if row["candidate"] == name])
        for name in names
    }
    return min(names, key=lambda name: (scores[name], name))


def _fit_offsets(rows: Sequence[Mapping[str, Any]], confidence: float) -> tuple[float, float]:
    residuals = np.concatenate(
        [
            np.asarray(row["actual"], dtype=np.float64)
            - np.asarray(row["prediction"], dtype=np.float64)
            for row in rows
        ]
    )
    residuals = residuals[np.isfinite(residuals)]
    if residuals.size < 2:
        raise ValueError("at least two inner residuals are required for conformal offsets")
    alpha = 1.0 - confidence
    lower = float(np.quantile(residuals, alpha / 2.0, method="linear"))
    upper = float(np.quantile(residuals, 1.0 - alpha / 2.0, method="linear"))
    return lower, upper


def _interval_summary(
    rows: Sequence[Mapping[str, Any]], method: str, confidence: float
) -> dict[str, Any]:
    actual: list[np.ndarray] = []
    lower: list[np.ndarray] = []
    upper: list[np.ndarray] = []
    for row in rows:
        observed = np.asarray(row["actual"], dtype=np.float64)
        prediction = np.asarray(row["prediction"], dtype=np.float64)
        if method == "conformal":
            offsets = _fit_offsets(
                [candidate for candidate in rows if candidate["fold_id"] != row["fold_id"]],
                confidence,
            )
            low = prediction + offsets[0]
            high = prediction + offsets[1]
        else:
            low = np.asarray(row["raw_lower"], dtype=np.float64)
            high = np.asarray(row["raw_upper"], dtype=np.float64)
        actual.append(observed)
        lower.append(low)
        upper.append(high)
    metrics: dict[str, Any] = interval_metrics(
        np.concatenate(actual),
        np.concatenate(lower),
        np.concatenate(upper),
        confidence=confidence,
    )
    metrics["method"] = method
    return metrics


def _training_hash(training_cases: Sequence[tuple[str, np.ndarray]]) -> str:
    digest = hashlib.sha256()
    for case_id, values in training_cases:
        digest.update(case_id.encode("utf-8"))
        digest.update(np.asarray(values, dtype="<f8").tobytes())
    return digest.hexdigest()


def select_train_only_protocol(
    training_cases: Sequence[tuple[str, np.ndarray]],
    config: Mapping[str, Any],
    seed: int,
) -> dict[str, Any]:
    """Select calibration, ensemble, and interval protocols without final holdout data."""
    cases = _prepare_training_cases(training_cases)
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")
    dataset = config.get("dataset", {})
    validation = config.get("validation", {})
    if not isinstance(dataset, Mapping) or not isinstance(validation, Mapping):
        raise ValueError("config.dataset and config.validation must be mappings")
    horizons = tuple(int(value) for value in validation.get("horizons", _DEFAULT_HORIZONS))
    min_train = int(dataset.get("min_train", 4))
    confidence = float(validation.get("interval_confidence", validation.get("coverage", 0.9)))
    if not math.isfinite(confidence) or not 0.0 < confidence < 1.0:
        raise ValueError("interval confidence must lie strictly between zero and one")
    folds = build_inner_folds(cases, horizons=horizons, min_train=min_train)
    rows: list[dict[str, Any]] = []
    for fold in folds:
        for calibration in calibration_candidates():
            rows.extend(_candidate_rows_for_fold(cases, fold, config, calibration, seed))

    fold_ids = [fold.fold_id for fold in folds]
    nested_rows: list[dict[str, Any]] = []
    for fold_id in fold_ids:
        training_rows = [row for row in rows if row["fold_id"] != fold_id]
        selected = _best_candidate(training_rows)
        current = [
            row for row in rows if row["fold_id"] == fold_id and row["candidate"] == selected
        ]
        if len(current) != 1:
            raise RuntimeError(f"nested selection produced {len(current)} rows for {fold_id}")
        nested_rows.append(current[0])
    final_selected = _best_candidate(rows)
    selected_rows = [row for row in rows if row["candidate"] == final_selected]
    if len(selected_rows) != len(folds):
        raise RuntimeError("final candidate does not cover every inner fold")

    raw_summary = _interval_summary(selected_rows, "raw", confidence)
    conformal_summary = _interval_summary(selected_rows, "conformal", confidence)
    interval_method = min(
        ("raw", "conformal"),
        key=lambda method: (
            float(
                raw_summary["interval_score"]
                if method == "raw"
                else conformal_summary["interval_score"]
            ),
            method,
        ),
    )
    lower_offset, upper_offset = _fit_offsets(selected_rows, confidence)
    selected_metadata = selected_rows[0]
    persistence_rows = [row for row in rows if row["candidate"] == "persistence"]
    nested_mae = _mean([row["mae"] for row in nested_rows])
    persistence_mae = _mean([row["mae"] for row in persistence_rows])
    final_mae = _mean([row["mae"] for row in selected_rows])
    if selected_metadata["calibration"] == "persistence":
        calibration_metadata = calibration_candidates()[0]
    else:
        calibration_metadata = next(
            item
            for item in calibration_candidates()
            if item["name"] == selected_metadata["calibration"]
        )
    selected_protocol = {
        "calibration": {
            "distance_metric": calibration_metadata["distance_metric"],
            "distance_weights": copy.deepcopy(calibration_metadata["distance_weights"]),
            "n_rounds": int(calibration_metadata["n_rounds"]),
        },
        "validation": {
            "ensemble_sampling": selected_metadata["ensemble_sampling"],
            "ensemble_strategy": selected_metadata["ensemble_strategy"],
            "persistence_blend": float(selected_metadata["persistence_blend"]),
            "interval_calibration": {
                "method": interval_method,
                "lower_offset": lower_offset,
                "upper_offset": upper_offset,
            },
        },
    }
    return {
        "schema_version": 1,
        "data_boundary": "training_only",
        "train_only": True,
        "seed": seed,
        "training_case_ids": [case_id for case_id, _ in cases],
        "training_sha256": _training_hash(cases),
        "n_cases": len(cases),
        "n_folds": len(folds),
        "n_candidate_rows": len(rows),
        "folds": [
            {
                "fold_id": fold.fold_id,
                "case_id": fold.case_id,
                "origin": fold.origin,
                "horizons": list(fold.horizons),
            }
            for fold in folds
        ],
        "calibration_candidates": calibration_candidates(),
        "ensemble_candidates": ensemble_candidates(),
        "nested_selection": {
            "method": "leave_one_fold_out",
            "mae": nested_mae,
            "persistence_mae": persistence_mae,
            "mae_ratio_vs_persistence": nested_mae / persistence_mae,
            "folds": [
                {
                    "fold_id": row["fold_id"],
                    "selected_candidate": row["candidate"],
                    "mae": row["mae"],
                    "persistence_mae": next(
                        float(candidate["mae"])
                        for candidate in persistence_rows
                        if candidate["fold_id"] == row["fold_id"]
                    ),
                }
                for row in nested_rows
            ],
        },
        "final_selection": {
            "selected_candidate": final_selected,
            "mae": final_mae,
            "persistence_mae": persistence_mae,
            "mae_ratio_vs_persistence": final_mae / persistence_mae,
            "beats_persistence": final_mae < persistence_mae,
        },
        "interval_selection": {
            "confidence": confidence,
            "selected_method": interval_method,
            "raw": raw_summary,
            "conformal": conformal_summary,
            "final_offsets": {"lower_offset": lower_offset, "upper_offset": upper_offset},
        },
        "selected_protocol": selected_protocol,
        "rows": rows,
        "limitations": [
            "Selection uses only rolling-origin folds inside the outer training slices.",
            "Internal folds are few and correlated; selected gains require final-holdout confirmation.",
            "Conformal offsets assume exchangeable inner residuals and do not create new empirical evidence.",
        ],
    }


def apply_selected_protocol(
    base_config: Mapping[str, Any], selection: Mapping[str, Any]
) -> dict[str, Any]:
    """Return a config copy with the selected train-only protocol applied."""
    if not isinstance(base_config, Mapping) or not isinstance(selection, Mapping):
        raise ValueError("base_config and selection must be mappings")
    if selection.get("data_boundary") != "training_only":
        raise ValueError("selection report is not train-only")
    config = copy.deepcopy(dict(base_config))
    protocol = selection.get("selected_protocol")
    if not isinstance(protocol, Mapping):
        raise ValueError("selection report has no selected_protocol")
    original_thresholds = copy.deepcopy(config.get("validation", {}).get("thresholds", {}))
    calibration = config.setdefault("calibration", {})
    calibration.update(copy.deepcopy(protocol.get("calibration", {})))
    validation = config.setdefault("validation", {})
    validation.update(copy.deepcopy(protocol.get("validation", {})))
    if validation.get("thresholds", {}) != original_thresholds:
        raise RuntimeError("selected protocol attempted to change validation thresholds")
    return config


__all__ = [
    "apply_selected_protocol",
    "build_inner_folds",
    "calibration_candidates",
    "ensemble_candidates",
    "select_train_only_protocol",
]

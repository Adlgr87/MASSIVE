"""Command-line entry point for the MASSIVE validation lab."""

from __future__ import annotations

import argparse
import copy
import hashlib
import inspect
import json
import math
import platform
import subprocess
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from massive.core.validation_lab.calibration import abc_smc_tier1
from massive.core.validation_lab.data import (
    CaseSeries,
    load_cases,
    operator_supported,
    temporal_split,
)
from massive.core.validation_lab.forecasting import evaluate_temporal_holdout
from massive.core.validation_lab.mechanisms import (
    assimilation_robustness,
    evaluate_experiment_registry,
    lod_equivalence,
    morris_sensitivity,
    quantization_dead_zone_probe,
)
from massive.core.validation_lab.preregistration import (
    build_preregistration,
    seal_preregistration,
    sign_artifact,
    verify_artifact,
    verify_preregistration,
)
from massive.core.validation_lab.reporting import build_report, write_artifacts
from massive.core.validation_lab.transfer import leave_one_country_out

REPO_ROOT = Path(__file__).resolve().parents[3]
PROJECT_DESCRIPTION = (
    "Mathematical Architecture for Scalable Social Interactions and Virtual Engine"
)
EXIT_PASS = 0
EXIT_SCIENTIFIC_FAIL = 1
EXIT_BLOCKED_OR_INVALID = 2


def _resolve(root: Path, value: str | Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else root / path


def _load_config(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"config must be a mapping: {path}")
    data.setdefault("project_description", PROJECT_DESCRIPTION)
    return data


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, np.ndarray):
        return _json_safe(value.tolist())
    if isinstance(value, np.generic):
        return _json_safe(value.item())
    if isinstance(value, float) and not np.isfinite(value):
        return None
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(_json_safe(payload), indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _git_commit(root: Path) -> str | None:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True, stderr=subprocess.DEVNULL
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def _package_versions() -> dict[str, str]:
    versions = {"python": platform.python_version()}
    for name in ("numpy", "scipy", "yaml", "pandas", "networkx", "pydantic"):
        try:
            module = __import__(name)
            versions[name] = str(getattr(module, "__version__", "unknown"))
        except Exception:
            versions[name] = "not_installed"
    return versions


def _training_tuples(
    cases: Sequence[CaseSeries], config: Mapping[str, Any]
) -> list[tuple[str, np.ndarray]]:
    dataset = config["dataset"]
    output: list[tuple[str, np.ndarray]] = []
    for case in cases:
        train, _holdout, _split = temporal_split(
            case,
            train_fraction=float(dataset["train_fraction"]),
            min_train=int(dataset["min_train"]),
        )
        output.append((case.case_id, np.asarray(case.values, dtype=float)[train]))
    return output


def _case_group_key(case: CaseSeries) -> tuple[str, str, str]:
    return (
        case.target_variable,
        case.target_units,
        "".join(case.observation_operator.split()),
    )


def _require_compatible_cases(cases: Sequence[CaseSeries], *, context: str) -> None:
    keys = {_case_group_key(case) for case in cases}
    if len(keys) != 1:
        groups = sorted(repr(key) for key in keys)
        raise ValueError(
            f"{context} requires one target_variable/target_units/observation_operator group; "
            f"found {len(groups)}: {', '.join(groups)}"
        )


def _authenticate_candidate(
    candidate: Mapping[str, Any],
    preregistration: Mapping[str, Any],
    digest: str,
    training_case_ids: Sequence[str],
    *,
    key_file: Path | str | None = None,
) -> None:
    if not verify_artifact(candidate, key_file=key_file):
        raise ValueError("candidate artifact authentication failed")
    expected = {
        "role": "calibrator",
        "method": "tier1_abc_smc",
        "success": True,
        "preregistration_sha256": digest,
        "code_commit": preregistration.get("code_commit"),
        "code_dirty_diff_sha256": preregistration.get("code_dirty_diff_sha256"),
        "training_case_ids": sorted(training_case_ids),
    }
    for field, wanted in expected.items():
        actual = candidate.get(field)
        if field == "training_case_ids" and isinstance(actual, list):
            actual = sorted(actual)
        if actual != wanted:
            raise ValueError(f"candidate authentication failed for field {field!r}")


def _canonical_hash(value: Any) -> str:
    encoded = json.dumps(
        _json_safe(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _status(value: Any) -> str | None:
    if isinstance(value, Mapping):
        for key in ("status", "gate", "result"):
            if key in value:
                status = _status(value[key])
                if status is not None:
                    return status
        for key in ("passed", "ok"):
            if isinstance(value.get(key), bool):
                return "PASS" if value[key] else "FAIL"
        return None
    if isinstance(value, bool):
        return "PASS" if value else "FAIL"
    if value is None:
        return None
    text = str(value).strip().upper()
    if text in {"PASS", "PASSED", "OK", "SUCCESS"}:
        return "PASS"
    if text in {"FAIL", "FAILED", "FAILURE"}:
        return "FAIL"
    if text in {"BLOCKED", "PARTIAL"}:
        return "BLOCKED"
    return None


def _merge_statuses(values: Sequence[Any]) -> str:
    statuses = [status for value in values if (status := _status(value)) is not None]
    if "FAIL" in statuses:
        return "FAIL"
    if "BLOCKED" in statuses or not statuses:
        return "BLOCKED"
    return "PASS"


def _exit_code_for_status(status: str) -> int:
    normalized = str(status).strip().upper()
    if normalized == "PASS":
        return EXIT_PASS
    if normalized == "FAIL":
        return EXIT_SCIENTIFIC_FAIL
    return EXIT_BLOCKED_OR_INVALID


def _blocked(reason: str, **extra: Any) -> dict[str, Any]:
    result = {
        "status": "BLOCKED",
        "reason": reason,
        "limitations": [reason],
    }
    result.update(extra)
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number is not permitted: {value}")


def _load_candidate(path: Path) -> dict[str, Any]:
    candidate = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
    if not isinstance(candidate, dict):
        raise ValueError(f"candidate must be a JSON object: {path}")
    return candidate


def _verified_preregistration(
    path: Path, *, allow_unauthenticated: bool = False
) -> tuple[dict[str, Any], str]:
    verification = verify_preregistration(path, repo_root=REPO_ROOT)
    if not verification.get("valid"):
        errors = verification.get("errors") or ["unknown verification error"]
        raise ValueError("preregistration verification failed: " + "; ".join(map(str, errors)))
    if verification.get("authenticated") is not True and not allow_unauthenticated:
        raise ValueError("preregistration is not authenticated; seal it with the local HMAC key")
    preregistration = verification.get("preregistration")
    digest = verification.get("sha256")
    if not isinstance(preregistration, Mapping):
        raise ValueError("verified preregistration is unavailable")
    if not isinstance(digest, str) or not digest.strip():
        raise ValueError("verified preregistration SHA-256 is unavailable")
    return copy.deepcopy(dict(preregistration)), digest.strip().lower()


def _runtime_config(
    config_path: str | Path | None, preregistration: Mapping[str, Any]
) -> dict[str, Any]:
    stored = preregistration.get("config")
    if config_path is not None:
        loaded = _load_config(_resolve(REPO_ROOT, config_path))
        if isinstance(stored, Mapping):
            expected = preregistration.get("config_sha256", _canonical_hash(stored))
            if _canonical_hash(loaded) != expected:
                raise ValueError("config does not match the sealed preregistration")
        return loaded
    if not isinstance(stored, Mapping):
        raise ValueError("preregistration has no stored config; pass --config")
    return copy.deepcopy(dict(stored))


def _dataset_root(preregistration: Mapping[str, Any]) -> Path:
    dataset = preregistration.get("dataset")
    recorded = dataset.get("root") if isinstance(dataset, Mapping) else None
    if recorded is None:
        recorded = preregistration.get("dataset_root")
    if not isinstance(recorded, str) or not recorded.strip():
        raise ValueError("preregistration has no dataset root")
    return _resolve(REPO_ROOT, recorded)


def _data_summary(
    cases: Sequence[CaseSeries],
    target_variable: str | None = None,
    min_cases: int = 1,
    *,
    allow_synthetic: bool = False,
    require_identifiability: bool = True,
) -> dict[str, Any]:
    all_cases = list(cases)
    target_cases = [
        case
        for case in all_cases
        if target_variable is None or case.target_variable == target_variable
    ]
    supported = [case for case in target_cases if operator_supported(case)]
    unsupported = [case for case in target_cases if not operator_supported(case)]

    if target_variable is None:
        status = "PASS" if all_cases else "BLOCKED"
        reason = "Cases loaded" if all_cases else "No cases were loaded"
    elif not target_cases:
        status = "BLOCKED"
        reason = f"No cases found for target {target_variable!r}"
    elif not supported:
        status = "BLOCKED"
        reason = f"No supported observation operators for target {target_variable!r}"
    elif unsupported:
        status = "BLOCKED"
        reason = "Unsupported observation operators are present for the target variable"
    elif len(supported) < min_cases:
        status = "BLOCKED"
        reason = f"Need at least {min_cases} supported target cases; found {len(supported)}"
    else:
        status = "PASS"
        reason = "Target cases use supported observation operators"

    target_synthetic = [case for case in target_cases if bool(case.meta.get("is_synthetic", False))]
    if target_synthetic and not allow_synthetic:
        status = "BLOCKED"
        reason = "Synthetic cases are not allowed for real validation"
    identifiability = {
        "status": "BLOCKED" if require_identifiability else "PASS",
        "reason": (
            "Case-level identifiability has not been established"
            if require_identifiability
            else "Identifiability requirement disabled for synthetic smoke"
        ),
        "calibration_ready": False if require_identifiability else None,
    }

    target_counts: dict[str, int] = {}
    operator_counts: dict[str, int] = {}
    country_counts: dict[str, int] = {}
    for case in all_cases:
        target_counts[case.target_variable] = target_counts.get(case.target_variable, 0) + 1
        operator_counts[case.observation_operator] = (
            operator_counts.get(case.observation_operator, 0) + 1
        )
        country_counts[case.country] = country_counts.get(case.country, 0) + 1

    metrics = {
        "n_cases": len(all_cases),
        "n_target_cases": len(target_cases),
        "n_supported": len(supported),
        "n_target_supported": len(supported),
        "n_target_unsupported": len(unsupported),
        "n_synthetic": sum(bool(case.meta.get("is_synthetic", False)) for case in all_cases),
        "n_target_synthetic": len(target_synthetic),
        "synthetic_case_ids": [case.case_id for case in target_synthetic],
    }
    return {
        "status": status,
        "reason": reason,
        "metrics": metrics,
        **metrics,
        "identifiability": identifiability,
        "target_variable": target_variable,
        "targets": sorted(target_counts),
        "target_counts": target_counts,
        "operators": sorted(operator_counts),
        "operator_counts": operator_counts,
        "countries": sorted(country_counts),
        "country_counts": country_counts,
        "unsupported_cases": [
            {
                "case_id": case.case_id,
                "observation_operator": case.observation_operator,
            }
            for case in unsupported
        ],
        "input_files": sorted(_relative_input_path(case.path) for case in all_cases),
    }


def _relative_input_path(path: Path) -> str:
    try:
        return Path(path).resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()


_PREDICTION_KEYS = (
    "predictions",
    "prediction",
    "predicted",
    "y_pred",
    "y_hat",
    "forecast",
    "forecast_mean",
    "simulated",
    "simulation",
    "trajectory",
    "mean",
    "median",
)


def _extract_predictions(value: Any) -> Any | None:
    if isinstance(value, np.ndarray):
        if np.issubdtype(value.dtype, np.number):
            return np.asarray(value, dtype=float)
        return None
    if isinstance(value, Mapping):
        for key in _PREDICTION_KEYS:
            if key in value:
                extracted = _extract_predictions(value[key])
                if extracted is not None:
                    return extracted
        for key in ("cases", "results", "evaluations", "forecasts"):
            container = value.get(key)
            if isinstance(container, Mapping):
                extracted = {
                    str(name): _extract_predictions(item)
                    for name, item in sorted(container.items(), key=lambda pair: str(pair[0]))
                }
                extracted = {name: item for name, item in extracted.items() if item is not None}
                if extracted:
                    return extracted
            if isinstance(container, (list, tuple)):
                extracted = [_extract_predictions(item) for item in container]
                if any(item is not None for item in extracted):
                    return extracted
        return None
    if isinstance(value, (list, tuple)):
        if value and all(
            isinstance(item, (int, float, np.number)) and not isinstance(item, (bool, np.bool_))
            for item in value
        ):
            return np.asarray(value, dtype=float)
        extracted = [_extract_predictions(item) for item in value]
        if any(item is not None for item in extracted):
            return extracted
    return None


def _predictions_equal(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return False
    if isinstance(left, np.ndarray) or isinstance(right, np.ndarray):
        try:
            left_array = np.asarray(left, dtype=float)
            right_array = np.asarray(right, dtype=float)
        except (TypeError, ValueError):
            return False
        return left_array.shape == right_array.shape and bool(
            np.allclose(left_array, right_array, rtol=0.0, atol=1e-12)
        )
    if isinstance(left, Mapping) or isinstance(right, Mapping):
        if not isinstance(left, Mapping) or not isinstance(right, Mapping):
            return False
        return set(left) == set(right) and all(
            _predictions_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, (list, tuple)) or isinstance(right, (list, tuple)):
        if not isinstance(left, (list, tuple)) or not isinstance(right, (list, tuple)):
            return False
        return len(left) == len(right) and all(
            _predictions_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return bool(
        np.allclose(
            np.asarray(left, dtype=float), np.asarray(right, dtype=float), rtol=0.0, atol=1e-12
        )
    )


def _forecast_payload(result: Any) -> Any | None:
    """Extract every holdout-dependent output that must remain invariant."""
    if not isinstance(result, Mapping):
        return _extract_predictions(result)
    cases = result.get("cases")
    if isinstance(cases, (list, tuple)):
        fields = (
            "predictions",
            "intervals",
            "baseline_predictions",
            "ensemble_trajectories",
            "model_trajectory",
        )
        payload = []
        for case in cases:
            if not isinstance(case, Mapping):
                return None
            payload.append({field: case.get(field) for field in fields})
        if payload and any(value is not None for row in payload for value in row.values()):
            return payload
    return _extract_predictions(result)


def _invoke(
    function: Any,
    canonical: Sequence[Any],
    aliases: Mapping[str, Any],
) -> Any:
    """Call a scientific function while tolerating documented keyword aliases."""

    signature = inspect.signature(function)
    parameters = list(signature.parameters.values())
    if any(parameter.kind == inspect.Parameter.VAR_POSITIONAL for parameter in parameters):
        return function(*canonical)

    args: list[Any] = []
    kwargs: dict[str, Any] = {}
    fallback = iter(canonical)
    for parameter in parameters:
        if parameter.kind == inspect.Parameter.VAR_KEYWORD:
            continue
        if parameter.name in aliases:
            value = aliases[parameter.name]
        elif parameter.default is inspect.Parameter.empty:
            try:
                value = next(fallback)
            except StopIteration as exc:
                raise TypeError(f"cannot populate required argument {parameter.name!r}") from exc
        else:
            continue
        if parameter.kind == inspect.Parameter.KEYWORD_ONLY:
            kwargs[parameter.name] = value
        else:
            args.append(value)
    return function(*args, **kwargs)


def _call_evaluator(
    case: CaseSeries | Sequence[CaseSeries],
    candidate: Mapping[str, Any],
    config: Mapping[str, Any],
    preregistration: Mapping[str, Any],
    seed: int,
) -> Any:
    aliases = {
        "case": case,
        "cases": case,
        "case_series": case,
        "held_out_case": case,
        "candidate": candidate,
        "parameters": candidate,
        "model": candidate,
        "config": config,
        "configuration": config,
        "cfg": config,
        "preregistration": preregistration,
        "prereg": preregistration,
        "protocol": preregistration,
        "seed": seed,
        "fold_seed": seed,
    }
    return _invoke(
        evaluate_temporal_holdout,
        (case, candidate, config, preregistration, seed),
        aliases,
    )


def _metamorphic_leakage_check(
    cases: Sequence[CaseSeries] | CaseSeries,
    candidate: Mapping[str, Any],
    config: Mapping[str, Any],
    preregistration: Mapping[str, Any],
    seed: int,
) -> dict[str, Any]:
    case_list = [cases] if isinstance(cases, CaseSeries) else list(cases)
    if not case_list:
        return _blocked("No cases available for the future-perturbation leakage check")

    dataset = config["dataset"]
    rows: list[dict[str, Any]] = []
    for case in case_list:
        _train, holdout, _split = temporal_split(
            case,
            train_fraction=float(dataset["train_fraction"]),
            min_train=int(dataset["min_train"]),
        )
        if len(holdout) == 0:
            raise ValueError(f"case {case.case_id!r} has no holdout observations")
        perturbed_values = np.asarray(case.values, dtype=float).copy()
        future = perturbed_values[holdout]
        perturbed_values[holdout] = np.where(np.isclose(future, 0.5), 0.75, 0.5)
        perturbed = replace(case, values=perturbed_values)
        original_result = _call_evaluator(case, candidate, config, preregistration, seed)
        perturbed_result = _call_evaluator(perturbed, candidate, config, preregistration, seed)
        original_predictions = _forecast_payload(original_result)
        perturbed_predictions = _forecast_payload(perturbed_result)
        if original_predictions is None or perturbed_predictions is None:
            status = "BLOCKED"
            reason = "Temporal evaluator did not expose comparable forecast payloads"
        elif _predictions_equal(original_predictions, perturbed_predictions):
            status = "PASS"
            reason = "Future holdout perturbations did not change predictions or intervals"
        else:
            status = "FAIL"
            reason = "Future holdout perturbations changed predictions"
        rows.append({"case_id": case.case_id, "status": status, "reason": reason})

    overall = _merge_statuses(rows)
    reason = (
        "All predictions were invariant to future holdout perturbations"
        if overall == "PASS"
        else "Future-perturbation leakage check did not pass for every case"
    )
    return {
        "status": overall,
        "reason": reason,
        "n_cases": len(rows),
        "cases": rows,
        "perturbation": "holdout values replaced with a distant constant; training unchanged",
    }


_TEMPORAL_THRESHOLDS = {
    "max_mae_ratio_vs_persistence": ("mae_ratio_vs_persistence", "<="),
    "min_directional_accuracy": ("model.directional_accuracy", ">="),
    "max_wasserstein": ("process.wasserstein", "<="),
    "max_symmetric_kl": ("process.symmetric_kl", "<="),
    "max_dtw_rmse": ("process.dtw_rmse", "<="),
    "max_direction_error": ("process.direction_error", "<="),
    "min_coverage_90": ("uncertainty.coverage", ">="),
    "max_ece": ("uncertainty.ece", "<="),
    "max_interval_width": ("uncertainty.width", "<="),
    "max_paired_p_value": ("paired_case_test.p_value", "<="),
}
_UNCERTAINTY_THRESHOLDS = {"min_coverage_90", "max_ece", "max_interval_width"}
_PROCESS_THRESHOLDS = {
    "max_wasserstein",
    "max_symmetric_kl",
    "max_dtw_rmse",
    "max_direction_error",
}


def _metric_path(metrics: Mapping[str, Any], path: str) -> float | None:
    value: Any = metrics
    for part in path.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, float, np.number)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _threshold_status(
    metrics: Mapping[str, Any],
    thresholds: Mapping[str, Any],
    names: set[str] | None = None,
) -> dict[str, Any]:
    failures: list[str] = []
    missing: list[str] = []
    checks: list[dict[str, Any]] = []
    configured = 0
    for name, (path, direction) in _TEMPORAL_THRESHOLDS.items():
        if names is not None and name not in names:
            continue
        if name not in thresholds:
            continue
        configured += 1
        raw_threshold = thresholds[name]
        if isinstance(raw_threshold, (bool, np.bool_)):
            missing.append(name)
            continue
        try:
            threshold = float(raw_threshold)
        except (TypeError, ValueError):
            missing.append(name)
            continue
        observed = _metric_path(metrics, path)
        if not math.isfinite(threshold) or observed is None:
            missing.append(name)
            continue
        passed = observed <= threshold if direction == "<=" else observed >= threshold
        checks.append(
            {
                "threshold": name,
                "metric": path,
                "observed": observed,
                "limit": threshold,
                "direction": direction,
                "passed": bool(passed),
            }
        )
        if not passed:
            failures.append(f"{name}: {observed:.6g} {direction} {threshold:.6g}")
    if failures:
        status = "FAIL"
        reason = "Temporal thresholds failed: " + "; ".join(failures)
    elif missing:
        status = "BLOCKED"
        reason = "Temporal threshold evidence is missing: " + ", ".join(missing)
    elif configured == 0:
        status = "BLOCKED"
        reason = "No temporal thresholds were configured"
    else:
        status = "PASS"
        reason = "All configured temporal thresholds passed"
    return {"status": status, "reason": reason, "checks": checks}


def _temporal_evaluation(
    cases: Sequence[CaseSeries],
    candidate: Mapping[str, Any],
    config: Mapping[str, Any],
    preregistration: Mapping[str, Any],
    seed: int,
) -> dict[str, Any]:
    result = _call_evaluator(list(cases), candidate, config, preregistration, seed)
    if not isinstance(result, Mapping):
        raise TypeError("temporal evaluator returned a non-mapping result")
    evaluator_status = _status(result) or "BLOCKED"
    aggregate = result.get("aggregate")
    metrics = aggregate if isinstance(aggregate, Mapping) else result.get("metrics", result)
    if not isinstance(metrics, Mapping):
        metrics = {}
    validation = config.get("validation", {})
    thresholds = validation.get("thresholds", {}) if isinstance(validation, Mapping) else {}
    if not isinstance(thresholds, Mapping):
        thresholds = {}
    predictive_names = set(_TEMPORAL_THRESHOLDS) - _UNCERTAINTY_THRESHOLDS - _PROCESS_THRESHOLDS
    predictive = _threshold_status(metrics, thresholds, predictive_names)
    process = _threshold_status(metrics, thresholds, _PROCESS_THRESHOLDS)
    threshold_result = _threshold_status(metrics, thresholds)
    if any(
        status == "FAIL"
        for status in (
            evaluator_status,
            predictive["status"],
            process["status"],
            threshold_result["status"],
        )
    ):
        status = "FAIL"
    elif any(
        status == "BLOCKED"
        for status in (
            evaluator_status,
            predictive["status"],
            process["status"],
            threshold_result["status"],
        )
    ):
        status = "BLOCKED"
    else:
        status = "PASS"

    uncertainty_metrics = metrics.get("uncertainty", {})
    if not isinstance(uncertainty_metrics, Mapping):
        uncertainty_metrics = {}
    uncertainty = {
        **_threshold_status(metrics, thresholds, _UNCERTAINTY_THRESHOLDS),
        "metrics": uncertainty_metrics,
    }
    persistence_metrics = metrics.get("persistence", {})
    if not isinstance(persistence_metrics, Mapping):
        persistence_metrics = {}
    persistence = {
        **_threshold_status(metrics, thresholds, {"max_mae_ratio_vs_persistence"}),
        "metrics": persistence_metrics,
    }
    reason = threshold_result["reason"]
    if evaluator_status == "BLOCKED" and status != "FAIL":
        reason = "Temporal evaluator reported incomplete evidence; " + reason
    return {
        "status": status,
        "reason": reason,
        "evaluator_status": evaluator_status,
        "thresholds": threshold_result,
        "predictive": predictive,
        "process": process,
        "cases": result.get("cases", []),
        "blocked": result.get("blocked", []),
        "metrics": metrics,
        "uncertainty": uncertainty,
        "persistence": persistence,
        "day0_initialized": result.get("day0_initialized"),
        "leakage_detected": result.get("leakage_detected"),
    }


def _reviewer_identifier(reviewer: Any) -> str | None:
    if isinstance(reviewer, Mapping):
        reviewer = (
            reviewer.get("id")
            or reviewer.get("reviewer_id")
            or reviewer.get("name")
            or reviewer.get("reviewer")
        )
    if reviewer is None:
        return None
    text = str(reviewer).strip()
    return text or None


def _has_evidence(value: Any) -> bool:
    placeholders = {"", "x", "n/a", "na", "none", "pending", "tbd", "todo", "-"}
    if isinstance(value, str):
        text = value.strip()
        return len(text) >= 8 and text.lower() not in placeholders
    if isinstance(value, Mapping):
        return bool(value) and any(_has_evidence(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_evidence(item) for item in value)
    return False


_DEFAULT_REQUIRED_PHENOMENA = (
    "spiral_of_silence",
    "institutional_distrust",
    "influencer_vs_peer",
    "economic_interest",
    "identity_anchor",
    "strategic_voting",
)


def _expert_review_status(config: Mapping[str, Any]) -> dict[str, Any]:
    settings = config.get("expert_review", {})
    if not isinstance(settings, Mapping):
        return _blocked("expert_review must be a mapping")
    required = bool(settings.get("required", True))
    configured_path = settings.get("path")
    if not configured_path:
        return _blocked("Expert review is required but no path is configured")

    path = _resolve(REPO_ROOT, configured_path)
    if not path.is_file():
        return _blocked(f"Expert review file is missing: {path}")
    try:
        raw_bytes = path.read_bytes()
        review = yaml.safe_load(raw_bytes)
    except (OSError, yaml.YAMLError) as exc:
        return _blocked(f"Expert review YAML is invalid: {exc}")
    if not isinstance(review, Mapping):
        return _blocked("Expert review YAML must be a mapping")

    reasons: list[str] = []
    if str(review.get("status", "")).strip().lower() != "final":
        reasons.append("status must be final")
    human_signoff = review.get("human_signoff") is True
    if not human_signoff:
        reasons.append(
            "human_signoff must be true; an AI-assisted literature review is not human expert sign-off"
        )

    raw_roster = review.get("reviewers", [])
    if not isinstance(raw_roster, (list, tuple)):
        raw_roster = []
    roster_ids = [
        identifier
        for reviewer in raw_roster
        if (identifier := _reviewer_identifier(reviewer)) is not None
    ]
    duplicate_roster_ids = sorted(
        identifier for identifier, count in Counter(roster_ids).items() if count > 1
    )
    if duplicate_roster_ids:
        reasons.append("duplicate reviewer ids in roster: " + ", ".join(duplicate_roster_ids))
    roster = set(roster_ids)
    if len(roster) < 2:
        reasons.append("at least two distinct reviewers are required in the roster")

    raw_phenomena = review.get("phenomena", [])
    if not isinstance(raw_phenomena, (list, tuple)) or not raw_phenomena:
        reasons.append("at least one phenomenon is required")
        raw_phenomena = []
    by_id: dict[str, Mapping[str, Any]] = {}
    for index, phenomenon in enumerate(raw_phenomena):
        if not isinstance(phenomenon, Mapping):
            reasons.append(f"phenomenon {index} must be a mapping")
            continue
        identifier = str(phenomenon.get("id", index)).strip() or str(index)
        if identifier in by_id:
            reasons.append(f"duplicate phenomenon id: {identifier}")
        by_id[identifier] = phenomenon

    configured_required = settings.get("required_phenomena", review.get("required_phenomena"))
    if configured_required is None:
        required_phenomena = list(_DEFAULT_REQUIRED_PHENOMENA)
    elif isinstance(configured_required, (list, tuple)):
        required_phenomena = [
            str(value).strip() for value in configured_required if str(value).strip()
        ]
    else:
        required_phenomena = []
        reasons.append("required_phenomena must be a list")
    missing_required = sorted(set(required_phenomena) - set(by_id))
    if missing_required:
        reasons.append("required phenomena are missing: " + ", ".join(missing_required))

    allowed_classifications = review.get("classification_values", [])
    if not isinstance(allowed_classifications, (list, tuple)):
        allowed_classifications = []
    allowed = {str(value).strip() for value in allowed_classifications}
    invalid_phenomena: list[str] = []
    duplicate_reviews: list[dict[str, str]] = []
    all_reviewers: set[str] = set()
    agreements: list[float] = []
    phenomenon_agreements: dict[str, float] = {}
    required_set = set(required_phenomena)
    for identifier in sorted(by_id):
        phenomenon = by_id[identifier]
        reviews = phenomenon.get("reviews", [])
        expected_classification = str(phenomenon.get("expected_classification", "")).strip()
        if (
            not expected_classification
            or expected_classification.lower() in {"unreviewed", "pending", "draft"}
            or (allowed and expected_classification not in allowed)
        ):
            invalid_phenomena.append(identifier)
        if not isinstance(reviews, (list, tuple)):
            invalid_phenomena.append(identifier)
            continue
        valid_reviews: list[tuple[str, str]] = []
        seen_reviewers: set[str] = set()
        for entry in reviews:
            if not isinstance(entry, Mapping):
                invalid_phenomena.append(identifier)
                continue
            reviewer = _reviewer_identifier(entry.get("reviewer") or entry.get("reviewer_id"))
            if reviewer is not None:
                if reviewer in seen_reviewers:
                    duplicate_reviews.append({"phenomenon_id": identifier, "reviewer_id": reviewer})
                    invalid_phenomena.append(identifier)
                    continue
                seen_reviewers.add(reviewer)
            classification = str(entry.get("classification", "")).strip()
            evidence = entry.get("evidence")
            if (
                reviewer is None
                or reviewer not in roster
                or not classification
                or classification.lower() in {"unreviewed", "pending", "draft"}
                or (allowed and classification not in allowed)
                or not _has_evidence(evidence)
            ):
                invalid_phenomena.append(identifier)
                continue
            valid_reviews.append((reviewer, classification))
            all_reviewers.add(reviewer)
        reviewer_ids = [reviewer for reviewer, _classification in valid_reviews]
        if len(set(reviewer_ids)) < 2:
            invalid_phenomena.append(identifier)
            continue
        if expected_classification:
            phenomenon_agreement = sum(
                classification == expected_classification
                for _reviewer, classification in valid_reviews
            ) / len(valid_reviews)
            phenomenon_agreements[identifier] = float(phenomenon_agreement)
            if identifier in required_set:
                agreements.append(float(phenomenon_agreement))
    if invalid_phenomena:
        reasons.append(
            "each phenomenon requires a preregistered expected classification and at least two distinct rostered reviewers with valid classification and evidence: "
            + ", ".join(sorted(set(invalid_phenomena)))
        )
    if duplicate_reviews:
        duplicates = ", ".join(
            f"{item['phenomenon_id']}/{item['reviewer_id']}" for item in duplicate_reviews
        )
        reasons.append("duplicate reviewer votes are not allowed: " + duplicates)

    agreement = sum(agreements) / len(agreements) if agreements else math.nan
    if not math.isfinite(agreement) or agreement < 0.6:
        reasons.append("computed inter_rater_agreement must be at least 0.6")
    raw_agreement = review.get("inter_rater_agreement")
    if raw_agreement is not None:
        try:
            declared = float(raw_agreement)
        except (TypeError, ValueError):
            declared = math.nan
        if not math.isfinite(declared) or abs(declared - agreement) > 0.05:
            reasons.append("declared inter_rater_agreement does not match independent reviews")

    summary = {
        "review_id": review.get("review_id"),
        "review_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "review_type": review.get("review_type"),
        "ai_assisted": review.get("review_type") == "ai_assisted_literature_review",
        "human_signoff": human_signoff,
        "required": required,
        "n_reviewers": len(all_reviewers),
        "reviewers": sorted(all_reviewers),
        "n_phenomena": len(by_id),
        "required_phenomena": required_phenomena,
        "inter_rater_agreement": agreement if math.isfinite(agreement) else None,
        "phenomenon_agreement": phenomenon_agreements,
        "invalid_phenomena": sorted(set(invalid_phenomena)),
        "duplicate_reviews": duplicate_reviews,
        "duplicate_roster_ids": duplicate_roster_ids,
    }
    if reasons:
        return _blocked("Expert review is blocked: " + "; ".join(reasons), **summary)
    return {
        "status": "PASS",
        "reason": "Expert review is final, has explicit human sign-off, and is complete",
        **summary,
    }


def _safe_mechanism(
    name: str,
    function: Any,
    canonical: Sequence[Any],
    aliases: Mapping[str, Any],
) -> dict[str, Any]:
    result = _invoke(function, canonical, aliases)
    if not isinstance(result, Mapping):
        raise TypeError(f"{name} returned a non-mapping result")
    normalized = dict(result)
    status = _status(normalized)
    if status is not None:
        normalized["status"] = status
    return normalized


def _mechanism_results(
    training: Sequence[tuple[str, np.ndarray]],
    cases: Sequence[CaseSeries],
    candidate: Mapping[str, Any],
    config: Mapping[str, Any],
    preregistration: Mapping[str, Any],
    seed: int,
) -> dict[str, Any]:
    experiments_config = config.get("experiments", {})
    registry = (
        experiments_config.get("registry") if isinstance(experiments_config, Mapping) else None
    )
    registry_path = _resolve(REPO_ROOT, registry) if registry else None
    provenance = (
        experiments_config.get("provenance") if isinstance(experiments_config, Mapping) else None
    )
    if not provenance:
        raise ValueError("experiments.provenance is required")
    provenance_path = _resolve(REPO_ROOT, provenance)
    min_experiments = (
        experiments_config.get("min_experiments", 10)
        if isinstance(experiments_config, Mapping)
        else 10
    )
    min_sign_accuracy = (
        experiments_config.get("min_sign_accuracy", 0.70)
        if isinstance(experiments_config, Mapping)
        else 0.70
    )
    common = {
        "config": config,
        "configuration": config,
        "cfg": config,
        "preregistration": preregistration,
        "prereg": preregistration,
        "protocol": preregistration,
        "seed": seed,
        "master_seed": seed,
        "fold_seed": seed,
        "candidate": candidate,
        "base_params": candidate,
        "parameters": candidate,
        "parameter_values": candidate,
        "model": candidate,
        "cases": cases,
        "case_series": cases,
        "training_cases": training,
        "training_tuples": training,
        "training": training,
        "experiments": experiments_config,
        "experiment_config": experiments_config,
        "experiment_registry": experiments_config,
        "registry": registry_path,
        "registry_path": registry_path,
        "provenance": provenance_path,
        "provenance_path": provenance_path,
        "path": registry_path,
        "min_experiments": min_experiments,
        "min_sign_accuracy": min_sign_accuracy,
    }
    sensitivity = _safe_mechanism(
        "Morris sensitivity",
        morris_sensitivity,
        (training, config, preregistration, seed),
        common,
    )
    lod = _safe_mechanism(
        "LOD equivalence",
        lod_equivalence,
        (candidate, config, preregistration, seed),
        common,
    )
    quantization = _safe_mechanism(
        "Quantization dead-zone probe",
        quantization_dead_zone_probe,
        (candidate, config, preregistration, seed),
        common,
    )
    assimilation = _safe_mechanism(
        "Assimilation robustness",
        assimilation_robustness,
        (candidate, config, preregistration, seed),
        common,
    )
    experiments = _safe_mechanism(
        "Experiment registry",
        evaluate_experiment_registry,
        (config, preregistration, seed),
        common,
    )

    lod_status = _merge_statuses([lod, quantization])
    lod_reason = (
        "LOD equivalence and quantization checks passed"
        if lod_status == "PASS"
        else "LOD equivalence or quantization evidence failed or was incomplete"
    )
    lod_combined = {
        "status": lod_status,
        "reason": lod_reason,
        "lod": lod,
        "quantization": quantization,
        "metrics": {
            "lod": lod.get("metrics", {}),
            "quantization": quantization.get("metrics", {}),
        },
    }
    return {
        "sensitivity": sensitivity,
        "lod": lod_combined,
        "lod_equivalence": lod,
        "quantization": quantization,
        "assimilation": assimilation,
        "experiments": experiments,
    }


def _seal(
    config_path: str | Path,
    output_path: str | Path,
    seed: int | None = None,
) -> int:
    config = _load_config(_resolve(REPO_ROOT, config_path))
    if seed is not None:
        if isinstance(seed, bool) or seed < 0:
            raise ValueError("seed must be a non-negative integer")
        config["seed"] = int(seed)
        seeds = config.get("seeds")
        if isinstance(seeds, dict):
            seeds["master"] = int(seed)
            seeds["pythonhashseed"] = int(seed)
    dataset = config.get("dataset")
    if not isinstance(dataset, Mapping) or not dataset.get("root"):
        raise ValueError("config.dataset.root is required")
    dataset_root = _resolve(REPO_ROOT, dataset["root"])
    preregistration = build_preregistration(config, REPO_ROOT, dataset_root)
    sealed = seal_preregistration(preregistration, _resolve(REPO_ROOT, output_path))
    digest = sealed["seal"]["sha256"]
    print(json.dumps({"status": "sealed", "preregistration": str(output_path), "sha256": digest}))
    return EXIT_PASS


def _calibrate(
    preregistration_path: str | Path,
    candidate_path: str | Path,
    config_path: str | Path | None = None,
) -> int:
    preregistration, digest = _verified_preregistration(_resolve(REPO_ROOT, preregistration_path))
    config = _runtime_config(config_path, preregistration)
    target_variable = preregistration.get("target_variable")
    if not isinstance(target_variable, str) or not target_variable:
        target_variable = config["dataset"]["target_variable"]
    cases = load_cases(_dataset_root(preregistration), target_variable=target_variable, strict=True)
    supported = [case for case in cases if operator_supported(case)]
    if not supported:
        raise ValueError("no supported target cases are available for calibration")
    validation_config = config.get("validation", {})
    allow_synthetic = (
        bool(validation_config.get("allow_synthetic", False))
        if isinstance(validation_config, Mapping)
        else False
    )
    if not allow_synthetic and any(case.meta.get("is_synthetic", False) for case in supported):
        raise ValueError("synthetic cases are not allowed for real calibration")
    _require_compatible_cases(supported, context="calibration")
    training = _training_tuples(supported, config)
    seed = int(preregistration.get("seed", config.get("seed", 0)))
    calibrated = abc_smc_tier1(training, config, preregistration, seed)
    if not isinstance(calibrated, Mapping):
        raise ValueError("calibrator returned a non-mapping candidate")
    candidate = copy.deepcopy(dict(calibrated))
    candidate.setdefault("schema_version", "1.0")
    candidate.setdefault("generated_at", datetime.now(UTC).isoformat())
    candidate["role"] = "calibrator"
    candidate["method"] = "tier1_abc_smc"
    candidate["success"] = candidate.get("success") is True
    candidate["training_case_ids"] = [case.case_id for case in supported]
    candidate["code_commit"] = preregistration.get("code_commit")
    candidate["code_dirty_diff_sha256"] = preregistration.get("code_dirty_diff_sha256")
    candidate.setdefault("package_versions", _package_versions())
    candidate.setdefault("preregistration_sha256", digest)
    candidate = sign_artifact(candidate)
    _write_json(_resolve(REPO_ROOT, candidate_path), candidate)
    status = "FAIL" if candidate.get("success") is False else _status(candidate)
    print(
        json.dumps(
            {
                "status": candidate.get("status", "unknown"),
                "candidate": str(candidate_path),
                "preregistration_sha256": candidate.get("preregistration_sha256"),
            }
        )
    )
    if status == "FAIL" or candidate.get("success") is False:
        return EXIT_SCIENTIFIC_FAIL
    return EXIT_PASS


def _file_sha256(path: Path | None) -> str | None:
    if path is None or not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _validate(
    preregistration_path: str | Path,
    candidate_path: str | Path,
    output_dir: str | Path,
    config_path: str | Path | None = None,
) -> int:
    preregistration, digest = _verified_preregistration(_resolve(REPO_ROOT, preregistration_path))
    candidate = _load_candidate(_resolve(REPO_ROOT, candidate_path))
    candidate_digest = candidate.get("preregistration_sha256")
    if not isinstance(candidate_digest, str) or candidate_digest.strip().lower() != digest:
        raise ValueError(
            "candidate preregistration_sha256 does not match the sealed preregistration"
        )

    config = _runtime_config(config_path, preregistration)
    dataset_root = _dataset_root(preregistration)
    all_cases = load_cases(dataset_root, strict=True)
    target_variable = preregistration.get("target_variable")
    if not isinstance(target_variable, str) or not target_variable:
        target_variable = config["dataset"]["target_variable"]
    target_cases = load_cases(dataset_root, target_variable=target_variable, strict=True)
    supported = [case for case in target_cases if operator_supported(case)]
    if not supported:
        raise ValueError("no supported target cases are available for validation")
    _require_compatible_cases(supported, context="validation")
    _authenticate_candidate(
        candidate,
        preregistration,
        digest,
        [case.case_id for case in supported],
    )

    validation = config.get("validation", {})
    min_cases = int(validation.get("min_cases", 1)) if isinstance(validation, Mapping) else 1
    allow_synthetic = (
        bool(validation.get("allow_synthetic", False)) if isinstance(validation, Mapping) else False
    )
    require_identifiability = (
        bool(validation.get("require_identifiability", True))
        if isinstance(validation, Mapping)
        else True
    )
    data = _data_summary(
        all_cases,
        target_variable,
        min_cases=min_cases,
        allow_synthetic=allow_synthetic,
        require_identifiability=require_identifiability,
    )
    if not allow_synthetic and any(case.meta.get("is_synthetic", False) for case in supported):
        raise ValueError("synthetic cases are not allowed for real validation")
    training = _training_tuples(supported, config)
    seed = int(preregistration.get("seed", config.get("seed", 0)))
    leakage = _metamorphic_leakage_check(supported, candidate, config, preregistration, seed)
    temporal = _temporal_evaluation(supported, candidate, config, preregistration, seed)
    temporal["leakage"] = leakage
    temporal["day0_check"] = leakage

    mechanisms = _mechanism_results(training, supported, candidate, config, preregistration, seed)
    diagnostics = candidate.get("calibration_diagnostics", {})
    recovery = candidate.get("synthetic_recovery", {})
    calibration_evidence = {
        "status": _merge_statuses(
            [
                {"status": _status(candidate) or "BLOCKED"},
                {"status": _status(diagnostics) or "BLOCKED"},
                {"status": _status(recovery) or "BLOCKED"},
            ]
        ),
        "reason": "Calibration diagnostics and synthetic recovery",
        "diagnostics": diagnostics,
        "synthetic_recovery": recovery,
        "in_domain_mae": candidate.get("in_domain_mae"),
    }
    mechanisms["calibration"] = calibration_evidence
    process_metrics = temporal["metrics"].get("process", {})
    if not isinstance(process_metrics, Mapping):
        process_metrics = {}
    validation = config.get("validation", {})
    thresholds = validation.get("thresholds", {}) if isinstance(validation, Mapping) else {}
    if not isinstance(thresholds, Mapping):
        thresholds = {}
    mechanisms["process"] = {
        **_threshold_status(temporal["metrics"], thresholds, _PROCESS_THRESHOLDS),
        "metrics": process_metrics,
    }
    transfer_config = config.get("transfer", {})
    if isinstance(transfer_config, Mapping) and transfer_config.get("enabled") is False:
        transfer = {
            "status": "BLOCKED",
            "reason": "Leave-one-country-out transfer is required but disabled",
            "metrics": {"enabled": False},
        }
    else:
        transfer = _safe_mechanism(
            "Leave-one-country-out transfer",
            leave_one_country_out,
            (supported, config, preregistration, seed),
            {
                "cases": supported,
                "case_series": supported,
                "config": config,
                "configuration": config,
                "cfg": config,
                "preregistration": preregistration,
                "prereg": preregistration,
                "protocol": preregistration,
                "seed": seed,
                "master_seed": seed,
                "fold_seed": seed,
            },
        )
    expert_review = _expert_review_status(config)
    experiments_config = config.get("experiments", {})
    registry_value = (
        experiments_config.get("registry") if isinstance(experiments_config, Mapping) else None
    )
    review_settings = config.get("expert_review", {})
    review_value = review_settings.get("path") if isinstance(review_settings, Mapping) else None
    registry_path = _resolve(REPO_ROOT, registry_value) if registry_value else None
    review_path = _resolve(REPO_ROOT, review_value) if review_value else None
    dataset_manifest = preregistration.get("dataset", {})

    results = {
        "data": data,
        "temporal": temporal,
        "mechanisms": mechanisms,
        "transfer": transfer,
        "expert_review": expert_review,
        "provenance": {
            "seed": seed,
            "code_commit": preregistration.get("code_commit"),
            "code_dirty_diff_sha256": preregistration.get("code_dirty_diff_sha256"),
            "package_versions": _package_versions(),
            "preregistration_sha256": digest,
            "candidate_preregistration_sha256": candidate_digest,
            "dataset_tree_sha256": (
                dataset_manifest.get("tree_sha256")
                if isinstance(dataset_manifest, Mapping)
                else None
            ),
            "dataset_file_hashes": (
                dataset_manifest.get("file_hashes", {})
                if isinstance(dataset_manifest, Mapping)
                else {}
            ),
            "experiment_registry_sha256": _file_sha256(registry_path),
            "expert_review_sha256": _file_sha256(review_path),
        },
    }
    report = build_report(results, preregistration, candidate, REPO_ROOT)
    artifacts = write_artifacts(report, _resolve(REPO_ROOT, output_dir))
    status = str(report.get("status", "BLOCKED")).upper()
    print(
        json.dumps(
            {
                "status": status,
                "artifacts": artifacts,
                "preregistration_sha256": digest,
            }
        )
    )
    return _exit_code_for_status(status)


def _smoke(
    config_path: str | Path,
    output_dir: str | Path,
    seed: int | None = None,
) -> int:
    output = _resolve(REPO_ROOT, output_dir)
    preregistration_path = output / "preregistration.yaml"
    candidate_path = output / "candidate.json"
    seal_code = _seal(config_path, preregistration_path, seed=seed)
    if seal_code != EXIT_PASS:
        return seal_code
    calibrate_code = _calibrate(preregistration_path, candidate_path)
    if not candidate_path.is_file():
        return calibrate_code if calibrate_code != EXIT_PASS else EXIT_BLOCKED_OR_INVALID
    validate_code = _validate(preregistration_path, candidate_path, output)
    required = (
        preregistration_path,
        candidate_path,
        output / "report.json",
        output / "report.md",
        output / "metrics.csv",
        output / "manifest.json",
    )
    if all(path.is_file() for path in required):
        return EXIT_PASS
    return validate_code if validate_code != EXIT_PASS else EXIT_BLOCKED_OR_INVALID


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_validation_lab",
        description="Seal, calibrate, and independently validate MASSIVE models.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    seal_parser = subparsers.add_parser("seal", help="build and immutably seal a preregistration")
    seal_parser.add_argument("--config", required=True, help="validation YAML config")
    seal_parser.add_argument(
        "--output",
        "--out",
        "--preregistration",
        required=True,
        dest="output",
        help="preregistration YAML path",
    )
    seal_parser.add_argument("--seed", type=int, default=None, help="master seed override")

    calibrate_parser = subparsers.add_parser("calibrate", help="fit a train-only candidate")
    calibrate_parser.add_argument("--preregistration", "--prereg", required=True)
    calibrate_parser.add_argument(
        "--candidate", "--output", "--out", required=True, dest="candidate"
    )
    calibrate_parser.add_argument(
        "--config", default=None, help="optional config; defaults to the sealed config"
    )

    validate_parser = subparsers.add_parser("validate", help="independently validate a candidate")
    validate_parser.add_argument("--preregistration", "--prereg", required=True)
    validate_parser.add_argument("--candidate", required=True)
    validate_parser.add_argument("--output", "--out", required=True, dest="output")
    validate_parser.add_argument(
        "--config", default=None, help="optional config; defaults to the sealed config"
    )

    smoke_parser = subparsers.add_parser("smoke", help="run seal, calibrate, and validate")
    smoke_parser.add_argument("--config", required=True, help="validation YAML config")
    smoke_parser.add_argument("--output", "--out", required=True, dest="output")
    smoke_parser.add_argument("--seed", type=int, default=None, help="master seed override")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "seal":
            return _seal(args.config, args.output, seed=args.seed)
        if args.command == "calibrate":
            return _calibrate(args.preregistration, args.candidate, config_path=args.config)
        if args.command == "validate":
            return _validate(
                args.preregistration,
                args.candidate,
                args.output,
                config_path=args.config,
            )
        if args.command == "smoke":
            return _smoke(args.config, args.output, seed=args.seed)
        parser.error(f"unknown command: {args.command}")
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_BLOCKED_OR_INVALID
    return EXIT_BLOCKED_OR_INVALID


if __name__ == "__main__":
    raise SystemExit(main())

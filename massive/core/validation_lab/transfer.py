"""Fail-closed leave-one-country-out transfer validation.

Calibration receives only ``(case_id, train_values)`` tuples from countries
other than the held-out country.  Temporal evaluation receives the held-out
case only after that fold's candidate has been calibrated successfully.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import math
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .data import CaseSeries

# Module-level seams are intentional: tests and callers can inject dependencies
# without patching the calibration or forecasting modules globally.
abc_smc_tier1: Callable[..., Mapping[str, Any]] | None = None
evaluate_temporal_holdout: Callable[..., Mapping[str, Any]] | None = None

_MISSING = object()
_SUPPORTED_OPERATORS = {"std(opinion)", "std(opinion)/1.0"}


def _get(value: Any, *names: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        for name in names:
            if name in value:
                return value[name]
        for container_name in ("metadata", "meta", "properties"):
            container = value.get(container_name)
            if isinstance(container, Mapping):
                for name in names:
                    if name in container:
                        return container[name]
        return default
    for name in names:
        item = getattr(value, name, _MISSING)
        if item is not _MISSING:
            return item
    for container_name in ("metadata", "meta", "properties"):
        container = getattr(value, container_name, None)
        if isinstance(container, Mapping):
            for name in names:
                if name in container:
                    return container[name]
    return default


def _case_id(case: Any) -> str:
    value = _get(case, "case_id", "id", "name")
    if value is None or not str(value).strip():
        raise ValueError("case has no case_id")
    return str(value)


def _country(case: Any) -> str:
    value = _get(case, "country", "country_code", "country_name")
    if value is None or not str(value).strip():
        raise ValueError("case has no country")
    return str(value).strip().upper()


def _is_supported(case: Any) -> bool:
    for name in ("supported", "operator_supported", "is_supported", "observable_supported"):
        value = _get(case, name, default=_MISSING)
        if value is not _MISSING and value is False:
            return False
    operator = _get(case, "observation_operator", "operator")
    if operator is None:
        return True
    return re.sub(r"\s+", "", str(operator)) in _SUPPORTED_OPERATORS


def _compatibility_key(case: Any) -> tuple[str, str, str]:
    """Return the semantic observable identity used to prevent pooling."""
    target_variable = str(_get(case, "target_variable", default="") or "").strip()
    target_units = str(_get(case, "target_units", "units", default="") or "").strip()
    operator = str(_get(case, "observation_operator", "operator", default="") or "")
    return target_variable, target_units, re.sub(r"\s+", "", operator)


def _compatibility_groups(cases: Sequence[Any]) -> dict[tuple[str, str, str], list[Any]]:
    groups: dict[tuple[str, str, str], list[Any]] = {}
    for case in cases:
        groups.setdefault(_compatibility_key(case), []).append(case)
    return groups


def _training_slice(case: Any, config: Mapping) -> Any:
    """Return an isolated chronological training slice, never a full series."""
    for name in ("training_slice", "train", "training", "train_values", "y_train"):
        value = _get(case, name, default=_MISSING)
        if value is not _MISSING and value is not None:
            return copy.deepcopy(value)

    values = _get(case, "values", "observations", "y", "series")
    if values is None:
        raise ValueError("no chronological training slice is available")

    split = _get(case, "split", default={})
    indices = _get(split, "train_indices", "training_indices", default=_MISSING)
    if indices is _MISSING:
        indices = _get(case, "train_indices", "training_indices", default=_MISSING)
    if indices is not _MISSING and indices is not None:
        return copy.deepcopy(values[indices])

    train_end = _get(split, "train_end", "n_train", "train_size", default=_MISSING)
    if train_end is _MISSING:
        train_end = _get(case, "train_end", "n_train", "train_size", default=_MISSING)
    if train_end is not _MISSING and train_end is not None:
        return copy.deepcopy(values[: int(train_end)])

    timestamps = _get(case, "timestamps", "dates", "times")
    train_end_date = _get(split, "train_end_date", "training_end_date", default=_MISSING)
    if train_end_date is _MISSING:
        train_end_date = _get(case, "train_end_date", "training_end_date", default=_MISSING)
    if timestamps is not None and train_end_date is not _MISSING and train_end_date is not None:
        return copy.deepcopy(values[timestamps <= train_end_date])

    # CaseSeries has no split field; mirror data.temporal_split's explicit
    # dataset settings rather than accidentally calibrating on all observations.
    dataset = config.get("dataset") if isinstance(config, Mapping) else None
    if not isinstance(dataset, Mapping):
        raise ValueError("no chronological training slice is available")
    fraction = _finite_float(dataset.get("train_fraction"))
    minimum = dataset.get("min_train")
    if fraction is None or not 0.0 < fraction < 1.0:
        raise ValueError("dataset.train_fraction must be finite and strictly between 0 and 1")
    if isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 1:
        raise ValueError("dataset.min_train must be an integer >= 1")
    if len(values) < minimum + 1:
        raise ValueError(f"need at least min_train + 1 = {minimum + 1} observations")
    n_train = min(len(values) - 1, max(minimum, math.floor(len(values) * fraction)))
    return copy.deepcopy(values[:n_train])


def _finite_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _mean(values: Sequence[float]) -> float | None:
    finite = [value for value in values if math.isfinite(value)]
    return sum(finite) / len(finite) if finite else None


def _find_number(mapping: Any, names: Sequence[str]) -> float | None:
    if not isinstance(mapping, Mapping):
        return None
    lowered = {str(name).lower() for name in names}
    queue: list[tuple[Mapping[str, Any], int]] = [(mapping, 0)]
    while queue:
        current, depth = queue.pop(0)
        for key, value in current.items():
            if str(key).lower() in lowered:
                number = _finite_float(value)
                if number is not None:
                    return number
        if depth < 3:
            queue.extend(
                (value, depth + 1) for value in current.values() if isinstance(value, Mapping)
            )
    return None


def _evaluation_maes(evaluation: Any) -> tuple[float | None, float | None]:
    """Read both flat test results and the forecasting module's aggregate shape."""
    if not isinstance(evaluation, Mapping):
        return None, None
    aggregate = evaluation.get("aggregate")
    container = aggregate if isinstance(aggregate, Mapping) else evaluation
    model = container.get("model", evaluation)
    mae = _find_number(model, ("mae", "holdout_mae", "temporal_mae"))
    if mae is None:
        mae = _find_number(evaluation, ("mae", "holdout_mae", "temporal_mae"))
    persistence_mae = _find_number(
        container, ("persistence_mae", "baseline_mae", "persistence_baseline_mae")
    )
    if persistence_mae is None:
        persistence = container.get("persistence")
        if not isinstance(persistence, Mapping):
            baselines = container.get("baselines", container.get("baseline", {}))
            persistence = (
                baselines.get("persistence", baselines)
                if isinstance(baselines, Mapping)
                else baselines
            )
        persistence_mae = _find_number(persistence, ("mae", "persistence_mae"))
    return mae, persistence_mae


def _status(value: Any) -> str | None:
    if isinstance(value, Mapping):
        for key in ("status", "gate", "result"):
            if key in value:
                normalized = _status(value[key])
                if normalized is not None:
                    return normalized
        for key in ("success", "passed", "ok"):
            if isinstance(value.get(key), bool):
                return "PASS" if value[key] else "FAIL"
        return None
    if isinstance(value, bool):
        return "PASS" if value else "FAIL"
    if value is None:
        return None
    text = str(value).strip().upper()
    aliases = {
        "OK": "PASS",
        "PASSED": "PASS",
        "SUCCESS": "PASS",
        "FAILED": "FAIL",
        "FAILURE": "FAIL",
        "ERROR": "FAIL",
    }
    text = aliases.get(text, text)
    return text if text in {"PASS", "FAIL", "BLOCKED"} else None


def _candidate_is_usable(candidate: Any) -> bool:
    if not isinstance(candidate, Mapping):
        return False
    raw_status = candidate.get("status")
    status = _status(raw_status)
    if raw_status is not None and status is None:
        return False
    if status in {"FAIL", "BLOCKED"} or candidate.get("success") is False:
        return False
    return candidate.get("params") is not None


def _reason(value: Any, default: str = "") -> str:
    if isinstance(value, Mapping):
        for key in ("reason", "message", "detail", "blocked_reason", "failure_reason", "failure"):
            text = value.get(key)
            if text:
                return str(text)
        gate = value.get("gate")
        if isinstance(gate, Mapping):
            return _reason(gate, default)
    return default


def _load_dependency(name: str, module_name: str) -> tuple[Callable[..., Any] | None, str | None]:
    local = globals().get(name)
    if callable(local):
        return local, None
    try:
        function = getattr(importlib.import_module(module_name), name)
    except (ImportError, AttributeError) as exc:
        return None, f"{module_name}.{name} is unavailable: {exc}"
    return (
        (function, None) if callable(function) else (None, f"{module_name}.{name} is not callable")
    )


def _in_domain_reference(candidate: Any, config: Mapping, preregistration: Mapping) -> float | None:
    names = (
        "in_domain_mae",
        "in_domain_reference",
        "in_domain_reference_mae",
        "training_mae",
        "train_mae",
        "calibration_mae",
        "mean_training_mae",
    )
    reference = _find_number(candidate, names)
    if reference is not None:
        return reference
    transfer_config = config.get("transfer", {}) if isinstance(config, Mapping) else {}
    reference = _find_number(transfer_config, names)
    if reference is not None:
        return reference
    thresholds = (
        preregistration.get("thresholds", {}) if isinstance(preregistration, Mapping) else {}
    )
    transfer_thresholds = thresholds.get("transfer", {}) if isinstance(thresholds, Mapping) else {}
    return _find_number(transfer_thresholds, names)


def _blocked(reason: str, **extra: Any) -> dict[str, Any]:
    result = {
        "status": "BLOCKED",
        "gate": {"status": "BLOCKED", "reason": reason},
        "folds": [],
        "metrics": {},
        "limitations": [reason],
    }
    result.update(extra)
    return result


def leave_one_country_out(
    cases: Sequence[CaseSeries],
    config: Mapping,
    preregistration: Mapping,
    seed: int,
) -> dict[str, Any]:
    """Calibrate on other countries and evaluate each held-out country."""
    if isinstance(cases, (str, bytes)) or not isinstance(cases, Sequence):
        return _blocked("cases must be a sequence")
    if not isinstance(config, Mapping) or not isinstance(preregistration, Mapping):
        return _blocked("config and preregistration must be mappings")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        return _blocked("seed must be a non-negative integer")

    supported: list[Any] = []
    unsupported: list[str] = []
    for case in cases:
        try:
            identifier = _case_id(case)
        except ValueError as exc:
            return _blocked(f"Unsupported case cannot be identified: {exc}")
        if _is_supported(case):
            supported.append(case)
        else:
            unsupported.append(identifier)

    try:
        countries = sorted({_country(case) for case in supported})
    except ValueError as exc:
        return _blocked(str(exc), unsupported_cases=unsupported)
    identifiers = [_case_id(case) for case in supported]
    if len(identifiers) != len(set(identifiers)):
        return _blocked(
            "Supported cases have duplicate case_id values", unsupported_cases=unsupported
        )

    compatibility_groups = _compatibility_groups(supported)
    if len(compatibility_groups) > 1:
        group_details = [
            {
                "target_variable": key[0],
                "target_units": key[1],
                "observation_operator": key[2],
                "case_ids": [_case_id(case) for case in grouped],
            }
            for key, grouped in sorted(compatibility_groups.items())
        ]
        return _blocked(
            "Incompatible target_variable, target_units, or normalized observation_operator; "
            "transfer cases must share one observable",
            compatibility_groups=group_details,
            unsupported_cases=unsupported,
        )

    transfer_config = config.get("transfer", {})
    if not isinstance(transfer_config, Mapping):
        return _blocked("config.transfer must be a mapping", unsupported_cases=unsupported)
    min_countries = transfer_config.get("min_countries", 3)
    if isinstance(min_countries, bool) or not isinstance(min_countries, int) or min_countries < 2:
        return _blocked(
            "config.transfer.min_countries must be an integer >= 2", unsupported_cases=unsupported
        )
    if len(countries) < min_countries:
        return _blocked(
            f"Leave-one-country-out transfer requires at least {min_countries} supported countries; found {len(countries)}",
            countries=countries,
            n_countries=len(countries),
            min_countries=min_countries,
            unsupported_cases=unsupported,
        )

    training_by_id: dict[str, tuple[str, Any]] = {}
    for case in supported:
        identifier = _case_id(case)
        try:
            training_by_id[identifier] = (identifier, _training_slice(case, config))
        except (TypeError, ValueError, IndexError, KeyError) as exc:
            return _blocked(
                f"Case {identifier!r} has no isolated chronological training slice: {exc}",
                countries=countries,
                unsupported_cases=unsupported,
            )

    max_out_in_ratio = transfer_config.get("max_out_in_ratio", 2.0)
    if max_out_in_ratio is None:
        thresholds = preregistration.get("thresholds", {})
        max_out_in_ratio = thresholds.get("transfer", {}).get("max_out_in_ratio", 2.0)
    ratio_threshold = _finite_float(max_out_in_ratio)
    if ratio_threshold is None or ratio_threshold <= 0:
        return _blocked(
            "Transfer max_out_in_ratio threshold must be positive and finite", countries=countries
        )

    calibrator, calibrator_error = _load_dependency(
        "abc_smc_tier1", "massive.core.validation_lab.calibration"
    )
    evaluator, evaluator_error = _load_dependency(
        "evaluate_temporal_holdout", "massive.core.validation_lab.forecasting"
    )
    missing = [item for item in (calibrator_error, evaluator_error) if item]
    if missing or calibrator is None or evaluator is None:
        return _blocked(
            "Transfer evaluation is blocked by unavailable dependencies: " + "; ".join(missing),
            countries=countries,
            missing_dependencies=missing,
            unsupported_cases=unsupported,
        )

    folds: list[dict[str, Any]] = []
    for held_out_country in countries:
        held_out_cases = sorted(
            (case for case in supported if _country(case) == held_out_country), key=_case_id
        )
        training = sorted(
            (
                training_by_id[_case_id(case)]
                for case in supported
                if _country(case) != held_out_country
            ),
            key=lambda item: item[0],
        )
        fold_seed = int.from_bytes(
            hashlib.sha256(f"{seed}:{held_out_country}".encode()).digest()[:4], "big"
        )
        fold: dict[str, Any] = {
            "country": held_out_country,
            "held_out_case_ids": [_case_id(case) for case in held_out_cases],
            "training_case_ids": [identifier for identifier, _ in training],
            "training_countries": sorted(
                {_country(case) for case in supported if _country(case) != held_out_country}
            ),
            "seed": fold_seed,
            "cases": [],
        }
        try:
            candidate = calibrator(training, config, preregistration, fold_seed)
        except Exception as exc:
            fold.update(
                status="BLOCKED",
                reason=f"Calibration failed for held-out country {held_out_country!r}: {exc}",
            )
            folds.append(fold)
            continue
        if not _candidate_is_usable(candidate):
            fold.update(status="BLOCKED", reason="Calibrator returned no usable candidate")
            folds.append(fold)
            continue

        reference = _in_domain_reference(candidate, config, preregistration)
        if reference is not None and reference <= 0:
            reference = None
        case_rows: list[dict[str, Any]] = []
        for case in held_out_cases:
            row: dict[str, Any] = {"case_id": _case_id(case), "country": held_out_country}
            try:
                evaluation = evaluator(case, candidate, config, fold_seed)
            except Exception as exc:
                row.update(status="BLOCKED", reason=f"Temporal evaluation failed: {exc}")
                case_rows.append(row)
                continue
            mae, persistence_mae = _evaluation_maes(evaluation)
            if mae is not None and mae < 0:
                mae = None
            if persistence_mae is not None and persistence_mae < 0:
                persistence_mae = None
            evaluation_status = _status(evaluation)
            if evaluation_status in {"FAIL", "BLOCKED"}:
                row["status"] = evaluation_status
            elif mae is None or persistence_mae is None:
                row["status"] = "BLOCKED"
            else:
                row["status"] = "PASS" if mae < persistence_mae else "FAIL"
            row.update(
                mae=mae,
                persistence_mae=persistence_mae,
                beats_persistence=(
                    mae < persistence_mae
                    if mae is not None and persistence_mae is not None
                    else None
                ),
            )
            if row["status"] == "BLOCKED":
                row["reason"] = _reason(
                    evaluation,
                    "Temporal evaluation lacks finite non-negative MAE or persistence MAE",
                )
            elif row["status"] == "FAIL":
                row["reason"] = _reason(evaluation, "Held-out MAE did not beat persistence")
            else:
                row["reason"] = _reason(evaluation, "Held-out MAE beat persistence")
            case_rows.append(row)

        complete = [
            row
            for row in case_rows
            if row.get("mae") is not None and row.get("persistence_mae") is not None
        ]
        mae = _mean([row["mae"] for row in complete])
        persistence_mae = _mean([row["persistence_mae"] for row in complete])
        beats_persistence = (
            mae < persistence_mae if mae is not None and persistence_mae is not None else None
        )
        out_in_ratio = mae / reference if mae is not None and reference is not None else None
        statuses = [row["status"] for row in case_rows]
        if (
            "FAIL" in statuses
            or beats_persistence is False
            or (out_in_ratio is not None and out_in_ratio > ratio_threshold)
        ):
            fold_status = "FAIL"
        elif (
            "BLOCKED" in statuses
            or not case_rows
            or beats_persistence is None
            or out_in_ratio is None
        ):
            fold_status = "BLOCKED"
        else:
            fold_status = "PASS"
        reasons = [row["reason"] for row in case_rows if row.get("reason")]
        missing_bits = []
        if reference is None:
            missing_bits.append("positive finite in-domain reference MAE")
        if mae is None:
            missing_bits.append("held-out MAE")
        if persistence_mae is None:
            missing_bits.append("persistence MAE")
        if fold_status == "PASS":
            fold_reason = "Transfer thresholds passed for this held-out country"
        elif fold_status == "FAIL":
            fold_reason = "; ".join(reasons) or "Transfer thresholds failed"
        else:
            fold_reason = "; ".join(reasons + missing_bits) or "Transfer evidence is incomplete"
        fold.update(
            status=fold_status,
            reason=fold_reason,
            mae=mae,
            persistence_mae=persistence_mae,
            in_domain_mae=reference,
            out_in_ratio=out_in_ratio,
            beats_persistence=beats_persistence,
            cases=case_rows,
        )
        folds.append(fold)

    fold_statuses = [fold["status"] for fold in folds]
    overall_status = (
        "FAIL"
        if "FAIL" in fold_statuses
        else ("BLOCKED" if "BLOCKED" in fold_statuses or not folds else "PASS")
    )
    summary = {
        "n_folds": len(folds),
        "n_pass": fold_statuses.count("PASS"),
        "n_fail": fold_statuses.count("FAIL"),
        "n_blocked": fold_statuses.count("BLOCKED"),
        "mean_mae": _mean([fold["mae"] for fold in folds if fold.get("mae") is not None]),
        "mean_persistence_mae": _mean(
            [fold["persistence_mae"] for fold in folds if fold.get("persistence_mae") is not None]
        ),
        "max_out_in_ratio": max(
            (fold["out_in_ratio"] for fold in folds if fold.get("out_in_ratio") is not None),
            default=None,
        ),
        "max_out_in_ratio_threshold": ratio_threshold,
    }
    limitations = [
        "Out/in MAE compares held-out error with in-sample calibration error; it includes training-fit quality and is not a pure domain-shift estimate."
    ]
    if unsupported:
        limitations.append("Unsupported cases excluded from transfer: " + ", ".join(unsupported))
    if overall_status != "PASS":
        limitations.append("Transfer evidence is incomplete or failed; see per-fold reasons")
    return {
        "status": overall_status,
        "gate": {
            "status": overall_status,
            "reason": (
                "All transfer folds passed"
                if overall_status == "PASS"
                else "See per-fold transfer results"
            ),
            "max_out_in_ratio": ratio_threshold,
        },
        "countries": countries,
        "n_countries": len(countries),
        "min_countries": min_countries,
        "unsupported_cases": unsupported,
        "folds": folds,
        "metrics": summary,
        "limitations": limitations,
    }

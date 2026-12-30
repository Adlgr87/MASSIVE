from __future__ import annotations

import csv
import dataclasses
import hashlib
import importlib.metadata
import io
import json
import math
import platform
import re
import subprocess
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

import numpy as np

from massive.core.validation_lab.preregistration import verify_artifact

PROJECT_DESCRIPTION = (
    "Mathematical Architecture for Scalable Social Interactions and Virtual Engine"
)
REPORT_SCHEMA_VERSION = "1.0"
_GATE_ORDER = ("G0", "G1", "G2", "G3", "G4", "T4", "T5", "T6", "T7")
_STATUSES = {"PASS", "FAIL", "BLOCKED"}
_LOCAL_PATH = re.compile(
    r"(?<![\w:])(?:/(?:home|Users|tmp|var|opt|workspace|mnt|private)/[^\s\"'<>]+)"
)
_WINDOWS_PATH = re.compile(r"(?<![\w])[A-Za-z]:\\[^\s\"'<>]+")


def _redact_text(value: Any) -> str:
    text = str(value)
    text = _LOCAL_PATH.sub("<redacted-path>", text)
    text = _WINDOWS_PATH.sub("<redacted-path>", text)
    if text.startswith("/") and not text.startswith("//"):
        return "<redacted-path>"
    return text


def _sanitize(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return _redact_text(value) if isinstance(value, str) else value
    if isinstance(value, Path):
        return _redact_text(value)
    if isinstance(value, Mapping):
        return {_redact_text(key): _sanitize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [_sanitize(item) for item in sorted(value, key=str)]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _sanitize(dataclasses.asdict(value))
    if np is not None and isinstance(value, np.generic):
        return _sanitize(value.item())
    if np is not None and isinstance(value, np.ndarray):
        return _sanitize(value.tolist())
    if isinstance(value, Enum):
        return _sanitize(value.value)
    if isinstance(value, datetime):
        return value.isoformat()
    return _redact_text(value)


def _child_path(path: str, key: Any) -> str:
    text = str(key)
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", text):
        return f"{path}.{text}"
    return f"{path}[{json.dumps(text, ensure_ascii=False)}]"


def _strict_jsonable(
    value: Any, path: str = "$", conversions: list[dict[str, Any]] | None = None
) -> Any:
    if conversions is None:
        conversions = []
    if value is None or isinstance(value, (bool, int, str)):
        return _redact_text(value) if isinstance(value, str) else value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        original = "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
        conversions.append(
            {
                "path": path,
                "original": original,
                "replacement": None,
                "reason": "non-finite float is not valid strict JSON",
            }
        )
        return None
    if isinstance(value, Mapping):
        return {
            _redact_text(key): _strict_jsonable(item, _child_path(path, key), conversions)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _strict_jsonable(item, f"{path}[{index}]", conversions)
            for index, item in enumerate(value)
        ]
    if isinstance(value, (set, frozenset)):
        ordered = sorted(value, key=str)
        return [
            _strict_jsonable(item, f"{path}[{index}]", conversions)
            for index, item in enumerate(ordered)
        ]
    if isinstance(value, Path):
        return _redact_text(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _strict_jsonable(dataclasses.asdict(value), path, conversions)
    if np is not None and isinstance(value, np.generic):
        return _strict_jsonable(value.item(), path, conversions)
    if np is not None and isinstance(value, np.ndarray):
        return _strict_jsonable(value.tolist(), path, conversions)
    if isinstance(value, Enum):
        return _strict_jsonable(value.value, path, conversions)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes):
        try:
            converted = value.decode("utf-8")
        except UnicodeDecodeError:
            converted = value.hex()
        conversions.append(
            {
                "path": path,
                "original": f"bytes[{len(value)}]",
                "replacement": converted,
                "reason": "bytes are not a JSON type",
            }
        )
        return _redact_text(converted)
    converted = _redact_text(value)
    conversions.append(
        {
            "path": path,
            "original": type(value).__name__,
            "replacement": converted,
            "reason": "object is not a JSON type",
        }
    )
    return converted


def _canonical_hash(value: Any) -> str:
    safe = _strict_jsonable(value)
    payload = json.dumps(
        safe, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _hash_from(mapping: Any, keys: Sequence[str]) -> str | None:
    if not isinstance(mapping, Mapping):
        return None
    containers = [mapping]
    for name in ("provenance", "seal", "metadata"):
        nested = mapping.get(name)
        if isinstance(nested, Mapping):
            containers.append(nested)
    for container in containers:
        for key in keys:
            value = container.get(key)
            if isinstance(value, Mapping):
                value = value.get("sha256", value.get("hash"))
            if value is not None and str(value).strip():
                return str(value).strip().lower()
    return None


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
        if value.get("leakage_detected") is True or value.get("day0_initialized") is False:
            return "FAIL"
        if value.get("leakage_detected") is False and value.get("day0_initialized") is True:
            return "PASS"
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
    return text if text in _STATUSES else None


def _reason(value: Any, default: str = "") -> str:
    if isinstance(value, Mapping):
        for key in ("reason", "message", "detail", "blocked_reason", "failure_reason"):
            text = value.get(key)
            if text:
                return str(text)
        gate = value.get("gate")
        if isinstance(gate, Mapping):
            return _reason(gate, default)
    return default


def _merge_statuses(statuses: Sequence[str | None]) -> str:
    normalized = [status for status in statuses if status in _STATUSES]
    if "FAIL" in normalized:
        return "FAIL"
    if "BLOCKED" in normalized or not normalized or any(status is None for status in statuses):
        return "BLOCKED"
    return "PASS"


def _combined_reason(status: str, sources: Sequence[Any], default: str) -> str:
    if status == "PASS":
        return "All required evidence passed"
    reasons = []
    for source in sources:
        text = _reason(source)
        if text and text not in reasons:
            reasons.append(text)
    if reasons:
        return "; ".join(reasons)
    return default


def _gate(status: str, reason: str, **details: Any) -> dict[str, Any]:
    return {"status": status, "reason": reason, "details": _sanitize(details)}


def _first_present(mapping: Mapping[str, Any], names: Sequence[str]) -> Any:
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return None


def _package_versions() -> dict[str, str]:
    versions = {"python": platform.python_version()}
    for package in ("massive", "numpy", "scipy", "pyyaml", "pandas", "pytest"):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            continue
    return versions


def _git_commit(repo_root: Path) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip() or None


def _as_limitations(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Sequence):
        return [str(item) for item in value if item is not None]
    return [str(value)]


def _metric_mapping(component: Any) -> dict[str, Any]:
    if not isinstance(component, Mapping):
        return {}
    metrics = component.get("metrics")
    if isinstance(metrics, Mapping):
        return dict(metrics)
    scalar_keys = {
        "mae",
        "rmse",
        "r2",
        "coverage",
        "coverage_90",
        "ece",
        "crps",
        "persistence_mae",
        "out_in_ratio",
        "beats_persistence",
        "n_cases",
        "n_folds",
    }
    return {key: value for key, value in component.items() if key in scalar_keys}


def _test_detail(source: Any, fallback_reason: str) -> dict[str, Any]:
    status = _status(source)
    if status is None:
        status = "BLOCKED"
    detail = {
        "status": status,
        "reason": _reason(
            source, fallback_reason if status == "BLOCKED" else "Required evidence passed"
        ),
    }
    if isinstance(source, Mapping):
        metrics = _metric_mapping(source)
        if metrics:
            detail["metrics"] = _sanitize(metrics)
        detail["details"] = _sanitize(source)
    return detail


def build_report(
    results: Mapping,
    preregistration: Mapping,
    candidate: Mapping | None,
    repo_root: Path,
    *,
    key_file: Path | str | None = None,
) -> dict[str, Any]:
    results = results if isinstance(results, Mapping) else {}
    preregistration = preregistration if isinstance(preregistration, Mapping) else {}
    candidate = candidate if isinstance(candidate, Mapping) else None
    repo_root = Path(repo_root)

    data = results.get("data")
    leakage_check = results.get("leakage_check")
    temporal = results.get("temporal")
    mechanisms = results.get("mechanisms", {})
    transfer = results.get("transfer")
    expert_review = results.get("expert_review")
    assimilation = results.get("assimilation")
    experiments = results.get("experiments")
    environment = results.get("environment")
    mechanisms = mechanisms if isinstance(mechanisms, Mapping) else {}

    preregistration_hash = _hash_from(
        preregistration,
        ("canonical_sha256", "preregistration_sha256", "payload_sha256", "sha256", "hash"),
    )
    preregistration_hash_declared = preregistration_hash is not None
    if preregistration_hash is None:
        preregistration_hash = _canonical_hash(preregistration)
    candidate_preregistration_hash = _hash_from(
        candidate, ("preregistration_sha256", "preregistration_hash", "prereg_sha256")
    )
    candidate_hash = _hash_from(
        candidate, ("candidate_sha256", "artifact_sha256", "sha256", "hash")
    )
    candidate_authenticated = False
    if candidate is not None:
        try:
            candidate_authenticated = verify_artifact(candidate, key_file=key_file)
        except (OSError, TypeError, ValueError):
            candidate_authenticated = False
    if candidate_hash is None and candidate is not None:
        candidate_hash = _canonical_hash(candidate)
    hash_mismatch = bool(
        preregistration_hash_declared
        and candidate_preregistration_hash
        and candidate_preregistration_hash != preregistration_hash
    )

    seal = preregistration.get("seal", {})
    seal_verified = seal.get("verified") if isinstance(seal, Mapping) else None
    seal_authenticated = seal.get("authenticated") is True if isinstance(seal, Mapping) else False
    explicitly_unsealed = (
        not isinstance(seal, Mapping)
        or not bool(seal)
        or preregistration.get("sealed") is False
        or preregistration.get("verified") is False
        or seal_verified is False
    )
    identity_mismatch = (
        isinstance(preregistration.get("project_description"), str)
        and preregistration.get("project_description") != PROJECT_DESCRIPTION
    )
    if hash_mismatch:
        g1_status = "FAIL"
        g1_reason = "Candidate preregistration hash does not match the sealed preregistration hash"
    elif identity_mismatch:
        g1_status = "FAIL"
        g1_reason = "Preregistration project identity is not canonical"
    elif explicitly_unsealed:
        g1_status = "FAIL"
        g1_reason = "Preregistration is explicitly unsealed or failed verification"
    elif not seal_authenticated:
        g1_status = "BLOCKED"
        g1_reason = "An authenticated preregistration seal is required"
    elif not candidate_authenticated:
        g1_status = "BLOCKED"
        g1_reason = "An HMAC-authenticated candidate artifact is required"
    elif (
        candidate is None or not preregistration_hash_declared or not candidate_preregistration_hash
    ):
        g1_status = "BLOCKED"
        g1_reason = "Sealed preregistration hash and candidate hash binding are required"
    else:
        g1_status = "PASS"
        g1_reason = "Candidate is bound to the authenticated preregistration hash"
    gates: dict[str, dict[str, Any]] = {
        "G1": _gate(
            g1_status,
            g1_reason,
            preregistration_sha256=preregistration_hash,
            candidate_preregistration_sha256=candidate_preregistration_hash,
            candidate_authenticated=candidate_authenticated,
            hash_mismatch=hash_mismatch,
        )
    }

    identifiability = data.get("identifiability") if isinstance(data, Mapping) else None
    g0_sources = [data] if identifiability is None else [data, identifiability]
    g0_status = _merge_statuses([_status(source) for source in g0_sources])
    gates["G0"] = _gate(
        g0_status,
        _combined_reason(g0_status, g0_sources, "Data and identifiability evidence are missing"),
        data=_metric_mapping(data),
        identifiability=identifiability,
    )

    temporal_mapping = temporal if isinstance(temporal, Mapping) else {}
    leakage_sources = [
        temporal_mapping[key]
        for key in ("day0", "day0_check", "leakage", "leakage_check", "no_leakage")
        if key in temporal_mapping
    ]
    leakage_sources = [source for source in (leakage_check, *leakage_sources) if source is not None]
    if leakage_sources:
        g2_status = _merge_statuses([_status(source) for source in leakage_sources])
        g2_reason = _combined_reason(
            g2_status, leakage_sources, "Day-0 and leakage evidence are missing"
        )
    elif (
        temporal_mapping.get("leakage_detected") is True
        or temporal_mapping.get("day0_initialized") is False
    ):
        g2_status = "FAIL"
        g2_reason = "Temporal validation reports leakage or non-day-0 initialization"
    elif (
        temporal_mapping.get("leakage_detected") is False
        and temporal_mapping.get("day0_initialized") is True
    ):
        g2_status = "PASS"
        g2_reason = "Temporal validation reports day-0 initialization and no leakage"
    else:
        g2_status = "BLOCKED"
        g2_reason = "Explicit day-0 and no-leakage evidence is required"
    gates["G2"] = _gate(g2_status, g2_reason, temporal=_metric_mapping(temporal))

    process = _first_present(
        mechanisms,
        ("process", "process_fidelity", "trajectory", "trajectory_fidelity", "distribution"),
    )
    if process is None and _status(mechanisms) is not None:
        process = mechanisms
    if process is None:
        process = temporal
    predictive = _first_present(temporal_mapping, ("predictive", "point_forecast")) or temporal
    g3_sources = [predictive, process]
    g3_status = _merge_statuses([_status(source) for source in g3_sources])
    gates["G3"] = _gate(
        g3_status,
        _combined_reason(g3_status, g3_sources, "Predictive and process evidence are missing"),
        temporal=_metric_mapping(predictive),
        process=_metric_mapping(process),
    )

    uncertainty = _first_present(
        temporal_mapping,
        ("uncertainty", "intervals", "interval_metrics", "coverage", "calibration"),
    )
    if uncertainty is not None:
        g4_status = _status(uncertainty)
        g4_reason = _reason(
            uncertainty,
            (
                "Uncertainty evidence is incomplete"
                if g4_status in {None, "BLOCKED"}
                else "Uncertainty evidence passed"
            ),
        )
    else:
        g4_status = "BLOCKED"
        g4_reason = "Uncertainty coverage and calibration evidence are required"
    gates["G4"] = _gate(
        g4_status if g4_status is not None else "BLOCKED",
        g4_reason,
        uncertainty=_metric_mapping(uncertainty),
        temporal=_metric_mapping(temporal),
    )

    experiments = (
        experiments
        if experiments is not None
        else _first_present(mechanisms, ("experiments", "experiment_registry", "t4", "T4"))
    )
    lod = _first_present(mechanisms, ("lod", "level_of_detail", "t5", "T5"))
    quantization = _first_present(
        mechanisms, ("quantization", "t5_quantization", "T5_quantization")
    )
    sensitivity = _first_present(mechanisms, ("sensitivity", "morris", "sobol", "t6", "T6"))
    calibration_component = _first_present(
        mechanisms, ("calibration", "abc_smc", "synthetic_recovery", "calibration_diagnostics")
    )
    assimilation_component = assimilation
    if assimilation_component is None:
        assimilation_component = mechanisms.get("assimilation")
    t4_status = _status(experiments)
    t5_status = _merge_statuses([_status(lod), _status(quantization)])
    t6_status = _merge_statuses(
        [_status(sensitivity), _status(assimilation_component), _status(calibration_component)]
    )
    t7_status = _merge_statuses([_status(transfer), _status(expert_review)])
    gates["T4"] = _gate(
        t4_status or "BLOCKED",
        _combined_reason(
            t4_status or "BLOCKED", [experiments], "Real experiment evidence is required"
        ),
        experiments=_metric_mapping(experiments),
    )
    gates["T5"] = _gate(
        t5_status,
        _combined_reason(
            t5_status, [lod, quantization], "LOD and quantization fidelity evidence are required"
        ),
        lod=_metric_mapping(lod),
        quantization=_metric_mapping(quantization),
    )
    gates["T6"] = _gate(
        t6_status,
        _combined_reason(
            t6_status,
            [sensitivity, assimilation_component, calibration_component],
            "Sensitivity, assimilation, and calibration recovery evidence are required",
        ),
        sensitivity=_metric_mapping(sensitivity),
        assimilation=_metric_mapping(assimilation_component),
        calibration=_metric_mapping(calibration_component),
    )
    gates["T7"] = _gate(
        t7_status,
        _combined_reason(
            t7_status,
            [transfer, expert_review],
            "Transfer evidence and structured expert review are required",
        ),
        transfer=_metric_mapping(transfer),
        expert_review=_metric_mapping(expert_review),
    )
    gates = {name: gates[name] for name in _GATE_ORDER}

    gate_statuses = [gate["status"] for gate in gates.values()]
    overall_status = _merge_statuses(gate_statuses)

    metrics: dict[str, Any] = {}
    for name, component in results.items():
        metrics[str(name)] = _sanitize(_metric_mapping(component))
    metrics["gate_counts"] = {
        status: gate_statuses.count(status) for status in ("PASS", "FAIL", "BLOCKED")
    }

    tests = {
        "T1": _test_detail(
            _first_present(temporal_mapping, ("temporal_holdout", "t1", "T1")) or temporal,
            "Temporal holdout evidence is required",
        ),
        "T2": _test_detail(
            _first_present(temporal_mapping, ("persistence", "baselines", "t2", "T2")) or temporal,
            "Persistence comparison evidence is required",
        ),
        "T3": _test_detail(process, "Process fidelity evidence is required"),
        "T4": _test_detail(experiments, "Real experiment evidence is required"),
        "T5": _test_detail(
            {
                "status": t5_status,
                "reason": gates["T5"]["reason"],
                "lod": lod,
                "quantization": quantization,
            },
            "LOD and quantization fidelity evidence are required",
        ),
        "T6": _test_detail(
            {
                "status": t6_status,
                "reason": gates["T6"]["reason"],
                "sensitivity": sensitivity,
                "assimilation": assimilation_component,
                "calibration": calibration_component,
            },
            "Sensitivity, assimilation, and calibration recovery evidence are required",
        ),
        "T7": _test_detail(
            {
                "status": t7_status,
                "reason": gates["T7"]["reason"],
                "transfer": transfer,
                "expert_review": expert_review,
            },
            "Transfer evidence and structured expert review are required",
        ),
    }

    domain_of_validity = preregistration.get(
        "domain_of_validity",
        "Only the preregistered observables, countries, periods, and supported observation operators; no extrapolation is claimed.",
    )
    limitations = _as_limitations(preregistration.get("limitations"))
    for component in results.values():
        if isinstance(component, Mapping):
            limitations.extend(_as_limitations(component.get("limitations")))
    for name, gate in gates.items():
        if gate["status"] == "BLOCKED":
            limitations.append(f"{name} blocked: {gate['reason']}")
    if hash_mismatch:
        limitations.append(
            "Candidate/preregistration hash mismatch invalidates this validation run"
        )
    limitations.extend(
        [
            "Domain of validity: " + str(domain_of_validity),
            "Synthetic smoke evidence, if present, is not real-world validation.",
        ]
    )
    limitations = list(dict.fromkeys(limitations))

    seed = None
    for container in (preregistration, candidate, results.get("provenance", {})):
        if isinstance(container, Mapping):
            for key in ("seed", "master_seed", "master_seed_value"):
                if container.get(key) is not None:
                    seed = container[key]
                    break
        if seed is not None:
            break

    input_hashes: dict[str, Any] = {
        "preregistration": preregistration_hash,
        "candidate": candidate_hash,
        "results": _canonical_hash(results),
    }
    for name, component in results.items():
        input_hashes[f"results.{name}"] = _canonical_hash(component)
    input_files = []
    if isinstance(data, Mapping) and isinstance(data.get("input_files"), Sequence):
        input_files = [_sanitize(item) for item in data["input_files"]]

    commit = (
        results.get("code_commit") or _git_commit(repo_root) or preregistration.get("code_commit")
    )
    if commit is None and isinstance(candidate, Mapping):
        commit = candidate.get("code_commit")
    run_timestamp = results.get("run_timestamp")
    run_provenance = results.get("provenance", {})
    if not isinstance(run_provenance, Mapping):
        run_provenance = {}
    provenance = {
        "commit": commit,
        "code_dirty_diff_sha256": run_provenance.get(
            "code_dirty_diff_sha256", preregistration.get("code_dirty_diff_sha256")
        ),
        "authenticated_seal": seal_authenticated,
        "candidate_authenticated": candidate_authenticated,
        "seed": seed,
        "generated_at": run_timestamp or datetime.now(UTC).isoformat(),
        "environment": environment,
        "package_versions": _package_versions(),
        "preregistration_sha256": preregistration_hash,
        "candidate_sha256": candidate_hash,
        "candidate_preregistration_sha256": candidate_preregistration_hash,
        "dataset_tree_sha256": run_provenance.get("dataset_tree_sha256"),
        "dataset_file_hashes": run_provenance.get("dataset_file_hashes", {}),
        "experiment_registry_sha256": run_provenance.get("experiment_registry_sha256"),
        "expert_review_sha256": run_provenance.get("expert_review_sha256"),
        "input_hashes": input_hashes,
        "input_files": input_files,
        "repository": preregistration.get("repository", "MASSIVE"),
    }

    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "project_description": PROJECT_DESCRIPTION,
        "status": overall_status,
        "gates": gates,
        "metrics": metrics,
        "limitations": limitations,
        "domain_of_validity": domain_of_validity,
        "environment": environment,
        "provenance": provenance,
        "tests": tests,
    }
    conversions: list[dict[str, Any]] = []
    safe_report = _strict_jsonable(report, conversions=conversions)
    if conversions:
        safe_report["artifact_conversions"] = conversions
    return safe_report


def _flatten(prefix: str, value: Any):
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield from _flatten(_child_path(prefix, key), item)
    else:
        yield prefix, value


def _markdown_value(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return format(value, ".6g") if math.isfinite(value) else "—"
    if isinstance(value, (dict, list, tuple)):
        safe = _strict_jsonable(value)
        return json.dumps(safe, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_markdown(report: Mapping) -> str:
    gates = report.get("gates", {})
    gate_statuses = [gate.get("status", "BLOCKED") for gate in gates.values()]
    lines = [
        f"# {report.get('project_description', PROJECT_DESCRIPTION)}: Validation Report",
        "",
        f"**Overall status: {report.get('status', 'BLOCKED')}**",
        "",
        "## Status summary",
        "",
        "| PASS | FAIL | BLOCKED |",
        "| ---: | ---: | ---: |",
        f"| {gate_statuses.count('PASS')} | {gate_statuses.count('FAIL')} | {gate_statuses.count('BLOCKED')} |",
        "",
        "## Gates",
        "",
        "| Gate | Status | Reason |",
        "| --- | --- | --- |",
    ]
    for name in _GATE_ORDER:
        gate = gates.get(name, {"status": "BLOCKED", "reason": "Gate evidence is missing"})
        lines.append(
            f"| {name} | {gate.get('status', 'BLOCKED')} | {_markdown_value(gate.get('reason', ''))} |"
        )

    lines.extend(
        ["", "## Per-test details", "", "| Test | Status | Reason |", "| --- | --- | --- |"]
    )
    tests = report.get("tests", {})
    for name in ("T1", "T2", "T3", "T4", "T5", "T6", "T7"):
        test = tests.get(name, {"status": "BLOCKED", "reason": "Test evidence is missing"})
        lines.append(
            f"| {name} | {test.get('status', 'BLOCKED')} | {_markdown_value(test.get('reason', ''))} |"
        )

    lines.extend(["", "## Key metrics", "", "| Metric | Value |", "| --- | --- |"])
    metric_rows = list(_flatten("metrics", report.get("metrics", {})))
    if not metric_rows:
        lines.append("| — | No metrics reported |")
    else:
        for path, value in metric_rows:
            lines.append(f"| {_markdown_value(path)} | {_markdown_value(value)} |")

    lines.extend(
        [
            "",
            "## Commands",
            "",
            "Run from the repository root with the sealed inputs:",
            "",
            "```bash",
            "python scripts/run_validation_lab.py validate \\",
            "  --prereg <preregistration.yaml> \\",
            "  --candidate <candidate.json> \\",
            "  --out <artifacts>",
            "```",
            "",
            "## Limitations",
            "",
        ]
    )
    limitations = report.get("limitations", [])
    if limitations:
        lines.extend(f"- {_markdown_value(item)}" for item in limitations)
    else:
        lines.append(
            "- No additional limitations were recorded; this does not establish broader validity."
        )
    lines.extend(
        [
            "",
            "## Domain of validity",
            "",
            _markdown_value(
                report.get(
                    "domain_of_validity",
                    "Only the preregistered observables, countries, periods, and supported observation operators.",
                )
            ),
            "",
            "## Provenance",
            "",
            "| Field | Value |",
            "| --- | --- |",
        ]
    )
    provenance = report.get("provenance", {})
    for key in (
        "commit",
        "seed",
        "generated_at",
        "preregistration_sha256",
        "candidate_sha256",
        "candidate_preregistration_sha256",
        "package_versions",
    ):
        lines.append(f"| {key} | {_markdown_value(provenance.get(key))} |")
    conversions = report.get("artifact_conversions", [])
    if conversions:
        lines.extend(
            [
                "",
                "## Strict JSON conversions",
                "",
                f"{len(conversions)} non-finite or non-JSON values were converted; see `report.json`.",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def _metrics_csv(metrics: Mapping) -> str:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(["metric", "value"])
    for path, value in _flatten("metrics", metrics):
        if value is None:
            rendered = ""
        elif isinstance(value, bool):
            rendered = "true" if value else "false"
        elif isinstance(value, (dict, list, tuple)):
            rendered = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
        else:
            rendered = str(value)
        writer.writerow([_redact_text(path), _redact_text(rendered)])
    return stream.getvalue()


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def write_artifacts(report: Mapping, output_dir: Path) -> dict[str, str]:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    input_report_hash = _canonical_hash(report)
    conversions: list[dict[str, Any]] = []
    safe_report = _strict_jsonable(report, conversions=conversions)
    existing_conversions = safe_report.get("artifact_conversions", [])
    if isinstance(existing_conversions, list):
        conversions = existing_conversions + conversions
    safe_report["artifact_conversions"] = conversions

    report_payload = (
        json.dumps(safe_report, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        + "\n"
    ).encode("utf-8")
    markdown_payload = render_markdown(safe_report).encode("utf-8")
    metrics_payload = _metrics_csv(safe_report.get("metrics", {})).encode("utf-8")
    outputs = {
        "report.json": report_payload,
        "report.md": markdown_payload,
        "metrics.csv": metrics_payload,
    }
    for filename, payload in outputs.items():
        (output_dir / filename).write_bytes(payload)

    provenance = safe_report.get("provenance", {})
    input_file_hashes = dict(provenance.get("input_hashes", {}))
    input_file_hashes["report_input"] = input_report_hash
    output_file_hashes = {filename: _sha256_bytes(payload) for filename, payload in outputs.items()}
    manifest = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "timestamp": datetime.now(UTC).isoformat(),
        "report_status": safe_report.get("status", "BLOCKED"),
        "commit": provenance.get("commit"),
        "seed": provenance.get("seed"),
        "environment": provenance.get("environment"),
        "generated_at": provenance.get("generated_at"),
        "package_versions": provenance.get("package_versions", {}),
        "preregistration_sha256": provenance.get("preregistration_sha256"),
        "candidate_sha256": provenance.get("candidate_sha256"),
        "candidate_preregistration_sha256": provenance.get("candidate_preregistration_sha256"),
        "input_file_hashes": input_file_hashes,
        "output_file_hashes": output_file_hashes,
        "input_hashes": input_file_hashes,
        "output_hashes": output_file_hashes,
        "outputs": {
            filename: {
                "sha256": output_file_hashes[filename],
                "bytes": len(payload),
                "role": role,
            }
            for (filename, payload), role in zip(
                outputs.items(),
                ("validation_report", "markdown_summary", "flattened_metrics"),
                strict=True,
            )
        },
        "json_conversions": conversions,
    }
    manifest_conversions: list[dict[str, Any]] = []
    manifest_safe = _strict_jsonable(manifest, conversions=manifest_conversions)
    if manifest_conversions:
        manifest_safe["json_conversions"] = (
            manifest_safe.get("json_conversions", []) + manifest_conversions
        )
    manifest_payload = (
        json.dumps(manifest_safe, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        + "\n"
    ).encode("utf-8")
    (output_dir / "manifest.json").write_bytes(manifest_payload)
    return {
        "report.json": str(output_dir / "report.json"),
        "report.md": str(output_dir / "report.md"),
        "metrics.csv": str(output_dir / "metrics.csv"),
        "manifest.json": str(output_dir / "manifest.json"),
    }

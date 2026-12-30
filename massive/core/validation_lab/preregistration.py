# Immutable preregistration artifacts for MASSIVE validation.

from __future__ import annotations

import copy
import hmac
import json
import math
import os
import re
import secrets
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import yaml

from .data import case_manifest, load_cases, temporal_split

CANONICAL_PROJECT_DESCRIPTION = (
    "Mathematical Architecture for Scalable Social Interactions and Virtual Engine"
)
_SEAL_ALGORITHM = "SHA-256"
_AUTHENTICATED_SEAL_ALGORITHM = "HMAC-SHA256"
_SEAL_CANONICALIZATION = "sorted-key compact JSON"
_PREREG_KEY_ENV = "MASSIVE_PREREG_KEY_FILE"
_PREREG_KEY_BYTES = 32
_EXCLUDED_TREE_DIRS = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "node_modules",
    "venv",
}
_EXCLUDED_TREE_SUFFIXES = {".pyc", ".pyo"}


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("canonical JSON cannot contain non-finite numbers")
        return value
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("canonical JSON object keys must be strings")
            result[key] = _jsonable(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if hasattr(value, "tolist"):
        return _jsonable(value.tolist())
    if hasattr(value, "item") and callable(value.item):
        return _jsonable(value.item())
    raise TypeError(f"value of type {type(value).__name__} is not JSON serializable")


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        _jsonable(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _canonical_json_bytes(payload: Any) -> bytes:
    return _canonical_json(payload).encode("utf-8")


def canonical_json_hash(payload: Any) -> str:
    "Hash strict, sorted-key, compact UTF-8 JSON."
    return sha256(_canonical_json_bytes(payload)).hexdigest()


def _resolve_key_file(key_file: Path | str | None) -> Path:
    if key_file is not None:
        return Path(key_file).expanduser()
    configured = os.environ.get(_PREREG_KEY_ENV)
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".config" / "massive" / "preregistration.key"


def _load_or_create_key(key_file: Path | str | None, *, create: bool) -> bytes:
    path = _resolve_key_file(key_file)
    try:
        key = path.read_bytes()
    except FileNotFoundError:
        if not create:
            raise
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            key = path.read_bytes()
        else:
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    os.fchmod(handle.fileno(), 0o600)
                    handle.write(secrets.token_bytes(_PREREG_KEY_BYTES))
                    handle.flush()
                    os.fsync(handle.fileno())
            except Exception:
                path.unlink(missing_ok=True)
                raise
            key = path.read_bytes()
    if not key:
        raise ValueError(f"preregistration key file is empty: {path}")
    return key


def _hmac_sha256(payload: Any, key: bytes) -> str:
    return hmac.new(key, _canonical_json_bytes(payload), sha256).hexdigest()


_ARTIFACT_HMAC_FIELD = "artifact_hmac_sha256"


def sign_artifact(payload: Mapping[str, Any], key_file: Path | str | None = None) -> dict[str, Any]:
    """Return a canonical content hash and HMAC-authenticated artifact copy."""
    body = copy.deepcopy(dict(payload))
    body.pop(_ARTIFACT_HMAC_FIELD, None)
    body.pop("artifact_sha256", None)
    body["artifact_sha256"] = canonical_json_hash(body)
    key = _load_or_create_key(key_file, create=True)
    body[_ARTIFACT_HMAC_FIELD] = _hmac_sha256(body, key)
    return body


def verify_artifact(payload: Mapping[str, Any], key_file: Path | str | None = None) -> bool:
    """Verify an artifact's HMAC without creating or modifying key material."""
    signature = payload.get(_ARTIFACT_HMAC_FIELD)
    if not isinstance(signature, str) or not signature:
        return False
    body = copy.deepcopy(dict(payload))
    body.pop(_ARTIFACT_HMAC_FIELD, None)
    expected_hash = body.pop("artifact_sha256", None)
    if expected_hash != canonical_json_hash(body):
        return False
    body["artifact_sha256"] = expected_hash
    key = _load_or_create_key(key_file, create=False)
    expected = _hmac_sha256(body, key)
    return hmac.compare_digest(signature, expected)


def file_sha256(path: Path) -> str:
    "Return the SHA-256 digest of a file."
    digest = sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tree_sha256(path: Path) -> str:
    "Hash relative file paths and contents, excluding VCS and cache directories."

    root = Path(path)
    if not root.is_dir():
        raise NotADirectoryError(f"tree root is not a directory: {root}")
    entries: list[list[str]] = []
    for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            child = current_path / name
            if name in _EXCLUDED_TREE_DIRS:
                continue
            if child.is_symlink():
                entries.append(["symlink", child.relative_to(root).as_posix(), os.readlink(child)])
            else:
                kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            if Path(name).suffix in _EXCLUDED_TREE_SUFFIXES:
                continue
            child = current_path / name
            relative = child.relative_to(root).as_posix()
            if child.is_symlink():
                entries.append(["symlink", relative, os.readlink(child)])
            elif child.is_file():
                entries.append(["file", relative, file_sha256(child)])
    entries.sort(key=lambda entry: entry[1])
    return canonical_json_hash(entries)


def _git_state(
    repo_root: Path,
    excluded_paths: set[Path] | None = None,
) -> dict[str, Any]:
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    root = str(Path(repo_root))

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", root, *args],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )

    top = run("rev-parse", "--show-toplevel")
    if top.returncode != 0:
        return {"available": False, "commit": None, "dirty": None}
    root = top.stdout.strip()
    git_root = Path(root)
    excluded = {Path(path).resolve() for path in excluded_paths or set()}

    commit_result = run("rev-parse", "HEAD")
    status_result = run("status", "--porcelain=v1", "-z", "--untracked-files=all")
    diff_result = run("diff", "--binary", "HEAD")
    untracked_result = run("ls-files", "--others", "--exclude-standard", "-z")
    untracked_hashes: dict[str, str] = {}
    if untracked_result.returncode == 0:
        for relative in untracked_result.stdout.split("\0"):
            if not relative:
                continue
            candidate = git_root / relative
            if candidate.resolve() in excluded:
                continue
            if candidate.is_file():
                untracked_hashes[relative] = file_sha256(candidate)

    dirty: bool | None = None
    if status_result.returncode == 0:
        dirty = False
        for entry in status_result.stdout.split("\0"):
            if not entry:
                continue
            relative = entry[3:]
            if entry.startswith("??") and (git_root / relative).resolve() in excluded:
                continue
            dirty = True
            break
    diff_material = diff_result.stdout if diff_result.returncode == 0 else ""
    diff_material += json.dumps(untracked_hashes, sort_keys=True, separators=(",", ":"))
    return {
        "available": True,
        "commit": commit_result.stdout.strip() if commit_result.returncode == 0 else None,
        "dirty": dirty,
        "dirty_diff_sha256": sha256(diff_material.encode("utf-8")).hexdigest(),
    }


def _resolve_build_dataset(dataset_root: Path, repo_root: Path) -> Path:
    dataset_path = Path(dataset_root)
    if not dataset_path.is_absolute():
        repo_relative = Path(repo_root) / dataset_path
        if repo_relative.exists() or not dataset_path.exists():
            dataset_path = repo_relative
    return dataset_path.resolve()


def _display_path(path: Path, repo_root: Path) -> str:
    resolved = Path(path).resolve()
    try:
        return resolved.relative_to(Path(repo_root).resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()


def _checksum_path(path: Path) -> Path:
    return path.with_name(path.name + ".sha256")


def _without_seal(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key != "seal"}


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(
    loader: _UniqueKeyLoader,
    node: yaml.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as exc:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "found an unhashable key",
                key_node.start_mark,
            ) from exc
        if duplicate:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def seal_preregistration(
    spec: Mapping[str, Any],
    path: Path,
    key_file: Path | str | None = None,
) -> dict[str, Any]:
    "Seal a preregistration as authenticated YAML plus a SHA-256 sidecar."

    if not isinstance(spec, Mapping):
        raise TypeError("spec must be a mapping")
    path = Path(path)
    checksum_path = _checksum_path(path)
    if path.exists() or checksum_path.exists():
        raise FileExistsError(f"refusing to overwrite existing preregistration: {path}")

    payload = _jsonable(spec)
    payload.pop("seal", None)
    digest = canonical_json_hash(payload)
    key = _load_or_create_key(key_file, create=True)
    payload["seal"] = {
        "algorithm": _AUTHENTICATED_SEAL_ALGORITHM,
        "canonicalization": _SEAL_CANONICALIZATION,
        "sha256": digest,
        "hmac_sha256": _hmac_sha256(payload, key),
        "authenticated": True,
        "status": "sealed",
    }
    serialized = yaml.safe_dump(
        payload,
        sort_keys=True,
        allow_unicode=True,
        default_flow_style=False,
        width=1000,
    ).encode("utf-8")

    path.parent.mkdir(parents=True, exist_ok=True)
    created_yaml = False
    created_checksum = False
    try:
        with path.open("xb") as handle:
            created_yaml = True
            handle.write(serialized)
        with checksum_path.open("x", encoding="utf-8") as handle:
            created_checksum = True
            handle.write(digest + "\n")
    except Exception:
        if created_checksum:
            checksum_path.unlink(missing_ok=True)
        if created_yaml:
            path.unlink(missing_ok=True)
        raise
    return payload


def load_preregistration(path: Path) -> dict[str, Any]:
    "Load YAML without permitting duplicate mapping keys."

    try:
        with Path(path).open(encoding="utf-8") as handle:
            payload = yaml.load(handle, Loader=_UniqueKeyLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid preregistration YAML at {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"preregistration at {path} must be a YAML mapping")
    return payload


def _mapping(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be a mapping")
    return dict(value)


def build_preregistration(
    config: Mapping[str, Any],
    repo_root: Path,
    dataset_root: Path,
) -> dict[str, Any]:
    "Build a complete preregistration bound to code, config, and dataset files."

    if not isinstance(config, Mapping):
        raise TypeError("config must be a mapping")
    config_data = _jsonable(config)
    schema_version = config_data.get("schema_version", 1)
    if isinstance(schema_version, bool) or schema_version != 1:
        raise ValueError("only preregistration schema_version 1 is supported")

    repo_root = Path(repo_root)
    dataset_path = _resolve_build_dataset(Path(dataset_root), repo_root)
    manifest = case_manifest(dataset_path)
    dataset_config = _mapping(config_data.get("dataset"), "dataset")
    target_variable = dataset_config.get("target_variable")
    if not isinstance(target_variable, str) or not target_variable.strip():
        raise ValueError("dataset.target_variable must be a non-empty string")
    target_variable = target_variable.strip()
    train_fraction = dataset_config.get("train_fraction", 0.7)
    min_train = dataset_config.get("min_train", 4)

    seed = config_data.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")
    configured_seeds = _mapping(config_data.get("seeds"), "seeds")
    seeds = dict(configured_seeds)
    seeds.setdefault("master", seed)
    seeds.setdefault("pythonhashseed", seed)

    calibration = _mapping(config_data.get("calibration"), "calibration")
    validation = _mapping(config_data.get("validation"), "validation")
    priors = _mapping(calibration.get("priors"), "calibration.priors")
    thresholds = _mapping(validation.get("thresholds"), "validation.thresholds")

    cases = load_cases(dataset_path, target_variable=target_variable, strict=True)
    split_cases: dict[str, Any] = {}
    for case in cases:
        train_indices, holdout_indices, n_train = temporal_split(
            case,
            train_fraction,
            min_train,
        )
        split_cases[case.case_id] = {
            "train_indices": train_indices.tolist(),
            "holdout_indices": holdout_indices.tolist(),
            "n_train": n_train,
            "n_holdout": len(holdout_indices),
            "train_dates": case.dates[train_indices].tolist(),
            "holdout_dates": case.dates[holdout_indices].tolist(),
        }

    selected_cases = [
        entry for entry in manifest["cases"] if entry["target_variable"] == target_variable
    ]
    selected_groups = [
        group for group in manifest["groups"] if group["target_variable"] == target_variable
    ]
    selected_unsupported = [
        entry
        for entry in manifest["unsupported_operators"]
        if any(case.case_id == entry["case_id"] for case in cases)
    ]
    file_hashes = manifest["file_hashes"]
    dataset_display = _display_path(dataset_path, repo_root)
    code = _git_state(repo_root)
    config_hash = canonical_json_hash(config_data)
    created_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    dataset = {
        "root": dataset_display,
        "target_variable": target_variable,
        "train_fraction": train_fraction,
        "min_train": min_train,
        "file_hashes": file_hashes,
        "tree_sha256": tree_sha256(dataset_path),
        "cases": selected_cases,
        "groups": selected_groups,
        "unsupported_cases": selected_unsupported,
        "available_targets": sorted(manifest["targets"]),
    }
    split = {
        "kind": "temporal",
        "train_fraction": train_fraction,
        "min_train": min_train,
        "min_train_observations": min_train,
        "holdout_starts_after": "training_only",
        "cases": split_cases,
    }

    return {
        "schema_version": 1,
        "project": "MASSIVE",
        "project_description": CANONICAL_PROJECT_DESCRIPTION,
        "created_at": created_at,
        "code": code,
        "code_commit": code["commit"],
        "code_dirty": code["dirty"],
        "code_dirty_diff_sha256": code.get("dirty_diff_sha256"),
        "config": config_data,
        "config_hash": config_hash,
        "config_sha256": config_hash,
        "dataset": dataset,
        "dataset_root": dataset_display,
        "dataset_file_hashes": file_hashes,
        "target_variable": target_variable,
        "split": split,
        "calibration": calibration,
        "priors": priors,
        "validation": validation,
        "thresholds": thresholds,
        "mechanisms": _mapping(config_data.get("mechanisms"), "mechanisms"),
        "transfer": _mapping(config_data.get("transfer"), "transfer"),
        "experiments": _mapping(config_data.get("experiments"), "experiments"),
        "expert_review": _mapping(config_data.get("expert_review"), "expert_review"),
        "seed": seed,
        "seeds": seeds,
        "reproducibility": {
            "master_seed": seed,
            "pythonhashseed": seed,
            "strict_json": True,
            "record_package_versions": True,
            "hash_outputs": True,
        },
    }


def _dataset_root_for_verification(
    preregistration: Mapping[str, Any],
    path: Path,
    repo_root: Path | None,
    dataset_root: Path | None,
) -> Path | None:
    if dataset_root is not None:
        override = Path(dataset_root)
        if override.is_absolute():
            return override
        base = Path(repo_root) if repo_root is not None else Path.cwd()
        return base / override

    dataset = preregistration.get("dataset")
    recorded = dataset.get("root") if isinstance(dataset, Mapping) else None
    if recorded is None:
        recorded = preregistration.get("dataset_root")
    if not isinstance(recorded, str) or not recorded:
        return None
    recorded_path = Path(recorded)
    if recorded_path.is_absolute():
        return recorded_path
    if repo_root is not None:
        return Path(repo_root) / recorded_path
    candidates = [path.parent / recorded_path, Path.cwd() / recorded_path]
    return next((candidate for candidate in candidates if candidate.exists()), candidates[0])


def _current_dataset_hashes(root: Path, excluded: set[Path]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for candidate in sorted(root.rglob("*")):
        if not candidate.is_file():
            continue
        resolved = candidate.resolve()
        if resolved in excluded:
            continue
        hashes[candidate.relative_to(root).as_posix()] = file_sha256(candidate)
    return hashes


def verify_preregistration(
    path: Path,
    repo_root: Path | None = None,
    dataset_root: Path | None = None,
    key_file: Path | str | None = None,
) -> dict[str, Any]:
    "Verify the YAML seal, sidecar, config binding, code state, and data hashes."

    path = Path(path)
    checksum_path = _checksum_path(path)
    errors: list[str] = []
    preregistration: dict[str, Any] | None = None
    computed_hash: str | None = None
    sidecar_hash: str | None = None
    authenticated = False

    try:
        path.read_bytes()
    except OSError as exc:
        return {
            "valid": False,
            "authenticated": False,
            "errors": [f"cannot read preregistration {path}: {exc}"],
            "sha256": None,
            "preregistration": None,
        }

    try:
        sidecar_text = checksum_path.read_text(encoding="utf-8").strip()
        sidecar_hash = sidecar_text.split()[0] if sidecar_text else ""
        if not re.fullmatch(r"[0-9a-fA-F]{64}", sidecar_hash):
            errors.append(f"invalid SHA-256 sidecar: {checksum_path}")
            sidecar_hash = None
    except OSError as exc:
        errors.append(f"cannot read SHA-256 sidecar {checksum_path}: {exc}")

    try:
        preregistration = load_preregistration(path)
    except (OSError, ValueError) as exc:
        errors.append(str(exc))

    if preregistration is not None:
        seal = preregistration.get("seal")
        embedded_hash = seal.get("sha256") if isinstance(seal, Mapping) else None
        embedded_hmac: str | None = None
        algorithm: str | None = None
        seal_metadata_valid = True
        if not isinstance(seal, Mapping):
            errors.append("preregistration has no seal block")
            seal_metadata_valid = False
        else:
            raw_algorithm = seal.get("algorithm")
            algorithm = raw_algorithm if isinstance(raw_algorithm, str) else None
            if algorithm not in {_SEAL_ALGORITHM, _AUTHENTICATED_SEAL_ALGORITHM}:
                errors.append("unsupported preregistration seal algorithm")
                seal_metadata_valid = False
            if seal.get("canonicalization") != _SEAL_CANONICALIZATION:
                errors.append("unsupported preregistration canonicalization")
                seal_metadata_valid = False
            if seal.get("status") != "sealed":
                errors.append("preregistration seal status is not sealed")
                seal_metadata_valid = False
            if algorithm == _AUTHENTICATED_SEAL_ALGORITHM:
                if seal.get("authenticated") is not True:
                    errors.append("preregistration HMAC seal is not marked authenticated")
                    seal_metadata_valid = False
                raw_hmac = seal.get("hmac_sha256")
                if not isinstance(raw_hmac, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", raw_hmac):
                    errors.append("preregistration seal has an invalid HMAC-SHA256 digest")
                    seal_metadata_valid = False
                else:
                    embedded_hmac = raw_hmac
            elif algorithm == _SEAL_ALGORITHM and seal.get("authenticated") not in (None, False):
                errors.append("legacy SHA-256 preregistration seals cannot be authenticated")
                seal_metadata_valid = False
            if not isinstance(embedded_hash, str) or not re.fullmatch(
                r"[0-9a-fA-F]{64}", embedded_hash
            ):
                errors.append("preregistration seal has an invalid SHA-256 digest")
                embedded_hash = None
                seal_metadata_valid = False

        canonical_payload: bytes | None = None
        try:
            canonical_payload = _canonical_json_bytes(_without_seal(preregistration))
            computed_hash = sha256(canonical_payload).hexdigest()
        except (TypeError, ValueError) as exc:
            errors.append(f"preregistration is not canonical JSON: {exc}")
        payload_hash_matches = False
        if computed_hash is not None:
            payload_hash_matches = (
                embedded_hash is not None and embedded_hash.lower() == computed_hash
            )
            if embedded_hash is not None and not payload_hash_matches:
                errors.append("preregistration YAML does not match its embedded SHA-256 seal")
            if sidecar_hash is not None and sidecar_hash.lower() != computed_hash:
                errors.append("preregistration YAML does not match its SHA-256 sidecar")
            if algorithm == _AUTHENTICATED_SEAL_ALGORITHM:
                if seal_metadata_valid and payload_hash_matches and embedded_hmac is not None:
                    key_path = _resolve_key_file(key_file)
                    try:
                        key = _load_or_create_key(key_file, create=False)
                    except (OSError, ValueError) as exc:
                        errors.append(f"cannot read preregistration HMAC key {key_path}: {exc}")
                    else:
                        expected_hmac = hmac.new(key, canonical_payload, sha256).hexdigest()
                        if hmac.compare_digest(embedded_hmac.lower(), expected_hmac):
                            authenticated = True
                        else:
                            errors.append("preregistration HMAC-SHA256 authentication failed")
                else:
                    errors.append("preregistration HMAC-SHA256 authentication failed")

        config = preregistration.get("config")
        config_hash = preregistration.get("config_sha256")
        if config is not None:
            try:
                actual_config_hash = canonical_json_hash(config)
            except (TypeError, ValueError) as exc:
                errors.append(f"stored config is not canonical JSON: {exc}")
            else:
                if config_hash != actual_config_hash:
                    errors.append("stored config does not match config_sha256")
        elif config_hash is not None:
            errors.append("config_sha256 is present without a stored config")

        dataset = preregistration.get("dataset")
        recorded_hashes = dataset.get("file_hashes") if isinstance(dataset, Mapping) else None
        if recorded_hashes is None:
            recorded_hashes = preregistration.get("dataset_file_hashes")
        if not isinstance(recorded_hashes, Mapping):
            errors.append("preregistration has no dataset file hash mapping")
        else:
            root = _dataset_root_for_verification(
                preregistration,
                path,
                repo_root,
                dataset_root,
            )
            if root is None:
                errors.append("preregistration has no dataset root")
            elif not root.is_dir():
                errors.append(f"dataset root is missing or not a directory: {root}")
            else:
                excluded = {path.resolve(), checksum_path.resolve()}
                try:
                    current_hashes = _current_dataset_hashes(root, excluded)
                except OSError as exc:
                    errors.append(f"cannot hash dataset {root}: {exc}")
                else:
                    expected = {str(key): str(value) for key, value in recorded_hashes.items()}
                    missing = sorted(set(expected) - set(current_hashes))
                    added = sorted(set(current_hashes) - set(expected))
                    changed = sorted(
                        key
                        for key in set(expected) & set(current_hashes)
                        if expected[key].lower() != current_hashes[key].lower()
                    )
                    if missing:
                        errors.append("dataset files are missing: " + ", ".join(missing))
                    if added:
                        errors.append("dataset files were added: " + ", ".join(added))
                    if changed:
                        errors.append("dataset files were modified: " + ", ".join(changed))

        if repo_root is not None:
            code = _git_state(
                Path(repo_root),
                excluded_paths={path.resolve(), checksum_path.resolve()},
            )
            recorded_commit = preregistration.get("code_commit")
            recorded_dirty = preregistration.get("code_dirty")
            if recorded_commit is not None:
                if code["commit"] is None:
                    errors.append("cannot verify code commit: repository metadata unavailable")
                elif code["commit"] != recorded_commit:
                    errors.append("code commit does not match the preregistration")
            if recorded_dirty is not None:
                if code["dirty"] is None:
                    errors.append("cannot verify dirty-tree state: repository metadata unavailable")
                elif code["dirty"] != recorded_dirty:
                    errors.append("dirty-tree state does not match the preregistration")
            recorded_diff = preregistration.get("code_dirty_diff_sha256")
            if recorded_diff is not None:
                current_diff = code.get("dirty_diff_sha256")
                if current_diff is None:
                    errors.append("cannot verify dirty-tree content hash")
                elif current_diff != recorded_diff:
                    errors.append("dirty-tree content does not match the preregistration")

    return {
        "valid": not errors,
        "authenticated": authenticated,
        "errors": errors,
        "sha256": computed_hash or sidecar_hash,
        "preregistration": preregistration,
    }

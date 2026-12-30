"""Tests for immutable preregistration and typed validation data loading."""

from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path

import numpy as np
import pytest
import yaml

from massive.core.validation_lab.data import (
    CaseSeries,
    case_manifest,
    load_cases,
    operator_supported,
    temporal_split,
)
from massive.core.validation_lab.preregistration import (
    build_preregistration,
    canonical_json_hash,
    load_preregistration,
    seal_preregistration,
    sign_artifact,
    verify_artifact,
    verify_preregistration,
)


def _write_case(
    root: Path,
    case_id: str,
    *,
    target: str = "polarization_index",
    operator: str = "std(opinion) / 1.0",
    values: list[float] | None = None,
    data_type: str = "synthetic",
    is_synthetic: bool | None = True,
) -> Path:
    case_dir = root / case_id
    case_dir.mkdir(parents=True)
    values = values or [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]
    meta = {
        "case_id": case_id,
        "country": case_id.split("_")[0].upper(),
        "target_variable": target,
        "target_units": "index",
        "observation_operator": operator,
        "data_type": data_type,
        "n_observations": len(values),
    }
    if is_synthetic is not None:
        meta["is_synthetic"] = is_synthetic
    (case_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    lines = ["date,P"] + [f"2020-{i + 1:02d}-01,{value}" for i, value in enumerate(values)]
    (case_dir / "timeseries.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return case_dir


def _config(root: Path) -> dict:
    return {
        "schema_version": 1,
        "seed": 42,
        "dataset": {
            "root": str(root),
            "target_variable": "polarization_index",
            "train_fraction": 0.5,
            "min_train": 2,
        },
        "calibration": {"priors": {}},
        "validation": {"thresholds": {"max_mae_ratio_vs_persistence": 1.0}},
    }


def test_canonical_hash_is_order_independent():
    assert canonical_json_hash({"b": 2, "a": 1}) == canonical_json_hash({"a": 1, "b": 2})
    assert canonical_json_hash({"a": 1}) != canonical_json_hash({"a": 2})


def test_seal_is_immutable_and_verifies(tmp_path):
    dataset = tmp_path / "dataset"
    _write_case(dataset, "alpha_case")
    spec = build_preregistration(_config(dataset), tmp_path, dataset)
    path = tmp_path / "preregistration.yaml"
    key_file = tmp_path / "keys" / "preregistration.key"
    sealed = seal_preregistration(spec, path, key_file=key_file)
    assert sealed["seal"]["status"] == "sealed"
    assert sealed["seal"]["algorithm"] == "HMAC-SHA256"
    assert sealed["seal"]["authenticated"] is True
    assert sealed["seal"]["hmac_sha256"]
    assert path.with_name(path.name + ".sha256").exists()
    assert load_preregistration(path)["seal"]["sha256"] == sealed["seal"]["sha256"]
    assert key_file.stat().st_size == 32
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    verification = verify_preregistration(
        path,
        repo_root=tmp_path,
        dataset_root=dataset,
        key_file=key_file,
    )
    assert verification["valid"] is True
    assert verification["authenticated"] is True
    assert verification["errors"] == []
    with pytest.raises(FileExistsError):
        seal_preregistration(spec, path, key_file=key_file)


def test_yaml_tamper_is_rejected(tmp_path):
    dataset = tmp_path / "dataset"
    _write_case(dataset, "alpha_case")
    path = tmp_path / "preregistration.yaml"
    key_file = tmp_path / "preregistration.key"
    seal_preregistration(
        build_preregistration(_config(dataset), tmp_path, dataset),
        path,
        key_file=key_file,
    )
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("project: MASSIVE", "project: CHANGED"), encoding="utf-8")
    payload = load_preregistration(path)
    payload["seal"]["sha256"] = canonical_json_hash(
        {key: value for key, value in payload.items() if key != "seal"}
    )
    path.write_text(yaml.safe_dump(payload, sort_keys=True), encoding="utf-8")
    path.with_name(path.name + ".sha256").write_text(
        payload["seal"]["sha256"] + "\n", encoding="utf-8"
    )
    verification = verify_preregistration(
        path,
        repo_root=tmp_path,
        dataset_root=dataset,
        key_file=key_file,
    )
    assert verification["valid"] is False
    assert verification["authenticated"] is False
    assert verification["errors"] == ["preregistration HMAC-SHA256 authentication failed"]


def test_hmac_wrong_key_is_rejected(tmp_path):
    dataset = tmp_path / "dataset"
    _write_case(dataset, "alpha_case")
    path = tmp_path / "preregistration.yaml"
    key_file = tmp_path / "preregistration.key"
    seal_preregistration(
        build_preregistration(_config(dataset), tmp_path, dataset),
        path,
        key_file=key_file,
    )
    wrong_key = tmp_path / "wrong.key"
    wrong_key.write_bytes(b"x" * 32)
    verification = verify_preregistration(
        path,
        repo_root=tmp_path,
        dataset_root=dataset,
        key_file=wrong_key,
    )
    assert verification["valid"] is False
    assert verification["authenticated"] is False
    assert any("HMAC-SHA256" in error for error in verification["errors"])


def test_hmac_missing_key_is_rejected(tmp_path):
    dataset = tmp_path / "dataset"
    _write_case(dataset, "alpha_case")
    path = tmp_path / "preregistration.yaml"
    key_file = tmp_path / "preregistration.key"
    seal_preregistration(
        build_preregistration(_config(dataset), tmp_path, dataset),
        path,
        key_file=key_file,
    )
    key_file.unlink()
    verification = verify_preregistration(
        path,
        repo_root=tmp_path,
        dataset_root=dataset,
        key_file=key_file,
    )
    assert verification["valid"] is False
    assert verification["authenticated"] is False
    assert any("key" in error.lower() for error in verification["errors"])


def test_legacy_sha256_seal_is_valid_but_unauthenticated(tmp_path):
    dataset = tmp_path / "dataset"
    _write_case(dataset, "alpha_case")
    path = tmp_path / "preregistration.yaml"
    key_file = tmp_path / "preregistration.key"
    sealed = seal_preregistration(
        build_preregistration(_config(dataset), tmp_path, dataset),
        path,
        key_file=key_file,
    )
    payload = load_preregistration(path)
    payload["seal"] = {
        "algorithm": "SHA-256",
        "canonicalization": "sorted-key compact JSON",
        "sha256": sealed["seal"]["sha256"],
        "status": "sealed",
    }
    path.write_text(yaml.safe_dump(payload, sort_keys=True), encoding="utf-8")
    verification = verify_preregistration(
        path,
        repo_root=tmp_path,
        dataset_root=dataset,
        key_file=tmp_path / "missing.key",
    )
    assert verification["valid"] is True
    assert verification["authenticated"] is False
    assert verification["errors"] == []


def test_key_file_environment_override(tmp_path, monkeypatch):
    dataset = tmp_path / "dataset"
    _write_case(dataset, "alpha_case")
    path = tmp_path / "preregistration.yaml"
    key_file = tmp_path / "override.key"
    monkeypatch.setenv("MASSIVE_PREREG_KEY_FILE", str(key_file))
    seal_preregistration(build_preregistration(_config(dataset), tmp_path, dataset), path)
    assert key_file.exists()
    verification = verify_preregistration(path, repo_root=tmp_path, dataset_root=dataset)
    assert verification["valid"] is True
    assert verification["authenticated"] is True


def test_default_key_file_location(tmp_path, monkeypatch):
    dataset = tmp_path / "dataset"
    _write_case(dataset, "alpha_case")
    path = tmp_path / "preregistration.yaml"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MASSIVE_PREREG_KEY_FILE", raising=False)
    seal_preregistration(build_preregistration(_config(dataset), tmp_path, dataset), path)
    key_file = tmp_path / ".config" / "massive" / "preregistration.key"
    assert key_file.exists()
    verification = verify_preregistration(path, repo_root=tmp_path, dataset_root=dataset)
    assert verification["valid"] is True
    assert verification["authenticated"] is True


def test_dataset_tamper_is_rejected(tmp_path):
    dataset = tmp_path / "dataset"
    case_dir = _write_case(dataset, "alpha_case")
    path = tmp_path / "preregistration.yaml"
    key_file = tmp_path / "preregistration.key"
    seal_preregistration(
        build_preregistration(_config(dataset), tmp_path, dataset),
        path,
        key_file=key_file,
    )
    series = case_dir / "timeseries.csv"
    series.write_text(series.read_text(encoding="utf-8").replace("0.6", "0.7"), encoding="utf-8")
    verification = verify_preregistration(
        path,
        repo_root=tmp_path,
        dataset_root=dataset,
        key_file=key_file,
    )
    assert verification["valid"] is False
    assert verification["authenticated"] is True
    assert any("modified" in error for error in verification["errors"])


def test_target_grouping_and_unsupported_operator(tmp_path):
    dataset = tmp_path / "dataset"
    _write_case(dataset, "alpha_case")
    _write_case(dataset, "beta_case", target="leave_vote_share", operator="mean(opinion > 0)")
    cases = load_cases(dataset)
    assert len(cases) == 2
    assert {case.target_variable for case in cases} == {"polarization_index", "leave_vote_share"}
    supported = [case for case in cases if operator_supported(case)]
    unsupported = [case for case in cases if not operator_supported(case)]
    assert [case.case_id for case in supported] == ["alpha_case"]
    assert [case.case_id for case in unsupported] == ["beta_case"]
    assert len(load_cases(dataset, target_variable="polarization_index")) == 1
    manifest = case_manifest(dataset)
    assert manifest["n_cases"] == 2
    assert manifest["n_supported"] == 1
    assert manifest["n_unsupported"] == 1


def test_temporal_split_is_chronological_and_leaves_holdout(tmp_path):
    dataset = tmp_path / "dataset"
    _write_case(dataset, "alpha_case")
    case = load_cases(dataset)[0]
    train, holdout, split = temporal_split(case, train_fraction=0.5, min_train=2)
    assert split == 3
    assert train.tolist() == [0, 1, 2]
    assert holdout.tolist() == [3, 4, 5]
    assert case.dates[train].tolist() == sorted(case.dates[train].tolist())
    with pytest.raises(ValueError):
        temporal_split(case, train_fraction=1.0, min_train=2)
    with pytest.raises(ValueError):
        temporal_split(case, train_fraction=0.5, min_train=10)


def test_malformed_case_fails_closed(tmp_path):
    dataset = tmp_path / "dataset"
    case_dir = _write_case(dataset, "alpha_case")
    (case_dir / "timeseries.csv").write_text("date,P\n2020-01-01,not-a-number\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_cases(dataset, strict=True)
    assert load_cases(dataset, strict=False) == []


def test_preregistration_records_splits_and_hashes(tmp_path):
    dataset = tmp_path / "dataset"
    _write_case(dataset, "alpha_case")
    spec = build_preregistration(_config(dataset), tmp_path, dataset)
    assert spec["project_description"].startswith("Mathematical Architecture")
    assert spec["seed"] == 42
    assert spec["split"]["cases"]["alpha_case"]["n_train"] == 3
    assert spec["split"]["cases"]["alpha_case"]["n_holdout"] == 3
    assert spec["dataset"]["tree_sha256"]
    assert "alpha_case/meta.json" in spec["dataset"]["file_hashes"]
    assert spec["config_sha256"] == canonical_json_hash(spec["config"])


def test_duplicate_yaml_keys_are_rejected(tmp_path):
    dataset = tmp_path / "dataset"
    _write_case(dataset, "alpha_case")
    path = tmp_path / "preregistration.yaml"
    seal_preregistration(
        build_preregistration(_config(dataset), tmp_path, dataset),
        path,
        key_file=tmp_path / "preregistration.key",
    )
    path.write_text("seed: 1\nseed: 2\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_preregistration(path)


def test_case_series_constructor_and_manifest_are_deterministic(tmp_path):
    dataset = tmp_path / "dataset"
    _write_case(dataset, "alpha_case")
    first = case_manifest(dataset)
    second = case_manifest(dataset)
    assert first == second
    case = load_cases(dataset)[0]
    assert isinstance(case, CaseSeries)
    assert np.all(np.isfinite(case.values))


def test_dirty_code_content_change_invalidates_seal(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    key_file = tmp_path / "preregistration.key"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    code = repo / "code.py"
    code.write_text("VALUE = 1\n", encoding="utf-8")
    dataset = repo / "dataset"
    _write_case(dataset, "alpha_case")
    subprocess.run(["git", "-C", str(repo), "add", "code.py", "dataset"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "initial"], check=True)
    path = repo / "preregistration.yaml"
    seal_preregistration(
        build_preregistration(_config(dataset), repo, dataset),
        path,
        key_file=key_file,
    )
    code.write_text("VALUE = 2\n", encoding="utf-8")
    verification = verify_preregistration(
        path,
        repo_root=repo,
        dataset_root=dataset,
        key_file=key_file,
    )
    assert verification["valid"] is False
    assert verification["authenticated"] is True
    assert any("dirty-tree content" in error for error in verification["errors"])


def test_unignored_preregistration_output_does_not_invalidate_git_state(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    key_file = tmp_path / "preregistration.key"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    code = repo / "code.py"
    code.write_text("VALUE = 1\n", encoding="utf-8")
    dataset = repo / "dataset"
    _write_case(dataset, "alpha_case")
    subprocess.run(["git", "-C", str(repo), "add", "code.py", "dataset"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "initial"], check=True)
    path = repo / "preregistration.yaml"
    seal_preregistration(
        build_preregistration(_config(dataset), repo, dataset),
        path,
        key_file=key_file,
    )
    verification = verify_preregistration(
        path,
        repo_root=repo,
        dataset_root=dataset,
        key_file=key_file,
    )
    assert verification["valid"] is True
    assert verification["authenticated"] is True
    assert verification["errors"] == []


@pytest.mark.parametrize("data_type", ["synthetic", "simulated", "fixture"])
@pytest.mark.parametrize("is_synthetic", [None, False])
def test_manifest_detects_synthetic_data_type(tmp_path, data_type, is_synthetic):
    dataset = tmp_path / "dataset"
    _write_case(dataset, "alpha_case", data_type=data_type, is_synthetic=is_synthetic)
    case = load_cases(dataset)[0]
    assert case.is_synthetic is True
    assert case.meta["is_synthetic"] is True
    assert case_manifest(dataset)["cases"][0]["is_synthetic"] is True


def test_manifest_does_not_mark_empirical_data_synthetic(tmp_path):
    dataset = tmp_path / "dataset"
    _write_case(
        dataset,
        "alpha_case",
        data_type="empirical_estimated",
        is_synthetic=None,
    )
    case = load_cases(dataset)[0]
    assert case.is_synthetic is False
    assert case_manifest(dataset)["cases"][0]["is_synthetic"] is False


def test_sign_artifact_authenticates_complete_scientific_payload(tmp_path):
    key_file = tmp_path / "artifact.key"
    signed = sign_artifact(
        {
            "params": {"sigma": 0.1, "epsilon": 0.25, "lambda_social": 0.5},
            "posterior_samples": np.array([[0.1, 0.25, 0.5]]),
            "calibration_diagnostics": {"status": "PASS", "ess": 12.0},
        },
        key_file=key_file,
    )
    assert verify_artifact(signed, key_file=key_file) is True
    assert verify_artifact({**signed, "params": {"sigma": 99.0}}, key_file=key_file) is False
    assert (
        verify_artifact(
            {**signed, "calibration_diagnostics": {"status": "PASS", "ess": 999.0}},
            key_file=key_file,
        )
        is False
    )

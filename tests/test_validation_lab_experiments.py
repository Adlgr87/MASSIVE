"""Regression tests for the curated real-experiment registry and provenance."""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path

import yaml

from massive.core.validation_lab.mechanisms import (
    evaluate_experiment_provenance,
    evaluate_experiment_registry,
)

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "datasets/validation_lab/experiments.csv"
PROVENANCE = ROOT / "datasets/validation_lab/provenance.json"
REQUIRED_FIELDS = {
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
}


def _rows() -> list[dict[str, str]]:
    with REGISTRY.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames is not None
        return list(reader)


def test_real_experiment_registry_and_provenance_pass() -> None:
    result = evaluate_experiment_registry(
        REGISTRY,
        min_experiments=10,
        min_sign_accuracy=0.70,
        provenance_path=PROVENANCE,
    )

    assert result["status"] == "PASS"
    assert result["metrics"]["n_real_experiments"] >= 10
    assert result["metrics"]["n_synthetic_experiments"] == 0
    assert result["metrics"]["n_invalid_rows"] == 0
    assert result["metrics"]["real_sign_accuracy"] == 1.0
    assert result["provenance_audit"]["status"] == "PASS"
    assert result["provenance_audit"]["metrics"]["n_sources"] == 6
    assert result["provenance_audit"]["metrics"]["n_experiments"] == 13
    assert result["metrics"]["mean_effect_size"] is None
    assert result["metrics"]["mean_hedges_g"] is None
    assert result["metrics"]["n_effect_size_metrics"] > 1
    assert any("heterogeneous" in note for note in result["limitations"])


def test_registry_schema_and_row_invariants() -> None:
    with REGISTRY.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames is not None
        assert set(reader.fieldnames) >= REQUIRED_FIELDS
        rows = list(reader)

    assert len(rows) >= 10
    assert len({row["experiment_id"] for row in rows}) == len(rows)
    for row in rows:
        assert row["status"] == "real"
        assert row["license"] == "CC BY 4.0"
        assert row["doi_or_url"].startswith("https://")
        assert row["provenance_id"] == row["experiment_id"]
        assert row["effect_size_metric"].strip()
        assert math.isfinite(float(row["effect_size"]))
        assert int(row["sample_size"]) > 0
        assert int(row["sample_size"]) == int(row["n_control"]) + int(row["n_treatment"])
        difference = float(row["treatment_mean"]) - float(row["control_mean"])
        observed_sign = 1 if difference > 0 else -1 if difference < 0 else 0
        expected_sign = {"+": 1, "-": -1, "0": 0}[row["expected_sign"]]
        assert observed_sign == expected_sign


def test_provenance_covers_every_registry_row_and_source() -> None:
    payload = json.loads(PROVENANCE.read_text(encoding="utf-8"))
    rows = _rows()

    assert set(payload["experiments"]) == {row["experiment_id"] for row in rows}
    assert len(payload["sources"]) == 6
    for row in rows:
        entry = payload["experiments"][row["experiment_id"]]
        assert entry["source_id"] in payload["sources"]
        assert entry["evidence"].strip()
        assert entry["evidence_location"].strip()
        assert entry["extraction_notes"].strip()
        assert entry["extracted_values"]["effect_size"] == float(row["effect_size"])
    assert {item["phenomenon"] for item in payload["uncovered_phenomena"]} >= {
        "spiral_of_silence",
        "institutional_distrust",
        "influencer_vs_peer",
        "economic_interest",
        "identity_anchor",
    }
    assert all(
        isinstance(item.get("reason"), str) and item["reason"].strip()
        for item in payload["uncovered_phenomena"]
    )


def test_tampered_effect_size_blocks_registry(tmp_path: Path) -> None:
    rows = _rows()
    rows[0]["effect_size"] = "999"
    path = tmp_path / "experiments.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)

    result = evaluate_experiment_registry(path, provenance_path=PROVENANCE)

    assert result["status"] == "BLOCKED"
    assert result["provenance_audit"]["status"] == "BLOCKED"
    assert any(
        "effect_size disagrees with provenance" in error
        for error in result["provenance_audit"]["errors"]
    )


def test_missing_evidence_blocks_provenance(tmp_path: Path) -> None:
    payload = json.loads(PROVENANCE.read_text(encoding="utf-8"))
    first_id = next(iter(payload["experiments"]))
    payload["experiments"][first_id]["evidence"] = ""
    path = tmp_path / "provenance.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    result = evaluate_experiment_provenance(path, registry_path=REGISTRY)

    assert result["status"] == "BLOCKED"
    assert any("placeholder evidence" in error for error in result["errors"])


def test_malformed_source_id_blocks_provenance(tmp_path: Path) -> None:
    payload = json.loads(PROVENANCE.read_text(encoding="utf-8"))
    first_id = next(iter(payload["experiments"]))
    payload["experiments"][first_id]["source_id"] = []
    path = tmp_path / "provenance.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    result = evaluate_experiment_provenance(path, registry_path=REGISTRY)

    assert result["status"] == "BLOCKED"
    assert any("references unknown source []" in error for error in result["errors"])


def test_empty_registry_blocks_provenance(tmp_path: Path) -> None:
    registry = tmp_path / "experiments.csv"
    registry.write_text(",".join(REQUIRED_FIELDS) + "\n", encoding="utf-8")

    result = evaluate_experiment_provenance(PROVENANCE, registry_path=registry)

    assert result["status"] == "BLOCKED"
    assert "registry has no experiment rows" in result["errors"]


def test_validation_configs_declare_provenance() -> None:
    for name in ("validation_lab.yaml", "validation_lab.smoke.yaml"):
        config = yaml.safe_load((ROOT / "configs" / name).read_text(encoding="utf-8"))
        assert config["experiments"]["registry"] == "datasets/validation_lab/experiments.csv"
        assert config["experiments"]["provenance"] == "datasets/validation_lab/provenance.json"

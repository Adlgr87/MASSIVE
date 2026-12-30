"""Tests for MASSIVE validation-lab mechanism probes."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from massive.core.validation_lab import mechanisms
from massive.core.validation_lab.mechanisms import (
    assimilation_robustness,
    evaluate_experiment_registry,
    lod_equivalence,
    morris_sensitivity,
    quantization_dead_zone_probe,
)


def test_morris_monotonic_ranking_and_required_statistics(monkeypatch: pytest.MonkeyPatch) -> None:
    def linear_simulator(**kwargs: object) -> tuple[np.ndarray, np.ndarray]:
        response = float(
            2.0 * kwargs["sigma"] + 3.0 * kwargs["epsilon"] + 10.0 * kwargs["lambda_social"]
        )
        trajectory = np.full(int(kwargs["n_steps"]) + 1, response, dtype=np.float64)
        final = np.array([-response, response], dtype=np.float64)
        return trajectory, final

    monkeypatch.setattr(mechanisms, "simulate_opinion_dynamics", linear_simulator)
    training = [("train_case", np.zeros(5, dtype=np.float64))]
    base = {"sigma": 0.05, "epsilon": 0.25, "lambda_social": 0.5}
    config = {"n_trajectories": 6, "grid_levels": 5, "n_agents": 8}

    result = morris_sensitivity(training, base, config, seed=42)

    assert result["status"] == "PASS"
    assert result["ranking"] == ["lambda_social", "epsilon", "sigma"]
    assert [result["sensitivity"][name]["rank"] for name in result["ranking"]] == [1, 2, 3]
    for name in result["parameter_names"]:
        stats = result["sensitivity"][name]
        assert {"mu", "mu_star", "sigma", "elasticity", "rank", "fragile"} <= stats.keys()
        assert math.isfinite(stats["mu"])
        assert math.isfinite(stats["mu_star"])
        assert math.isfinite(stats["sigma"])
        assert stats["mu_star"] >= 0.0
        assert stats["fragile"] is False
    assert result["sensitivity"]["lambda_social"]["mu_star"] == pytest.approx(10.0)
    assert result["sensitivity"]["epsilon"]["mu_star"] == pytest.approx(3.0)
    assert result["sensitivity"]["sigma"]["mu_star"] == pytest.approx(2.0)


def test_morris_marks_nonlinear_fragile_parameter(monkeypatch: pytest.MonkeyPatch) -> None:
    def nonlinear_simulator(**kwargs: object) -> tuple[np.ndarray, np.ndarray]:
        response = float(kwargs["lambda_social"]) ** 3
        trajectory = np.full(int(kwargs["n_steps"]) + 1, response, dtype=np.float64)
        return trajectory, np.array([-response, response], dtype=np.float64)

    monkeypatch.setattr(mechanisms, "simulate_opinion_dynamics", nonlinear_simulator)
    result = morris_sensitivity(
        [("train_case", np.zeros(5, dtype=np.float64))],
        {"sigma": 0.05, "epsilon": 0.25, "lambda_social": 0.5},
        {"n_trajectories": 8, "grid_levels": 7, "n_agents": 8},
        seed=42,
    )

    lambda_stats = result["sensitivity"]["lambda_social"]
    assert lambda_stats["elasticity"] is not None
    assert abs(lambda_stats["elasticity"]) > 1.0
    assert lambda_stats["fragile"] is True


def test_mechanism_section_uses_nested_real_config() -> None:
    config = {
        "mechanisms": {
            "lod": {
                "n_agents": 200,
                "m_clusters": [10, 20, 50, 200],
                "steps": 20,
                "n_seeds": 10,
            }
        }
    }

    settings = mechanisms._section(config, "lod")

    assert settings["n_agents"] == 200
    assert settings["m_clusters"] == [10, 20, 50, 200]
    assert settings["steps"] == 20
    assert settings["n_seeds"] == 10


def test_lod_identity_exact_count_conservation_and_finite_wasserstein() -> None:
    config = {
        "n_agents": 12,
        "m_clusters": [4, 12],
        "steps": 2,
        "n_seeds": 1,
        "max_wasserstein": 2.0,
        "max_polarization_error": 2.0,
        "min_sign_agreement": 0.0,
    }

    result = lod_equivalence(None, config, seed=42)

    assert result["status"] == "PASS"
    assert result["engine"] == "simulate_opinion_dynamics"
    assert result["day_zero_polarization_exact"] is True
    assert result["identity_control"]["all_exact"] is True
    assert result["identity_control"]["max_abs_state_difference"] == 0.0
    assert result["metrics"]["count_conservation"] is True
    assert result["metrics"]["n_sweep_runs"] == 1
    assert result["approximation_bias"]["n_runs"] == 1
    for run in result["runs"]:
        assert run["count_sum"] == 12
        assert run["distribution_size"] == 12
        assert run["count_conserved"] is True
        assert run["day_zero_polarization"] == pytest.approx(0.35)
        assert run["aggregate_day_zero_polarization"] == pytest.approx(
            run["day_zero_polarization"], abs=1e-12
        )
        assert run["day_zero_polarization_exact"] is True
        assert math.isfinite(run["wasserstein"])
        assert run["wasserstein"] >= 0.0
        assert 0.0 <= run["ks"] <= 1.0
        assert 0.0 <= run["sign_agreement"] <= 1.0
    identity = next(run for run in result["runs"] if run["m_clusters"] == 12)
    assert identity["identity_control"]["identity_exact"] is True
    assert identity["wasserstein"] == 0.0


def test_lod_uses_candidate_physics_instead_of_defaults() -> None:
    candidate = {"sigma": 0.11, "epsilon": 0.27, "lambda_social": 0.62}
    config = {
        "n_agents": 12,
        "m_clusters": [4, 12],
        "steps": 2,
        "n_seeds": 1,
        "max_wasserstein": 2.0,
        "max_polarization_error": 2.0,
        "min_sign_agreement": 0.0,
    }

    result = lod_equivalence(candidate, config, seed=42)

    assert result["physics_source"] == "candidate"
    assert result["physics"] == {**candidate, "eta": 0.1}


def test_lod_matches_unmodified_simulator_day_zero_for_compressed_groups() -> None:
    result = lod_equivalence(
        None,
        {
            "n_agents": 12,
            "m_clusters": [4, 12],
            "steps": 2,
            "n_seeds": 1,
            "initial_polarization": 0.1,
            "max_wasserstein": 2.0,
            "max_polarization_error": 2.0,
            "min_sign_agreement": 0.0,
        },
        seed=42,
    )
    assert result["status"] == "PASS"
    for run in result["runs"]:
        assert run["micro_simulator_day_zero"] == pytest.approx(0.1, abs=1e-10)
        assert run["aggregate_simulator_day_zero"] == pytest.approx(0.1, abs=1e-10)
        assert run["day_zero_polarization_exact"] is True


def test_lod_requires_compressed_sweep() -> None:
    result = lod_equivalence(
        None,
        {
            "n_agents": 8,
            "m_clusters": [8],
            "steps": 1,
            "n_seeds": 1,
            "max_wasserstein": 1.0,
            "min_sign_agreement": 0.0,
        },
        seed=42,
    )

    assert result["status"] == "BLOCKED"
    assert "M<N" in result["reason"]


def test_lod_uses_compact_engine_for_micro_and_aggregate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = mechanisms.simulate_opinion_dynamics
    calls: list[int] = []

    def recording_simulator(**kwargs: object) -> tuple[np.ndarray, np.ndarray]:
        calls.append(int(kwargs["n_agents"]))
        return original(**kwargs)

    monkeypatch.setattr(mechanisms, "simulate_opinion_dynamics", recording_simulator)
    result = lod_equivalence(
        None,
        {"n_agents": 12, "m_clusters": [4, 12], "steps": 1, "n_seeds": 1},
        seed=42,
    )

    assert result["status"] in {"PASS", "FAIL"}
    assert calls == [12, 4, 12]
    assert all(run["day_zero_polarization_exact"] for run in result["runs"])


def test_quantization_reports_half_bin_and_empirical_dead_zone() -> None:
    result = quantization_dead_zone_probe({"dt_values": [0.001, 0.01], "n_samples": 1024}, seed=42)

    assert result["status"] == "PASS"
    assert result["analytical_half_bin"] == pytest.approx(1.0 / 255.0)
    assert result["analytical_half_bins"]["opinion"] == pytest.approx(1.0 / 255.0)
    assert result["analytical_half_bins"]["unipolar"] == pytest.approx(1.0 / 510.0)
    assert len(result["probes"]) == 2
    small, large = result["probes"]
    assert small["empirical_unchanged_fraction"] > large["empirical_unchanged_fraction"]
    for probe in result["probes"]:
        assert 0.0 <= probe["empirical_unchanged_fraction"] <= 1.0
        assert 0.0 <= probe["analytical_unchanged_fraction"] <= 1.0
        for dimension in probe["by_dimension"].values():
            assert dimension["max_roundtrip_error"] <= dimension["analytical_half_bin"] + 1e-6


def test_quantization_rejects_broken_unipolar_floor_quantizer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_quantize_state(state: np.ndarray) -> np.ndarray:
        codes = np.empty(state.shape, dtype=np.uint8)
        codes[:, 0] = np.round((state[:, 0] + 1.0) * 127.5).astype(np.uint8)
        codes[:, 1] = np.floor(state[:, 1] * 255.0).astype(np.uint8)
        return codes

    original_import = mechanisms.importlib.import_module

    def importing(name: str) -> object:
        if name == "massive_engine":
            return SimpleNamespace(quantize_state=broken_quantize_state)
        return original_import(name)

    monkeypatch.setattr(mechanisms.importlib, "import_module", importing)
    result = quantization_dead_zone_probe({"dt_values": [0.001], "n_samples": 512}, seed=42)

    assert result["status"] == "FAIL"
    assert result["metrics"]["passed_by_dimension"] == {
        "opinion": True,
        "unipolar": False,
    }
    assert (
        result["metrics"]["max_roundtrip_error_by_dimension"]["unipolar"]
        > result["analytical_half_bins"]["unipolar"]
    )


def test_assimilation_clean_noisy_and_corrupt_conditions() -> None:
    result = assimilation_robustness({"n_steps": 24, "n_ensemble": 12}, seed=42)

    assert result["status"] == "PASS"
    assert result["synthetic"] is True
    assert result["data_kind"] == "synthetic"
    assert set(result["conditions"]) == {"clean", "noisy", "corrupt"}
    for condition in result["conditions"].values():
        assert math.isfinite(condition["mae"])
        assert math.isfinite(condition["divergence"])
        assert condition["observation_steps"] == list(range(1, 24))
    assert result["conditions"]["corrupt"]["n_corrupt_observations"] == 2
    assert (
        result["conditions"]["corrupt"]["final_divergence"]
        > result["conditions"]["clean"]["final_divergence"]
    )
    assert result["metrics"]["clean_improves"] is True
    assert result["metrics"]["noisy_improves"] is True


def test_assimilation_corruption_divergence_affects_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def corruption_blind_assimilate(
        history: list[dict[str, float]],
        observations: dict[int, float],
        **kwargs: object,
    ) -> SimpleNamespace:
        estimate = np.array([[entry["opinion"] - 0.08] for entry in history], dtype=np.float64)
        return SimpleNamespace(
            assimilated_mean=estimate,
            observation_steps=sorted(observations),
        )

    original_import = mechanisms.importlib.import_module

    def importing(name: str) -> object:
        if name == "massive_core.data_assimilation.workflow":
            return SimpleNamespace(assimilate_history_observations=corruption_blind_assimilate)
        return original_import(name)

    monkeypatch.setattr(mechanisms.importlib, "import_module", importing)
    result = assimilation_robustness({"n_steps": 12, "n_ensemble": 8}, seed=42)

    assert result["status"] == "FAIL"
    assert result["metrics"]["clean_improves"] is True
    assert result["metrics"]["noisy_improves"] is True
    assert result["metrics"]["corruption_gate_required"] is True
    assert result["metrics"]["corruption_increases_final_divergence"] is False

    diagnostic = assimilation_robustness(
        {"n_steps": 12, "n_ensemble": 8, "require_corruption_divergence": False},
        seed=42,
    )
    assert diagnostic["status"] == "PASS"
    assert diagnostic["metrics"]["corruption_gate_required"] is False


def test_assimilation_optional_capability_can_be_blocked() -> None:
    result = assimilation_robustness({"enabled": False}, seed=42)

    assert result["status"] == "BLOCKED"
    assert result["capability_available"] is False
    assert result["synthetic"] is True


def _experiment_row(
    experiment_id: str,
    expected_sign: str,
    control_mean: float,
    treatment_mean: float,
    *,
    source: str = "doi:10.1000/validation-study",
    license: str = "CC-BY-4.0",
    doi_or_url: str = "https://doi.org/10.1000/validation-study",
    effect_size: float = 0.5,
    sample_size: int = 40,
    status: str = "real",
) -> dict[str, object]:
    return {
        "experiment_id": experiment_id,
        "mechanism": "social_influence",
        "expected_sign": expected_sign,
        "control_mean": control_mean,
        "treatment_mean": treatment_mean,
        "n_control": 20,
        "n_treatment": 20,
        "source": source,
        "license": license,
        "doi_or_url": doi_or_url,
        "effect_size": effect_size,
        "sample_size": sample_size,
        "status": status,
    }


def test_empty_experiment_registry_is_blocked(tmp_path: Path) -> None:
    path = tmp_path / "experiments.csv"
    path.write_text(
        "experiment_id,mechanism,expected_sign,control_mean,treatment_mean,"
        "n_control,n_treatment,source,license,doi_or_url,effect_size,sample_size,status\n",
        encoding="utf-8",
    )

    result = evaluate_experiment_registry(path)

    assert result["status"] == "BLOCKED"
    assert result["experiments"] == []
    assert result["metrics"]["n_experiments"] == 0
    assert result["metrics"]["n_real_experiments"] == 0


def test_synthetic_test_only_registry_reports_sign_accuracy_but_is_blocked(tmp_path: Path) -> None:
    rows = [
        _experiment_row(
            "synthetic-1",
            "+",
            0.2,
            0.4,
            source="synthetic test fixture",
            license="test-only",
            status="synthetic",
            doi_or_url="fixture",
            effect_size=-0.5,
        ),
        _experiment_row(
            "synthetic-2",
            "-",
            0.4,
            0.2,
            source="synthetic test fixture",
            license="test-only",
            status="synthetic",
            doi_or_url="fixture",
            effect_size=0.5,
        ),
    ]
    path = tmp_path / "experiments.json"
    path.write_text(json.dumps(rows), encoding="utf-8")

    result = evaluate_experiment_registry(path, min_experiments=1, min_sign_accuracy=0.7)

    assert result["status"] == "BLOCKED"
    assert result["metrics"]["n_experiments"] == 2
    assert result["metrics"]["n_real_experiments"] == 0
    assert result["metrics"]["n_synthetic_experiments"] == 2
    assert result["metrics"]["sign_accuracy"] == 1.0
    assert result["metrics"]["synthetic_sign_accuracy"] == 1.0
    assert result["metrics"]["real_sign_accuracy"] is None
    assert all(row["synthetic"] is True for row in result["experiments"])


def test_experiment_registry_computes_difference_hedges_g_ci_and_sign_accuracy(
    tmp_path: Path,
) -> None:
    rows = [
        _experiment_row("real-1", "+", 0.2, 0.4),
        _experiment_row("real-2", "-", 0.4, 0.2),
    ]
    path = tmp_path / "experiments.json"
    path.write_text(json.dumps({"experiments": rows}), encoding="utf-8")

    result = evaluate_experiment_registry(path, min_experiments=2, min_sign_accuracy=0.7)

    assert result["status"] == "PASS"
    assert result["metrics"]["real_sign_accuracy"] == 1.0
    assert result["metrics"]["n_real_effect_sizes"] == 2
    first, second = result["experiments"]
    assert first["difference"] == pytest.approx(0.2)
    assert second["difference"] == pytest.approx(-0.2)
    assert first["hedges_g"] == pytest.approx(-second["hedges_g"])
    assert first["variance_assumption"] == "bernoulli_from_means"
    assert first["ci_95"][0] < first["difference"] < first["ci_95"][1]
    assert first["hedges_g_ci_95"][0] < first["hedges_g"] < first["hedges_g_ci_95"][1]
    assert first["reference"] == "10.1000/validation-study"
    assert first["reference_verified_online"] is False
    assert result["metrics"]["n_real_effect_sizes"] == 2


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source", "x"),
        ("license", "x"),
        ("doi_or_url", "not-a-reference"),
        ("effect_size", "not-numeric"),
        ("effect_size", "nan"),
        ("sample_size", 0),
        ("sample_size", -1),
        ("status", "unknown"),
    ],
)
def test_experiment_registry_rejects_unverifiable_real_rows(
    tmp_path: Path, field: str, value: object
) -> None:
    row = _experiment_row("bad-real", "+", 0.2, 0.4)
    if field == "doi_or_url":
        row["source"] = "Journal of Validation Studies"
    row[field] = value
    path = tmp_path / "experiments.json"
    path.write_text(json.dumps([row]), encoding="utf-8")

    result = evaluate_experiment_registry(path, min_experiments=1)

    assert result["status"] == "BLOCKED"
    assert result["metrics"]["n_real_experiments"] == 0
    assert len(result["invalid_rows"]) == 1


def test_ten_placeholder_experiment_rows_cannot_pass(tmp_path: Path) -> None:
    rows = [
        _experiment_row(f"placeholder-{index}", "+", 0.2, 0.4, source="x", license="x")
        for index in range(10)
    ]
    path = tmp_path / "experiments.json"
    path.write_text(json.dumps(rows), encoding="utf-8")

    result = evaluate_experiment_registry(path, min_experiments=10)

    assert result["status"] == "BLOCKED"
    assert result["metrics"]["n_experiments"] == 0
    assert result["metrics"]["n_real_experiments"] == 0
    assert len(result["invalid_rows"]) == 10


def test_experiment_registry_fails_when_real_sign_accuracy_is_low(tmp_path: Path) -> None:
    rows = [
        _experiment_row("real-1", "-", 0.2, 0.4),
        _experiment_row("real-2", "+", 0.4, 0.2),
    ]
    path = tmp_path / "experiments.json"
    path.write_text(json.dumps(rows), encoding="utf-8")

    result = evaluate_experiment_registry(path, min_experiments=2, min_sign_accuracy=0.7)

    assert result["status"] == "FAIL"
    assert result["metrics"]["real_sign_accuracy"] == 0.0


def test_experiment_registry_missing_required_fields_is_blocked(tmp_path: Path) -> None:
    path = tmp_path / "experiments.json"
    path.write_text(json.dumps([{"experiment_id": "incomplete"}]), encoding="utf-8")

    result = evaluate_experiment_registry(path)

    assert result["status"] == "BLOCKED"
    assert "source" in result["missing_fields"]
    assert result["experiments"] == []

"""Layer 4 — Historical backtesting framework for MASSIVE.

Runs sealed historical election/protest cases through the MASSIVE opinion
dynamics engine starting from day-0 conditions only and compares the
simulated trajectory to the observed historical reality.

Validation metrics
==================
- **Wasserstein-1** and **KL divergence** (symmetric / J-divergence) on
  aggregate trajectories, or on distributions only when genuine samples
  are supplied on both sides
- **DTW-RMSE** — Dynamic Time Warping root-mean-square error
- **Direction error** — fraction of steps with wrong sign of change
- **Coverage at 90 % CI** — fraction of observed values within the
  90 % credible interval of the simulation ensemble

The framework enforces pre-registration: tests, thresholds, and hypotheses
are recorded *before* the simulation is run, following best practices for
ex-post outcome validation (similar to PVU-BS pre-registration).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import yaml
from scipy.optimize import brentq
from scipy.stats import wasserstein_distance

from massive.core.data_provenance import hash_directory, hash_file
from massive.core.physics_calibration import (
    PARAM_NAMES,
    PHYSICS_RANGES,
    PhysicsParams,
    p_to_opinions,
    simulate_opinion_dynamics,
)
from massive.core.validation_lab.preregistration import sign_artifact, verify_artifact

# ── Defaults ────────────────────────────────────────────────────────────────

_REPO_ROOT = Path(__file__).resolve().parents[2]
# The sealed historical cases live in real_cases/ (validated by
# scripts/validate_dataset.py). The ground_truth/ directory holds extended
# microdata + network topology (Layer 1), not case subdirectories.
_GROUND_TRUTH_DIR = _REPO_ROOT / "datasets" / "real_cases"
_GROUND_TRUTH_FALLBACK = _REPO_ROOT / "datasets" / "ground_truth"
_CONFIG_DIR = _REPO_ROOT / "configs" / "calibrated"
_THRESHOLD_PATH = _CONFIG_DIR / "backtest_thresholds.yaml"
_PARAM_PATH = _CONFIG_DIR / "physics_params_v1.0.0.yaml"
_PREREG_DIR = _REPO_ROOT / "reports" / "validation" / "prereg"
_PREREG_TEMPLATE = _CONFIG_DIR / "pre_registration_pvu_template.yaml"

# Ensemble uncertainty defaults.  The parameter kernel matches the ABC-SMC
# perturbation width (10% of each empirical prior range) but is centred on the
# calibrated values instead of drawing from unrelated fixed intervals.
_ENSEMBLE_PARAMETER_SPREAD = 0.10
_INITIAL_SHAPE_NOISE = 0.05
_DAY0_ATOL = 1e-12

# Steps in the PVU pre-registration protocol
_PRE_GATE = "G1"  # Pre-registration exists and is sealed
_SIM_GATE = "G2"  # Simulation runs from day-0 conditions
_METRIC_GATE = "G3"  # All metrics below thresholds
_COVERAGE_GATE = "G4"  # 90 % CI coverage ≥ coverage_min


# ── Metric functions ────────────────────────────────────────────────────────


def wasserstein_distance_1d(sim: np.ndarray, obs: np.ndarray) -> float:
    """Wasserstein-1 (earth-mover) distance between two 1-D samples.

    Wraps ``scipy.stats.wasserstein_distance``.

    Args:
        sim: Simulated distribution values.
        obs: Observed distribution values.

    Returns:
        Wasserstein-1 distance (0 = identical distributions).
    """
    sim_values = np.asarray(sim, dtype=np.float64).ravel()
    obs_values = np.asarray(obs, dtype=np.float64).ravel()
    if sim_values.size == 0 or obs_values.size == 0:
        return float("nan")
    return float(wasserstein_distance(sim_values, obs_values))


def kl_divergence(sim: np.ndarray, obs: np.ndarray, bins: int = 20) -> float:
    """Symmetric KL divergence (J-divergence) between two 1-D samples.

    ``J(P||Q) = KL(P||Q) + KL(Q||P)``

    For trajectory-scale comparisons (small sample sizes), the histogram
    estimator is unstable.  When both arrays have fewer than 50 elements
    the function falls back to a Gaussian approximation:

    .. math::
        J_{Gauss} = \\log\\frac{\\sigma_b}{\\sigma_a}
                  + \\frac{\\sigma_a^2 + (\\mu_a-\\mu_b)^2}{2\\sigma_b^2}
                  - \\tfrac12
                  + \\log\\frac{\\sigma_a}{\\sigma_b}
                  + \\frac{\\sigma_b^2 + (\\mu_a-\\mu_b)^2}{2\\sigma_a^2}
                  - \\tfrac12

    Otherwise a standard histogram + epsilon-smoothing estimator is used.

    Args:
        sim: Simulated distribution or trajectory values.
        obs: Observed distribution or trajectory values.
        bins: Number of histogram bins (default 20).

    Returns:
        Symmetric KL divergence (0 = identical distributions).
    """
    sim = np.asarray(sim, dtype=np.float64).ravel()
    obs = np.asarray(obs, dtype=np.float64).ravel()
    if sim.size == 0 or obs.size == 0:
        return float("nan")

    # Gaussian approximation for small samples (trajectories, etc.)
    if len(sim) < 50 or len(obs) < 50:
        mu_a, std_a = float(np.mean(sim)), float(np.std(sim)) + 1e-10
        mu_b, std_b = float(np.mean(obs)), float(np.std(obs)) + 1e-10
        var_a, var_b = std_a**2, std_b**2
        kl_ab = np.log(std_b / std_a) + (var_a + (mu_a - mu_b) ** 2) / (2 * var_b) - 0.5
        kl_ba = np.log(std_a / std_b) + (var_b + (mu_a - mu_b) ** 2) / (2 * var_a) - 0.5
        return float(kl_ab + kl_ba)

    lo = float(min(sim.min(), obs.min()))
    hi = float(max(sim.max(), obs.max()))
    if hi - lo < 1e-12:
        return 0.0  # identical single-point distributions

    edges = np.linspace(lo, hi, bins + 1)
    p_hist, _ = np.histogram(sim, bins=edges, density=True)
    q_hist, _ = np.histogram(obs, bins=edges, density=True)

    eps = 1e-10
    p_hist = p_hist + eps
    q_hist = q_hist + eps
    p_hist = p_hist / p_hist.sum()
    q_hist = q_hist / q_hist.sum()

    kl_pq = np.sum(p_hist * np.log(p_hist / q_hist))
    kl_qp = np.sum(q_hist * np.log(q_hist / p_hist))
    return float(kl_pq + kl_qp)


def dtw_rmse(sim: np.ndarray, obs: np.ndarray) -> float:
    """Dynamic Time Warping RMSE between two 1-D trajectories.

    Finds the optimal alignment path that minimises cumulative squared
    error, then returns the RMSE along that path.

    Args:
        sim: Simulated trajectory.
        obs: Observed trajectory.

    Returns:
        DTW-RMSE along the optimal warping path, or NaN if either input
        is empty.
    """
    sim = np.asarray(sim, dtype=np.float64).ravel()
    obs = np.asarray(obs, dtype=np.float64).ravel()
    n, m = len(sim), len(obs)

    if n == 0 or m == 0:
        return float("nan")

    # Accumulated cost matrix
    D = np.full((n + 1, m + 1), np.inf, dtype=np.float64)
    D[0, 0] = 0.0

    for i in range(1, n + 1):
        for j in range(1, m + 1):
            cost = (sim[i - 1] - obs[j - 1]) ** 2
            D[i, j] = cost + min(D[i - 1, j], D[i, j - 1], D[i - 1, j - 1])

    # Backtrack to find the path
    path: list[tuple[int, int]] = []
    i, j = n, m
    while i > 0 or j > 0:
        if i == 0:
            j -= 1
        elif j == 0:
            i -= 1
        else:
            candidates = [D[i - 1, j], D[i, j - 1], D[i - 1, j - 1]]
            argmin = int(np.argmin(candidates))
            if argmin == 0:
                i -= 1
            elif argmin == 1:
                j -= 1
            else:
                i -= 1
                j -= 1
        path.append((i, j))

    path.reverse()
    squared_errors = np.array(
        [(sim[idx_i - 1] - obs[idx_j - 1]) ** 2 for idx_i, idx_j in path if idx_i > 0 and idx_j > 0]
    )
    if len(squared_errors) == 0:
        return 0.0
    return float(np.sqrt(np.mean(squared_errors)))


def direction_error(sim: np.ndarray, obs: np.ndarray) -> float:
    """Fraction of steps where the simulated direction of change disagrees
    with the observed direction.

    "Direction" is the sign of the first difference (ΔP).  A step error
    occurs when ``sign(Δsim) ≠ sign(Δobs)``.  Two zero changes are
    correct; exactly one zero change is an error.  Fewer than two points
    yields NaN because direction is undefined.

    Args:
        sim: Simulated trajectory.
        obs: Observed trajectory (same length after resampling).

    Returns:
        Direction error fraction in [0, 1].
    """
    sim = np.asarray(sim, dtype=np.float64).ravel()
    obs = np.asarray(obs, dtype=np.float64).ravel()

    if len(sim) < 2 or len(obs) < 2:
        return float("nan")

    sim = _resample_trajectory(sim, len(obs))
    sim_diff = np.diff(sim)
    obs_diff = np.diff(obs)

    # Sign comparison already implements the required zero semantics:
    # both unchanged is correct, while exactly one unchanged is an error.
    errors = np.sign(sim_diff) != np.sign(obs_diff)
    return float(np.mean(errors))


def coverage_90ci(
    prediction_intervals: np.ndarray | list[tuple[float, float]],
    actual_values: np.ndarray,
) -> float:
    """Fraction of actual values within the 90 % credible interval.

    Args:
        prediction_intervals: Array of shape ``(n_steps, 2)`` or a list
            of ``(lower, upper)`` pairs.
        actual_values: Observed values at each step.

    Returns:
        Coverage fraction in [0, 1] (1.0 = all observed values inside
        the intervals).
    """
    intervals = np.asarray(prediction_intervals, dtype=np.float64)
    actual = np.asarray(actual_values, dtype=np.float64).ravel()

    if intervals.size == 0 or actual.size == 0:
        return 0.0

    if intervals.ndim == 1:
        intervals = intervals.reshape(-1, 2)

    n = min(intervals.shape[0], len(actual))
    if n == 0:
        return 0.0

    lower = intervals[:n, 0]
    upper = intervals[:n, 1]

    within = np.sum((actual[:n] >= lower) & (actual[:n] <= upper))
    return float(within / n)


# ── Data classes ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class BacktestMetrics:
    """Container for backtest evaluation metrics.

    Args:
        wasserstein: Wasserstein-1 on supplied distributions, or on the
            aggregate trajectory when distribution samples are unavailable.
        kl_divergence: Symmetric KL divergence under the same data contract.
        dtw_rmse: DTW-RMSE on aggregate trajectory.
        direction_error: Fraction of direction-misprediction steps.
        coverage_90ci: Fraction of observations inside the 90 % CI.
        passed_all: Whether all process and coverage metrics passed their thresholds.
        process_passed: Whether Wasserstein, KL, DTW, and direction thresholds passed.
        coverage_passed: Whether the 90% CI coverage threshold passed.
        thresholds: Dict of threshold values used for gating.
    """

    wasserstein: float
    kl_divergence: float
    dtw_rmse: float
    direction_error: float
    coverage_90ci: float
    passed_all: bool
    thresholds: dict[str, float]
    process_passed: bool = False
    coverage_passed: bool = False


@dataclass
class BacktestResult:
    """Full result of a backtest run.

    Args:
        case_id: Identifier of the historical case tested.
        seed: Random seed used for the simulation.
        simulated_trajectory: Simulated P trajectory.
        observed_trajectory: Observed P trajectory from sealed data.
        simulated_distribution: Genuine final simulated opinion sample.
        observed_distribution: Genuine observed opinion sample when supplied;
            otherwise an empty array because scalar P does not identify a
            latent opinion distribution.
        prediction_intervals: 90 % CI bounds at each step.
        metrics: :class:`BacktestMetrics` with all metric values.
        gates: Dict mapping gate names (G1–G4) to pass/fail booleans.
        prereg_path: Path to the pre-registration file (sealed before run).
        elapsed_seconds: Wall-clock time of the simulation.
        reference_trajectory: Calibrated point-parameter trajectory scored
            against the same observations and posterior-predictive intervals.
        reference_metrics: Metrics for ``reference_trajectory``.  These are
            reported separately; G3/G4 remain defined by the scored ensemble.
        ensemble_parameters: Sampled ``(sigma, epsilon, lambda_social)`` values
            for every scored ensemble member.
        member_initial_polarization: Measured day-0 standard deviation for
            every ensemble member, retained as G2 audit evidence.
    """

    case_id: str
    seed: int
    simulated_trajectory: np.ndarray
    observed_trajectory: np.ndarray
    simulated_distribution: np.ndarray
    observed_distribution: np.ndarray
    prediction_intervals: np.ndarray
    metrics: BacktestMetrics
    gates: dict[str, bool]
    prereg_path: str
    elapsed_seconds: float
    reference_trajectory: np.ndarray | None = field(default=None)
    reference_metrics: BacktestMetrics | None = field(default=None)
    ensemble_parameters: np.ndarray | None = field(default=None)
    member_initial_polarization: np.ndarray | None = field(default=None)

    def to_dict(self) -> dict[str, Any]:
        """Serialise the result to a JSON-friendly dictionary."""
        return {
            "case_id": self.case_id,
            "seed": self.seed,
            "simulated_trajectory": self.simulated_trajectory.tolist(),
            "observed_trajectory": self.observed_trajectory.tolist(),
            "simulated_distribution": self.simulated_distribution.tolist(),
            "observed_distribution": self.observed_distribution.tolist(),
            "prediction_intervals": self.prediction_intervals.tolist(),
            "metrics": _metrics_to_dict(self.metrics),
            "reference_trajectory": (
                self.reference_trajectory.tolist()
                if self.reference_trajectory is not None
                else None
            ),
            "reference_metrics": (
                _metrics_to_dict(self.reference_metrics)
                if self.reference_metrics is not None
                else None
            ),
            "ensemble_parameters": (
                self.ensemble_parameters.tolist() if self.ensemble_parameters is not None else None
            ),
            "member_initial_polarization": (
                self.member_initial_polarization.tolist()
                if self.member_initial_polarization is not None
                else None
            ),
            "gates": self.gates,
            "prereg_path": self.prereg_path,
            "elapsed_seconds": self.elapsed_seconds,
        }


# ── Backtester ──────────────────────────────────────────────────────────────


class Backtester:
    """Historical backtesting engine for MASSIVE calibration validation.

    Loads sealed historical cases from ``datasets/ground_truth``, runs a blind
    simulation from day-0 conditions only, and evaluates the result against
    pre-registered thresholds.

    Args:
        ground_truth_dir: Path to the sealed historical data directory.
        threshold_path: Path to the backtest thresholds YAML.
        param_path: Path to the calibrated physics params YAML.
        n_agents: Number of agents per simulation.
        ensemble_size: Number of ensemble members for CI estimation.
        seed: Default random seed.
        preregistration_dir: Directory containing sealed preregistration
            records (defaults to ``reports/validation/prereg``).  Records are
            never created by :meth:`pre_register` or :meth:`run_backtest`.
        strict_day0: Raise if the day-0 input invariance check fails.
        posterior_samples: Optional ``(n_samples, 3)`` posterior draws in
            ``(sigma, epsilon, lambda_social)`` order.  When supplied, ensemble
            members resample these draws; otherwise parameters are drawn from a
            Gaussian kernel centred on the calibrated values.
        ensemble_parameter_spread: Gaussian parameter standard deviation as a
            fraction of each empirical prior range.  Ignored when posterior
            samples are supplied.
        initial_shape_noise: Additive latent-opinion shape perturbation before
            exact day-0 polarization is restored.
        key_file: External HMAC key file for preregistration authentication.
    """

    def __init__(
        self,
        ground_truth_dir: str | Path | None = None,
        threshold_path: str | Path | None = None,
        param_path: str | Path | None = None,
        calibrated_params: PhysicsParams | None = None,
        n_agents: int = 100,
        ensemble_size: int = 30,
        seed: int = 42,
        prereg_dir: str | Path | None = None,
        registry_path: str | Path | None = None,
        preregistration_dir: str | Path | None = None,
        strict_day0: bool = True,
        posterior_samples: np.ndarray | None = None,
        ensemble_parameter_spread: float = _ENSEMBLE_PARAMETER_SPREAD,
        initial_shape_noise: float = _INITIAL_SHAPE_NOISE,
        key_file: str | Path | None = None,
    ) -> None:
        if n_agents < 1 or ensemble_size < 1:
            raise ValueError("n_agents and ensemble_size must be positive")
        if not np.isfinite(ensemble_parameter_spread) or ensemble_parameter_spread < 0:
            raise ValueError("ensemble_parameter_spread must be finite and non-negative")
        if not np.isfinite(initial_shape_noise) or initial_shape_noise < 0:
            raise ValueError("initial_shape_noise must be finite and non-negative")

        self.ground_truth_dir = Path(ground_truth_dir or _GROUND_TRUTH_DIR)
        self.threshold_path = Path(threshold_path or _THRESHOLD_PATH)
        self.param_path = Path(param_path or _PARAM_PATH)
        # Pre-registration artefacts are *evidence*: they must not be rewritten
        # as a side effect of running a test or a throw-away backtest. Callers
        # that do not intend to seal the canonical record pass a temp dir here.
        if (
            prereg_dir is not None
            and preregistration_dir is not None
            and Path(prereg_dir) != Path(preregistration_dir)
        ):
            raise ValueError("prereg_dir and preregistration_dir must refer to the same path")
        selected_prereg_dir = preregistration_dir if preregistration_dir is not None else prereg_dir
        self.prereg_dir = Path(selected_prereg_dir or _PREREG_DIR)
        self.registry_path = registry_path
        self._calibrated_params = calibrated_params
        self.n_agents = n_agents
        self.ensemble_size = ensemble_size
        self.seed = seed
        self.preregistration_dir = self.prereg_dir
        self.strict_day0 = strict_day0
        self.ensemble_parameter_spread = float(ensemble_parameter_spread)
        self.initial_shape_noise = float(initial_shape_noise)
        self.key_file = Path(key_file) if key_file is not None else None
        self.posterior_samples = self._validate_posterior_samples(posterior_samples)
        self._thresholds: dict[str, float] | None = None
        self._params: PhysicsParams | None = None
        self._registered: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _validate_posterior_samples(samples: np.ndarray | None) -> np.ndarray | None:
        """Validate and copy optional posterior draws without mutating callers."""
        if samples is None:
            return None
        array = np.asarray(samples, dtype=np.float64)
        if array.ndim != 2 or array.shape[1] != len(PARAM_NAMES) or array.shape[0] == 0:
            raise ValueError("posterior_samples must have shape (n_samples, 3)")
        if not np.all(np.isfinite(array)):
            raise ValueError("posterior_samples must contain only finite values")
        for index, name in enumerate(PARAM_NAMES):
            lo, hi = PHYSICS_RANGES[name]
            if np.any((array[:, index] < lo) | (array[:, index] > hi)):
                raise ValueError(f"posterior_samples {name} values outside [{lo}, {hi}]")
        return array.copy()

    # ── Config loading ──────────────────────────────────────────────────────

    @property
    def thresholds(self) -> dict[str, float]:
        """Backtest thresholds dict (loaded from YAML)."""
        if self._thresholds is None:
            if self.threshold_path.exists():
                with open(self.threshold_path, encoding="utf-8") as fh:
                    data = yaml.safe_load(fh)
                self._thresholds = data.get("thresholds", {})
            else:
                self._thresholds = _default_thresholds()
        return self._thresholds

    @property
    def params(self) -> PhysicsParams:
        """Calibrated physics parameters."""
        if self._params is None:
            if self._calibrated_params is not None:
                self._params = self._calibrated_params
            else:
                from massive.core.physics_calibration import load_calibrated_params

                if self.param_path.exists():
                    self._params = load_calibrated_params(str(self.param_path))
                else:
                    self._params = PhysicsParams()
            self._params.validate()
        return self._params

    # ── Event loading ───────────────────────────────────────────────────────

    def load_event(self, case_id: str) -> dict[str, Any]:
        """Load sealed historical-test data for a case.

        Reads ``timeseries.csv``, ``meta.json``, and ``interventions.json``
        from the ground-truth directory for *case_id*.

        Args:
            case_id: Case identifier (directory name under ground truth).

        Returns:
            Dict with keys: ``case_id``, ``meta``, ``dates``, ``P``,
            ``interventions``, ``n_timesteps``, ``n_agents``,
            ``cultural_profile``, ``scenario_type``.

        Raises:
            FileNotFoundError: If the case directory or required files
                are missing.
        """
        case_dir = self.ground_truth_dir / case_id
        if not case_dir.is_dir():
            raise FileNotFoundError(f"Ground-truth case not found: {case_dir}")

        ts_path = case_dir / "timeseries.csv"
        if not ts_path.exists():
            raise FileNotFoundError(f"timeseries.csv missing in {case_dir}")

        # Load timeseries
        import csv

        with open(ts_path, newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            rows = list(reader)

        dates = [r["date"] for r in rows]
        P = np.array([float(r["P"]) for r in rows], dtype=np.float64)

        # Load metadata
        meta: dict[str, Any] = {}
        meta_path = case_dir / "meta.json"
        if meta_path.exists():
            with open(meta_path, encoding="utf-8") as fh:
                meta = json.load(fh)

        target_variable = str(meta.get("target_variable", "")).strip()
        target_units = str(meta.get("target_units", "")).strip()
        observation_operator = re.sub(r"\s+", "", str(meta.get("observation_operator", "")))
        if (
            target_variable != "polarization_index"
            or target_units != "index"
            or observation_operator not in {"std(opinion)", "std(opinion)/1.0"}
        ):
            raise ValueError(
                "Legacy backtesting supports only polarization_index/index with "
                f"std(opinion); found {target_variable}/{target_units}/{observation_operator}"
            )

        # Load interventions
        interventions_path = case_dir / "interventions.csv"
        if not interventions_path.exists():
            interventions_path = case_dir / "interventions.json"
        interventions: list[dict[str, Any]] = []
        if interventions_path.exists():
            if interventions_path.suffix == ".json":
                with open(interventions_path, encoding="utf-8") as fh:
                    interventions = json.load(fh)
            else:
                with open(interventions_path, newline="", encoding="utf-8") as fh:
                    interventions = list(csv.DictReader(fh))

        # Map only recorded interventions to step indices.  Observed P and
        # scenario labels must never influence the intervention schedule.
        intervention_steps = _map_interventions_to_steps(dates, interventions)

        return {
            "case_id": case_id,
            "meta": meta,
            "dates": dates,
            "P": P,
            "interventions": interventions,
            "intervention_steps": intervention_steps,
            "n_timesteps": len(P),
            "n_agents": self.n_agents,
            "cultural_profile": meta.get("cultural_profile", "mixed"),
            "scenario_type": meta.get("scenario_type", "unknown"),
            "attractor_position": meta.get("attractor_position", 0.7),
        }

    # ── Pre-registration ────────────────────────────────────────────────────

    def pre_register(self, case_id: str, seed: int | None = None) -> dict[str, Any]:
        """Verify an existing sealed pre-registration; never create one.

        This is the fail-closed validation entry point.  A missing record is an
        error, not a request to register the test after outcomes are available.
        Use :meth:`create_preregistration` as an explicit, separate sealing
        operation before evaluation.  Existing records are never overwritten;
        their content hash and every registered field must still match.

        Args:
            case_id: Case to verify.

        Returns:
            The sealed pre-registration dict.

        Raises:
            FileNotFoundError: If no sealed record exists.
            ValueError: If the record is invalid, tampered with, or does not
                match the current data, parameters, thresholds, or seed.
        """
        prereg_path = self.preregistration_dir / f"prereg_{case_id}.yaml"
        if not prereg_path.is_file():
            raise FileNotFoundError(
                f"Sealed pre-registration not found: {prereg_path}. "
                "Call create_preregistration explicitly before evaluation."
            )

        with open(prereg_path, encoding="utf-8") as fh:
            existing = yaml.safe_load(fh)
        if not isinstance(existing, dict) or not _verify_prereg_record(existing, self.key_file):
            raise ValueError(f"Invalid or tampered pre-registration: {prereg_path}")

        event = self.load_event(case_id)
        effective_seed = self.seed if seed is None else seed
        dataset_sha256, file_count = self._case_dataset_hash(case_id)
        record = self._build_prereg_record(
            event,
            case_id,
            effective_seed,
            dataset_sha256,
            file_count,
            registered_at=existing.get("registered_at"),
        )
        if existing != record:
            raise ValueError(f"Pre-registration content changed: {prereg_path}")

        self._registered[case_id] = existing
        return existing

    def create_preregistration(self, case_id: str, seed: int | None = None) -> dict[str, Any]:
        """Explicitly seal a new preregistration before any evaluation.

        This method is intentionally separate from :meth:`pre_register` so a
        validation run cannot silently register itself.  It refuses to
        overwrite an existing file and writes no provenance registry.

        Args:
            case_id: Case to seal.
            seed: Seed to bind into the record.

        Returns:
            The newly sealed pre-registration dict.
        """
        prereg_path = self.preregistration_dir / f"prereg_{case_id}.yaml"
        if prereg_path.exists():
            return self.pre_register(case_id, seed=seed)

        event = self.load_event(case_id)
        effective_seed = self.seed if seed is None else seed
        dataset_sha256, file_count = self._case_dataset_hash(case_id)
        record = self._build_prereg_record(
            event,
            case_id,
            effective_seed,
            dataset_sha256,
            file_count,
        )
        prereg_path.parent.mkdir(parents=True, exist_ok=True)
        serialized = yaml.safe_dump(record, default_flow_style=False, sort_keys=True)
        with open(prereg_path, "x", encoding="utf-8") as fh:
            fh.write(serialized)

        self._registered[case_id] = record
        return record

    def _case_dataset_hash(self, case_id: str) -> tuple[str, int]:
        """Return the sealed case hash and file count without registering it."""
        case_dir = self.ground_truth_dir / case_id
        if case_dir.is_file():
            return hash_file(case_dir), 1
        return hash_directory(case_dir), int(getattr(hash_directory, "_last_count", 0))

    def _ensemble_design(self) -> dict[str, Any]:
        """Describe the preregistered posterior-predictive ensemble design."""
        if self.posterior_samples is None:
            parameter_std = {
                name: self.ensemble_parameter_spread
                * (PHYSICS_RANGES[name][1] - PHYSICS_RANGES[name][0])
                for name in PARAM_NAMES
            }
            return {
                "parameter_sampling": "gaussian_around_calibrated",
                "parameter_std": parameter_std,
                "parameter_bounds": {name: list(PHYSICS_RANGES[name]) for name in PARAM_NAMES},
                "posterior_samples_sha256": None,
            }
        return {
            "parameter_sampling": "empirical_posterior_resampling",
            "parameter_std": None,
            "parameter_bounds": {name: list(PHYSICS_RANGES[name]) for name in PARAM_NAMES},
            "posterior_samples_sha256": hashlib.sha256(
                _canonical_json_bytes(self.posterior_samples.tolist())
            ).hexdigest(),
        }

    def _build_prereg_record(
        self,
        event: dict[str, Any],
        case_id: str,
        effective_seed: int,
        dataset_sha256: str,
        file_count: int,
        *,
        registered_at: str | None = None,
    ) -> dict[str, Any]:
        """Build the canonical record used for both sealing and verification."""
        record: dict[str, Any] = {
            "case_id": case_id,
            "registered_at": registered_at or datetime.now(UTC).isoformat(),
            "version": "1.0.0",
            "scenario_type": event["scenario_type"],
            "cultural_profile": event["cultural_profile"],
            "n_timesteps": event["n_timesteps"],
            "n_agents": event["n_agents"],
            "ensemble_size": self.ensemble_size,
            "seed": effective_seed,
            "hypothesis": (
                "The calibrated MASSIVE physics parameters (σ, ε, λ) will "
                "produce a polarization trajectory that matches the "
                "observed historical data within pre-registered thresholds."
            ),
            "hypothesis_null": (
                "Simulated trajectory deviates from observed data beyond "
                "threshold levels (model misspecification)."
            ),
            "metrics": [
                {
                    "name": "wasserstein",
                    "description": (
                        "Wasserstein-1 on genuine distributions when supplied; "
                        "otherwise on the aggregate trajectory"
                    ),
                    "threshold": "≤ {}".format(self.thresholds["wasserstein_max"]),
                    "direction": "lower_is_better",
                },
                {
                    "name": "kl_divergence",
                    "description": "Symmetric KL divergence (J-divergence)",
                    "threshold": "≤ {}".format(self.thresholds["kl_div_max"]),
                    "direction": "lower_is_better",
                },
                {
                    "name": "dtw_rmse",
                    "description": "Dynamic Time Warping RMSE",
                    "threshold": "≤ {}".format(self.thresholds["dtw_rmse_max"]),
                    "direction": "lower_is_better",
                },
                {
                    "name": "direction_error",
                    "description": "Fraction of direction-misprediction steps",
                    "threshold": "≤ {}".format(self.thresholds["direction_error_max"]),
                    "direction": "lower_is_better",
                },
                {
                    "name": "coverage_90ci",
                    "description": "Fraction of observed values in 90% CI",
                    "threshold": "≥ {}".format(self.thresholds["coverage_min"]),
                    "direction": "higher_is_better",
                },
            ],
            "thresholds": dict(self.thresholds),
            "calibrated_params": self.params.to_dict(),
            "ensemble_design": {
                **self._ensemble_design(),
                "initialization": "additive latent-shape perturbation with exact day-0 std",
                "initial_shape_noise": self.initial_shape_noise,
                "attractor_position": "fixed from recorded case metadata",
                "reference": (
                    "calibrated point-parameter trajectory scored separately "
                    "with the ensemble posterior-predictive intervals"
                ),
            },
            "data_integrity": {
                "case_id": case_id,
                "path": str(self.ground_truth_dir / case_id),
                "sha256": dataset_sha256,
                "file_count": file_count,
            },
            "dataset_sha256": dataset_sha256,
            "gates": {
                "G1": "Pre-registration sealed before simulation",
                "G2": "Simulation and every ensemble member preserve exact day-0 polarization",
                "G3": "All ensemble metrics below thresholds",
                "G4": "90% CI coverage ≥ coverage_min",
            },
            "seal": {
                "algorithm": "HMAC-SHA256",
                "status": "sealed",
                "authenticated": True,
            },
        }
        record["content_sha256"] = _prereg_content_hash(record)
        record["seal"]["content_sha256"] = record["content_sha256"]
        return sign_artifact(record, key_file=self.key_file)

    @staticmethod
    def _preserve_registration_time(prereg_path: Path, record: dict[str, Any]) -> str:
        """Return the original ``registered_at`` when the registration is unchanged.

        The timestamp only advances when the registered *content* changes, which
        is the only case where a new pre-registration genuinely exists.

        Args:
            prereg_path: Path of the existing pre-registration file.
            record: The record about to be written (``registered_at`` ignored).

        Returns:
            The timestamp to persist.
        """
        new_ts = str(record.get("registered_at", ""))
        if not prereg_path.exists():
            return new_ts
        try:
            with open(prereg_path, encoding="utf-8") as fh:
                existing = yaml.safe_load(fh) or {}
        except (OSError, yaml.YAMLError):
            return new_ts
        if not isinstance(existing, dict):
            return new_ts

        existing_ts = existing.pop("registered_at", None)
        candidate = {k: v for k, v in record.items() if k != "registered_at"}
        if existing_ts and existing == candidate:
            return str(existing_ts)
        return new_ts

    # ── Backtest execution ─────────────────────────────────────────────────

    def _prepare_day0_inputs(self, event: dict[str, Any], seed: int) -> dict[str, Any]:
        """Construct every simulation input from day-0 or recorded metadata."""
        observed = np.asarray(event["P"], dtype=np.float64).ravel()
        if observed.size == 0:
            raise ValueError("Cannot run a backtest with an empty observed trajectory")
        p0 = float(observed[0])
        if not np.isfinite(p0):
            raise ValueError("Day-0 polarization must be finite")

        attractor_position = float(event["meta"].get("attractor_position", 0.7))
        intervention_steps = _map_interventions_to_steps(event["dates"], event["interventions"])

        rng_init = np.random.default_rng(seed)
        initial_opinions = _opinions_with_exact_polarization(
            p_to_opinions(p0, self.n_agents, rng_init), p0
        )

        return {
            "p0": p0,
            "n_steps": len(observed) - 1,
            "attractor_position": attractor_position,
            "intervention_steps": intervention_steps,
            "initial_opinions": initial_opinions,
        }

    def _verify_day0_inputs(self, event: dict[str, Any], inputs: dict[str, Any], seed: int) -> bool:
        """Check that future P perturbations cannot change simulation inputs."""
        perturbed = dict(event)
        observed = np.asarray(event["P"], dtype=np.float64).ravel().copy()
        if observed.size > 1:
            observed[1:] = np.nan
        perturbed["P"] = observed
        rebuilt = self._prepare_day0_inputs(perturbed, seed)
        return bool(
            inputs["p0"] == rebuilt["p0"]
            and inputs["n_steps"] == rebuilt["n_steps"]
            and inputs["attractor_position"] == rebuilt["attractor_position"]
            and inputs["intervention_steps"] == rebuilt["intervention_steps"]
            and np.array_equal(inputs["initial_opinions"], rebuilt["initial_opinions"])
        )

    def _sample_ensemble_parameters(self, seed: int) -> np.ndarray:
        """Draw member parameters from the posterior or calibrated kernel.

        With explicit posterior draws, members are empirical resamples.  With
        only a calibrated point estimate, independent Gaussian draws use 10%
        of each empirical prior range as their standard deviation and are
        clipped to the same admissible bounds.  No fixed uniform sigma or
        lambda interval is used.
        """
        rng = np.random.default_rng(seed)
        if self.posterior_samples is not None:
            indices = rng.integers(0, len(self.posterior_samples), size=self.ensemble_size)
            return self.posterior_samples[indices].copy()

        center = np.array([getattr(self.params, name) for name in PARAM_NAMES], dtype=np.float64)
        widths = np.array(
            [PHYSICS_RANGES[name][1] - PHYSICS_RANGES[name][0] for name in PARAM_NAMES],
            dtype=np.float64,
        )
        samples = rng.normal(
            center, self.ensemble_parameter_spread * widths, (self.ensemble_size, 3)
        )
        for index, name in enumerate(PARAM_NAMES):
            lo, hi = PHYSICS_RANGES[name]
            samples[:, index] = np.clip(samples[:, index], lo, hi)
        return samples

    def _prepare_member_initial_opinions(
        self, base_opinions: np.ndarray, p0: float, member_seed: int
    ) -> np.ndarray:
        """Perturb latent shape with a member seed while preserving exact P0."""
        rng = np.random.default_rng(member_seed)
        perturbed = np.asarray(base_opinions, dtype=np.float64) + rng.normal(
            0.0, self.initial_shape_noise, self.n_agents
        )
        return _opinions_with_exact_polarization(perturbed, p0)

    @staticmethod
    def _member_preserves_day0(opinions: np.ndarray, p0: float) -> bool:
        """Check bounds, finiteness, and exact day-0 polarization for a member."""
        array = np.asarray(opinions, dtype=np.float64)
        return bool(
            array.ndim == 1
            and array.size > 0
            and np.all(np.isfinite(array))
            and np.all(np.abs(array) <= 1.0 + _DAY0_ATOL)
            and np.isclose(float(np.std(array)), p0, rtol=0.0, atol=_DAY0_ATOL)
        )

    def run_backtest(self, case_id: str, seed: int | None = None) -> BacktestResult:
        """Run a blind backtest for a sealed historical case.

        The simulation is initialized from P[0] only.  Future observations are
        used solely for scoring, never for the attractor, initialization, or
        intervention schedule.  The returned trajectory is the same ensemble
        mean trajectory used by the trajectory metrics.

        The scored ensemble is posterior predictive: member parameters are
        empirical posterior resamples when ``posterior_samples`` is supplied,
        otherwise independent Gaussian draws centred on the calibrated values
        with standard deviations equal to 10% of each empirical prior range.
        Every member starts from a differently seeded latent-shape perturbation
        whose standard deviation is restored to exactly P[0].  A separate
        calibrated point-parameter reference is scored with the same ensemble
        intervals and retained alongside the ensemble metrics.  G3/G4 continue
        to describe the scored ensemble, not the reference.

        Args:
            case_id: Case identifier.
            seed: Random seed (defaults to ``self.seed``).

        Returns:
            :class:`BacktestResult` with trajectories, intervals, metrics,
            and gate status.

        Raises:
            ValueError: If the preregistration is invalid or changed, or if
                strict day-0 verification fails.
        """

        import time

        seed = seed if seed is not None else self.seed
        start = time.time()

        # Load sealed data and verify the immutable preregistration (G1).
        event = self.load_event(case_id)
        record = self.pre_register(case_id, seed=seed)
        prereg_path = self.preregistration_dir / f"prereg_{case_id}.yaml"
        with open(prereg_path, encoding="utf-8") as fh:
            sealed_record = yaml.safe_load(fh)
        gate_g1 = bool(
            sealed_record == record and _verify_prereg_record(sealed_record, self.key_file)
        )
        if not gate_g1:
            raise ValueError(f"Pre-registration verification failed: {prereg_path}")

        # Build and audit day-0 inputs before any simulation runs (G2).
        day0_inputs = self._prepare_day0_inputs(event, seed)
        gate_g2 = self._verify_day0_inputs(event, day0_inputs, seed)
        gate_g2 = gate_g2 and self._member_preserves_day0(
            day0_inputs["initial_opinions"], day0_inputs["p0"]
        )

        p0 = day0_inputs["p0"]
        n_steps = day0_inputs["n_steps"]
        a_well = day0_inputs["attractor_position"]
        intervention_steps = day0_inputs["intervention_steps"]
        initial_opinions = day0_inputs["initial_opinions"]

        # Sample all member parameters and latent initial states before any
        # simulation.  G2 verifies each member, not only the reference state.
        ensemble_parameters = self._sample_ensemble_parameters(seed + 20_000)
        member_initial_opinions = [
            self._prepare_member_initial_opinions(initial_opinions, p0, seed + 10_000 + i)
            for i in range(self.ensemble_size)
        ]
        member_initial_polarization = np.array(
            [float(np.std(opinions)) for opinions in member_initial_opinions],
            dtype=np.float64,
        )
        member_day0_ok = [
            self._member_preserves_day0(opinions, p0) for opinions in member_initial_opinions
        ]
        gate_g2 = gate_g2 and all(member_day0_ok)
        if self.strict_day0 and not gate_g2:
            raise ValueError("Day-0 input verification failed")

        # The calibrated point-parameter reference is scored separately below.
        # Its genuine final opinion sample is never mixed with scalar ensemble
        # P values and is used for distribution metrics only when the event
        # supplies a genuine observed distribution.
        ref_trajectory, ref_dist = simulate_opinion_dynamics(
            sigma=float(self.params.sigma),
            epsilon=float(self.params.epsilon),
            lambda_social=float(self.params.lambda_social),
            n_agents=self.n_agents,
            n_steps=n_steps,
            initial_opinions=initial_opinions,
            seed=seed,
            eta=0.1,
            interventions=intervention_steps,
            attractor_position=a_well,
        )

        # Posterior-predictive ensemble for the scored trajectory and 90% CI.
        ensemble_trajectories = np.empty((self.ensemble_size, n_steps + 1))
        for i, (params_i, init_i) in enumerate(
            zip(ensemble_parameters, member_initial_opinions, strict=True)
        ):
            traj, _ = simulate_opinion_dynamics(
                sigma=float(params_i[0]),
                epsilon=float(params_i[1]),
                lambda_social=float(params_i[2]),
                n_agents=self.n_agents,
                n_steps=n_steps,
                initial_opinions=init_i,
                seed=seed + i * 1000 + 1,
                eta=0.1,
                interventions=intervention_steps,
                attractor_position=a_well,
            )
            ensemble_trajectories[i] = traj

        mean_trajectory = ensemble_trajectories.mean(axis=0)
        ci_lower = np.percentile(ensemble_trajectories, 5, axis=0)
        ci_upper = np.percentile(ensemble_trajectories, 95, axis=0)
        prediction_intervals = np.column_stack([ci_lower, ci_upper])

        # Scalar P observations do not identify an opinion distribution.
        # Keep distribution metrics trajectory-based unless the event
        # explicitly supplies a genuine observed distribution.
        observed_distribution = np.asarray(
            event.get("observed_distribution", []), dtype=np.float64
        ).ravel()
        simulated_for_metrics: dict[str, Any] = {
            "trajectory": mean_trajectory,
            "intervals": prediction_intervals,
        }
        reference_for_metrics: dict[str, Any] = {
            "trajectory": ref_trajectory,
            "intervals": prediction_intervals,
        }
        observed_for_metrics: dict[str, Any] = {"trajectory": event["P"]}
        if observed_distribution.size > 0:
            simulated_for_metrics["distribution"] = ref_dist
            reference_for_metrics["distribution"] = ref_dist
            observed_for_metrics["distribution"] = observed_distribution

        metrics = self.evaluate(simulated_for_metrics, observed_for_metrics)
        reference_metrics = self.evaluate(reference_for_metrics, observed_for_metrics)
        elapsed = time.time() - start

        gates = {
            "G1": gate_g1,
            "G2": gate_g2,
            "G3": metrics.process_passed,
            "G4": metrics.coverage_passed,
        }

        return BacktestResult(
            case_id=case_id,
            seed=seed,
            simulated_trajectory=mean_trajectory,
            observed_trajectory=event["P"],
            simulated_distribution=ref_dist,
            observed_distribution=observed_distribution,
            prediction_intervals=prediction_intervals,
            metrics=metrics,
            gates=gates,
            prereg_path=str(prereg_path),
            elapsed_seconds=elapsed,
            reference_trajectory=ref_trajectory,
            reference_metrics=reference_metrics,
            ensemble_parameters=ensemble_parameters,
            member_initial_polarization=member_initial_polarization,
        )

    # ── Evaluation ──────────────────────────────────────────────────────────

    def evaluate(
        self,
        simulated: dict[str, Any] | np.ndarray,
        observed: dict[str, Any] | np.ndarray,
    ) -> BacktestMetrics:
        """Compute all backtest metrics for a single event.

        Wasserstein-1 and KL use supplied distributions only when both sides
        contain non-empty samples.  Otherwise they are computed on the
        aggregate trajectories; this fallback is a trajectory-scale
        comparison, not evidence about the latent opinion distribution.

        Args:
            simulated: Dict with ``trajectory``, optional ``distribution``,
                and optional ``intervals`` keys, or a plain trajectory array.
            observed: Dict with ``trajectory`` and optional genuine
                ``distribution`` keys, or a plain trajectory array.

        Returns:
            :class:`BacktestMetrics` with all metric values and pass/fail
            status.  Undefined metrics are NaN and cannot pass the gates.
        """

        if isinstance(simulated, dict):
            sim_traj = np.asarray(simulated["trajectory"], dtype=np.float64).ravel()
            sim_dist = (
                np.asarray(simulated.get("distribution"), dtype=np.float64).ravel()
                if simulated.get("distribution") is not None
                else None
            )
            sim_intervals = simulated.get("intervals")
        else:
            sim_traj = np.asarray(simulated, dtype=np.float64).ravel()
            sim_dist = None
            sim_intervals = None

        if isinstance(observed, dict):
            obs_traj = np.asarray(observed["trajectory"], dtype=np.float64).ravel()
            obs_dist = (
                np.asarray(observed.get("distribution"), dtype=np.float64).ravel()
                if observed.get("distribution") is not None
                else None
            )
        else:
            obs_traj = np.asarray(observed, dtype=np.float64).ravel()
            obs_dist = None

        thresholds = self.thresholds
        has_trajectories = sim_traj.size > 0 and obs_traj.size > 0

        if (
            sim_dist is not None
            and obs_dist is not None
            and sim_dist.size > 0
            and obs_dist.size > 0
        ):
            w = wasserstein_distance_1d(sim_dist, obs_dist)
            kl = kl_divergence(sim_dist, obs_dist)
        elif has_trajectories:
            resampled_sim = _resample_trajectory(sim_traj, len(obs_traj))
            w = wasserstein_distance_1d(resampled_sim, obs_traj)
            kl = kl_divergence(resampled_sim, obs_traj)
        else:
            w = float("nan")
            kl = float("nan")

        dtw = dtw_rmse(sim_traj, obs_traj) if has_trajectories else float("nan")
        de = direction_error(sim_traj, obs_traj) if has_trajectories else float("nan")
        cov = coverage_90ci(sim_intervals, obs_traj) if sim_intervals is not None else 0.0

        process_passed = bool(
            w <= thresholds["wasserstein_max"]
            and kl <= thresholds["kl_div_max"]
            and dtw <= thresholds["dtw_rmse_max"]
            and de <= thresholds["direction_error_max"]
        )
        coverage_passed = bool(cov >= thresholds["coverage_min"])
        passed = process_passed and coverage_passed

        return BacktestMetrics(
            wasserstein=w,
            kl_divergence=kl,
            dtw_rmse=dtw,
            direction_error=de,
            coverage_90ci=cov,
            passed_all=passed,
            thresholds=dict(thresholds),
            process_passed=process_passed,
            coverage_passed=coverage_passed,
        )

    # ── Batch backtest ────────────────────────────────────────────────────

    def run_all_backtests(
        self,
        case_ids: list[str] | None = None,
        seed: int = 42,
    ) -> list[BacktestResult]:
        """Run backtests for multiple cases.

        Args:
            case_ids: List of case IDs.  If ``None``, auto-discovers all
                cases in the ground-truth directory.
            seed: Random seed.

        Returns:
            List of :class:`BacktestResult` objects.
        """

        if case_ids is None:
            case_ids = _discover_cases(self.ground_truth_dir)

        results = []
        for cid in case_ids:
            try:
                result = self.run_backtest(cid, seed=seed)
                results.append(result)
            except FileNotFoundError:
                pass
        return results


# ── Internal helpers ──────────────────────────────────────────────────────


def _metrics_to_dict(metrics: BacktestMetrics) -> dict[str, Any]:
    """Return the stable JSON-facing metric payload."""
    return {
        "wasserstein": metrics.wasserstein,
        "kl_divergence": metrics.kl_divergence,
        "dtw_rmse": metrics.dtw_rmse,
        "direction_error": metrics.direction_error,
        "coverage_90ci": metrics.coverage_90ci,
        "passed_all": metrics.passed_all,
        "process_passed": metrics.process_passed,
        "coverage_passed": metrics.coverage_passed,
    }


def _opinions_with_exact_polarization(opinions: np.ndarray, p0: float) -> np.ndarray:
    """Project a latent opinion shape onto exact std ``p0`` within [-1, 1].

    A single multiply-and-clip pass does not preserve the requested standard
    deviation when clipping is active.  Centering followed by a monotone scalar
    solve gives a zero-mean, bounded state whose population standard deviation
    matches day 0 to floating-point precision.  Infeasible targets fail closed.
    """
    values = np.asarray(opinions, dtype=np.float64).ravel()
    p0 = float(p0)
    if values.size == 0 or not np.all(np.isfinite(values)):
        raise ValueError("Initial opinions must be non-empty and finite")
    if not np.isfinite(p0) or p0 < 0.0 or p0 > 1.0:
        raise ValueError("Day-0 polarization must be finite and in [0, 1]")
    if p0 == 0.0:
        return np.zeros_like(values)

    centered = values - float(np.mean(values))
    if float(np.std(centered)) <= np.finfo(np.float64).eps:
        raise ValueError("Cannot perturb a degenerate latent opinion shape")

    saturated = np.sign(centered)
    max_polarization = float(np.std(saturated))
    if p0 > max_polarization + _DAY0_ATOL:
        raise ValueError(f"Day-0 polarization {p0} is infeasible for {values.size} bounded agents")
    target = min(p0, max_polarization)

    def residual(scale: float) -> float:
        return float(np.std(np.clip(centered * scale, -1.0, 1.0))) - target

    upper = 1.0
    while residual(upper) < 0.0:
        upper *= 2.0
        if upper > 1e12:
            raise ValueError("Could not restore exact day-0 polarization")
    scale = brentq(residual, 0.0, upper, xtol=1e-14, rtol=1e-14)
    result = np.clip(centered * scale, -1.0, 1.0)
    if not np.isclose(float(np.std(result)), p0, rtol=0.0, atol=_DAY0_ATOL):
        raise ValueError("Failed to restore exact day-0 polarization")
    return result


def _canonical_json_bytes(value: Any) -> bytes:
    """Return a deterministic JSON representation for content hashing."""
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _prereg_content_hash(record: dict[str, Any]) -> str:
    """Hash the canonical preregistration payload, excluding the hash itself."""
    payload = dict(record)
    payload.pop("content_sha256", None)
    payload.pop("artifact_sha256", None)
    payload.pop("artifact_hmac_sha256", None)
    seal = dict(payload.get("seal", {}))
    seal.pop("content_sha256", None)
    payload["seal"] = seal
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def _verify_prereg_record(record: dict[str, Any], key_file: Path | str | None = None) -> bool:
    """Verify content hashes and the external-key HMAC authentication."""
    expected = record.get("content_sha256")
    seal = record.get("seal")
    if not isinstance(expected, str) or not isinstance(seal, dict):
        return False
    if (
        seal.get("algorithm") != "HMAC-SHA256"
        or seal.get("status") != "sealed"
        or seal.get("authenticated") is not True
    ):
        return False
    if seal.get("content_sha256") != expected:
        return False
    return expected == _prereg_content_hash(record) and verify_artifact(record, key_file=key_file)


def _default_thresholds() -> dict[str, float]:
    """Return the default backtest thresholds."""
    return {
        "wasserstein_max": 0.15,
        "kl_div_max": 0.3,
        "dtw_rmse_max": 0.1,
        "direction_error_max": 0.1,
        "coverage_min": 0.85,
    }


def _load_yaml(path: Path) -> dict[str, Any]:
    """Load a YAML file and return its contents as a dict."""
    import yaml

    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _resample_trajectory(a: np.ndarray, n: int) -> np.ndarray:
    """Linearly resample a 1-D array to length *n*."""
    a = np.asarray(a, dtype=np.float64).ravel()
    if n <= 0 or a.size == 0:
        return np.empty(0, dtype=np.float64)
    if len(a) == n:
        return a
    if len(a) == 1:
        return np.full(n, float(a[0]), dtype=np.float64)
    from scipy.interpolate import interp1d

    x_old = np.arange(len(a))
    x_new = np.linspace(0, len(a) - 1, n)
    f = interp1d(x_old, a, kind="linear", bounds_error=False, fill_value="extrapolate")
    result = f(x_new)
    return np.clip(result, 0.0, 1.0)


def _map_interventions_to_steps(
    dates: list[str],
    interventions: list[dict[str, Any]],
    scenario_type: str = "polarization_spike",
    observed_p: np.ndarray | None = None,
) -> list[tuple[int, dict]]:
    """Map recorded intervention dates to simulation steps.

    ``scenario_type`` and ``observed_p`` remain in the signature for
    compatibility but are deliberately ignored.  No synthetic interventions
    are generated: an empty record list always produces an empty schedule.

    Args:
        dates: List of date strings from the timeseries.
        interventions: Recorded intervention dicts.  A ``date`` matching a
            timeseries date is preferred; explicit ``step`` or
            ``step_index`` values are also accepted.
        scenario_type: Retained for compatibility; ignored.
        observed_p: Retained for compatibility; ignored.

    Returns:
        List of ``(step_index, forcing_dict)`` tuples in chronological order.
    """
    date_to_step = {str(date): i for i, date in enumerate(dates)}
    intervention_steps: list[tuple[int, dict]] = []

    for intervention in interventions:
        if not isinstance(intervention, dict):
            continue

        step: int | None = None
        intervention_date = intervention.get("date")
        if intervention_date is not None and str(intervention_date) in date_to_step:
            step = date_to_step[str(intervention_date)]
        else:
            for key in ("step", "step_index"):
                if key in intervention:
                    try:
                        step = int(intervention[key])
                    except (TypeError, ValueError):
                        step = None
                    break

        if step is None or step < 0 or step >= len(dates):
            continue

        label = str(intervention.get("label", ""))
        label_lower = label.lower()
        direction = 1.0
        if "remain" in label_lower or "democrat" in label_lower or "liberal" in label_lower:
            direction = -1.0
        elif "impeachment" in label_lower or "court" in label_lower or "protest" in label_lower:
            direction = -0.5

        if intervention.get("direction") is not None:
            with contextlib.suppress(TypeError, ValueError):
                direction = float(intervention["direction"])
        try:
            strength = float(intervention.get("strength", 0.15))
        except (TypeError, ValueError):
            strength = 0.15
        try:
            duration = int(intervention.get("duration", 3))
        except (TypeError, ValueError):
            duration = 3

        intervention_steps.append(
            (
                step,
                {
                    "direction": direction,
                    "strength": strength,
                    "duration": duration,
                    "label": label,
                },
            )
        )

    return sorted(intervention_steps, key=lambda item: item[0])


def _discover_cases(root: Path) -> list[str]:
    """Return sorted list of case directory names under *root*."""
    if not root.is_dir():
        return []
    return sorted(d.name for d in root.iterdir() if d.is_dir() and (d / "timeseries.csv").exists())


__all__ = [
    "wasserstein_distance_1d",
    "kl_divergence",
    "dtw_rmse",
    "direction_error",
    "coverage_90ci",
    "BacktestMetrics",
    "BacktestResult",
    "Backtester",
]

#!/usr/bin/env python3
"""G4: Run historical backtests on ≥3 cases with pre-registration.

Executes blind backtests from day-0 conditions only, comparing against
sealed historical data. Writes results to reports/backtest_results.json.

Usage:
    # Explicit sealing step; no simulation or scoring runs here.
    python scripts/run_backtests.py --seal-only
    # Evaluation refuses to run if any sealed record is missing or changed.
    python scripts/run_backtests.py                    # all 6 supported cases
    python scripts/run_backtests.py --cases 3          # quick test (3 cases)
    python scripts/run_backtests.py --cases brazil_election_2022,chile_estallido_2019,us_election_2020
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from massive.core.backtesting import Backtester  # noqa: E402

OUTPUT = ROOT / "reports" / "backtest_results.json"
BASELINE_REPORT = ROOT / "reports" / "baselines_12cases.json"
PREREGISTRATION_DIR = ROOT / "reports" / "validation" / "prereg"
DEFAULT_CASES = [
    "brazil_election_2022",  # polarization_index, std(opinion)
    "chile_estallido_2019",  # polarization_index, std(opinion)
    "colombia_paro_2021",  # polarization_index, std(opinion)
    "germany_pegida_2014",  # polarization_index, std(opinion)
    "hong_kong_protests_2019",  # polarization_index, std(opinion)
    "us_election_2020",  # polarization_index, std(opinion)
]


def _load_baseline_mae(path: Path) -> float | None:
    """Read the measured overall baseline MAE when a report is available."""
    if not path.is_file():
        return None
    with open(path, encoding="utf-8") as fh:
        report = json.load(fh)
    value = report.get("best_overall_mae")
    return float(value) if value is not None else None


def _strict_jsonable(
    value: Any, path: str = "$", conversions: list[dict[str, Any]] | None = None
) -> Any:
    """Convert NumPy values and non-finite floats to strict JSON values."""
    if conversions is None:
        conversions = []
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, (float, np.floating)):
        number = float(value)
        if math.isfinite(number):
            return number
        original = "NaN" if math.isnan(number) else ("Infinity" if number > 0 else "-Infinity")
        conversions.append(
            {
                "path": path,
                "original": original,
                "replacement": None,
                "reason": "non-finite float is not valid strict JSON",
            }
        )
        return None
    if isinstance(value, np.generic):
        return _strict_jsonable(value.item(), path, conversions)
    if isinstance(value, np.ndarray):
        return [
            _strict_jsonable(item, f"{path}[{index}]", conversions)
            for index, item in enumerate(value.tolist())
        ]
    if isinstance(value, Mapping):
        return {
            str(key): _strict_jsonable(item, f"{path}.{key}", conversions)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _strict_jsonable(item, f"{path}[{index}]", conversions)
            for index, item in enumerate(value)
        ]
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _metrics_payload(metrics: Any) -> dict[str, Any]:
    """Build the stable metric block used by the report."""
    return {
        "wasserstein": round(float(metrics.wasserstein), 6),
        "kl_divergence": round(float(metrics.kl_divergence), 6),
        "dtw_rmse": round(float(metrics.dtw_rmse), 6),
        "direction_error": round(float(metrics.direction_error), 6),
        "coverage_90ci": round(float(metrics.coverage_90ci), 6),
        "passed_all": bool(metrics.passed_all),
        "process_passed": bool(metrics.process_passed),
        "coverage_passed": bool(metrics.coverage_passed),
    }


def _optional_array(values: Any) -> list[Any] | None:
    """Serialise an optional audit array without inventing missing evidence."""
    return None if values is None else np.asarray(values).tolist()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cases",
        type=str,
        default="",
        help="comma-separated case IDs (default: 4 representative cases)",
    )
    parser.add_argument("--n-agents", type=int, default=80)
    parser.add_argument("--ensemble", type=int, default=20)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=str, default=str(OUTPUT))
    parser.add_argument("--baseline-report", type=str, default=str(BASELINE_REPORT))
    parser.add_argument(
        "--preregistration-dir",
        type=str,
        default=str(PREREGISTRATION_DIR),
        help="directory containing sealed preregistration YAML records",
    )
    parser.add_argument(
        "--key-file",
        type=str,
        default=None,
        help="external HMAC key file (defaults to MASSIVE_PREREG_KEY_FILE or user config)",
    )
    parser.add_argument(
        "--seal-only",
        action="store_true",
        help="explicitly seal missing preregistrations and exit without evaluating",
    )
    args = parser.parse_args(argv)

    case_ids = [case_id.strip() for case_id in args.cases.split(",") if case_id.strip()]
    if not case_ids:
        case_ids = DEFAULT_CASES

    bt = Backtester(
        n_agents=args.n_agents,
        ensemble_size=args.ensemble,
        seed=args.seed,
        preregistration_dir=args.preregistration_dir,
        key_file=args.key_file,
    )

    if args.seal_only:
        for case_id in case_ids:
            record = bt.create_preregistration(case_id, seed=args.seed)
            print(f"Sealed preregistration: {bt.preregistration_dir / f'prereg_{case_id}.yaml'}")
            print(f"  seed={record['seed']} dataset_sha256={record['dataset_sha256']}")
        return 0

    results: list[dict] = []
    for case_id in case_ids:
        print("\n" + "=" * 60)
        print(f"Backtest: {case_id}")
        print("=" * 60)
        result = bt.run_backtest(case_id, seed=args.seed)

        summary = {
            "case_id": result.case_id,
            "seed": result.seed,
            "n_timesteps": len(result.observed_trajectory),
            "simulated_trajectory": result.simulated_trajectory.tolist(),
            "observed_trajectory": result.observed_trajectory.tolist(),
            "simulated_distribution": result.simulated_distribution.tolist(),
            "observed_distribution": result.observed_distribution.tolist(),
            "prediction_intervals": result.prediction_intervals.tolist(),
            "metrics": _metrics_payload(result.metrics),
            "reference_trajectory": _optional_array(getattr(result, "reference_trajectory", None)),
            "reference_metrics": (
                _metrics_payload(result.reference_metrics)
                if getattr(result, "reference_metrics", None) is not None
                else None
            ),
            "ensemble_parameters": _optional_array(getattr(result, "ensemble_parameters", None)),
            "member_initial_polarization": _optional_array(
                getattr(result, "member_initial_polarization", None)
            ),
            "gates": result.gates,
            "prereg_path": result.prereg_path,
            "elapsed_seconds": round(result.elapsed_seconds, 2),
        }
        results.append(summary)
        print(f"  Wasserstein:     {result.metrics.wasserstein:.4f}")
        print(f"  KL divergence:   {result.metrics.kl_divergence:.4f}")
        print(f"  DTW-RMSE:        {result.metrics.dtw_rmse:.4f}")
        print(f"  Direction error: {result.metrics.direction_error:.4f}")
        print(f"  Coverage 90%CI:  {result.metrics.coverage_90ci:.4f}")
        print(f"  Passed all:      {result.metrics.passed_all}")
        print(f"  Gates: {result.gates}")

    passed = sum(1 for result in results if result["gates"]["G3"])
    total = len(results)
    all_gates_passed = bool(results) and all(all(result["gates"].values()) for result in results)
    baseline_report = Path(args.baseline_report)
    baseline_mae = _load_baseline_mae(baseline_report)

    print("\n" + "=" * 60)
    print(f"SUMMARY: {passed}/{total} cases passed G3 (metrics within thresholds)")
    if baseline_mae is None:
        print(f"Best overall baseline MAE: unavailable (no report at {baseline_report})")
    else:
        print(f"Best overall baseline MAE (from {baseline_report}): {baseline_mae:.4f}")
    print("=" * 60)

    report = {
        "description": "Blind historical backtests from day-0 conditions only",
        "method": (
            "Backtester posterior-predictive ensemble sampled around calibrated "
            "physics parameters; calibrated reference scored separately"
        ),
        "n_cases": total,
        "n_passed_g3": passed,
        "all_gates_passed": all_gates_passed,
        "baseline_report": str(baseline_report),
        "baseline_mae": baseline_mae,
        "cases": results,
        "thresholds": bt.thresholds,
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    conversions: list[dict[str, Any]] = []
    safe_report = _strict_jsonable(report, conversions=conversions)
    safe_report["json_conversions"] = conversions
    out_path.write_text(
        json.dumps(safe_report, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    print(f"\nReport written to: {out_path}")
    return 0 if all_gates_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Select the Validation Lab protocol using outer-training data only."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from massive.core.validation_lab.data import load_cases, temporal_split  # noqa: E402
from massive.core.validation_lab.selection import (  # noqa: E402
    apply_selected_protocol,
    select_train_only_protocol,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="configs/validation_lab.yaml")
    parser.add_argument("--out", default="reports/validation_lab/phase2/selection.json")
    parser.add_argument(
        "--out-config", default="reports/validation_lab/phase2/selected_config.yaml"
    )
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = REPO_ROOT / config_path
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("config must be a mapping")
    dataset = config.get("dataset", {})
    cases = load_cases(
        REPO_ROOT / dataset["root"],
        target_variable=dataset["target_variable"],
        strict=True,
    )
    training_cases = []
    for case in cases:
        train_indices, _holdout, _split = temporal_split(
            case,
            train_fraction=float(dataset["train_fraction"]),
            min_train=int(dataset["min_train"]),
        )
        training_cases.append((case.case_id, case.values[train_indices].copy()))

    selection = select_train_only_protocol(training_cases, config, args.seed)
    selection["selected_config"] = apply_selected_protocol(config, selection)
    report_path = Path(args.out)
    config_out_path = Path(args.out_config)
    if not report_path.is_absolute():
        report_path = REPO_ROOT / report_path
    if not config_out_path.is_absolute():
        config_out_path = REPO_ROOT / config_out_path
    report_path.parent.mkdir(parents=True, exist_ok=True)
    config_out_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(selection, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    config_out_path.write_text(
        yaml.safe_dump(selection["selected_config"], sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "ok",
                "data_boundary": selection["data_boundary"],
                "report": str(report_path),
                "selected_config": str(config_out_path),
                "nested_selection": selection["nested_selection"],
                "final_selection": selection["final_selection"],
                "interval_selection": selection["interval_selection"],
                "selected_protocol": selection["selected_protocol"],
            },
            ensure_ascii=False,
            allow_nan=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Compare two MASSIVE validation-lab reports without tuning thresholds."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def _flatten_metrics(value: Any, prefix: str = "") -> dict[str, float]:
    output: dict[str, float] = {}
    if isinstance(value, Mapping):
        for key, item in value.items():
            output.update(_flatten_metrics(item, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        output[prefix] = float(value)
    return output


def _gate_status(report: Mapping[str, Any]) -> dict[str, str]:
    gates = report.get("gates", {})
    output: dict[str, str] = {}
    if isinstance(gates, Mapping):
        for name, gate in gates.items():
            if isinstance(gate, Mapping):
                output[str(name)] = str(gate.get("status", "UNKNOWN"))
            else:
                output[str(name)] = str(gate)
    return output


def compare_reports(previous: Mapping[str, Any], current: Mapping[str, Any]) -> dict[str, Any]:
    previous_metrics = _flatten_metrics(previous.get("metrics", {}))
    current_metrics = _flatten_metrics(current.get("metrics", {}))
    changes: list[dict[str, Any]] = []
    for name in sorted(set(previous_metrics) | set(current_metrics)):
        before = previous_metrics.get(name)
        after = current_metrics.get(name)
        if before is None or after is None:
            changes.append({"metric": name, "previous": before, "current": after, "delta": None})
        else:
            changes.append(
                {
                    "metric": name,
                    "previous": before,
                    "current": after,
                    "delta": after - before,
                }
            )
    previous_gates = _gate_status(previous)
    current_gates = _gate_status(current)
    gate_changes = {
        name: {"previous": previous_gates.get(name), "current": current_gates.get(name)}
        for name in sorted(set(previous_gates) | set(current_gates))
        if previous_gates.get(name) != current_gates.get(name)
    }
    return {
        "previous_status": previous.get("status"),
        "current_status": current.get("status"),
        "gate_changes": gate_changes,
        "metric_changes": changes,
        "note": "Metric deltas are descriptive; gate thresholds remain those sealed in each run.",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", required=True, type=Path)
    parser.add_argument("--current", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    previous = json.loads(args.previous.read_text(encoding="utf-8"))
    current = json.loads(args.current.read_text(encoding="utf-8"))
    comparison = compare_reports(previous, current)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(comparison, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    print(f"comparison -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Validate MASSIVE test artifacts and render a public evidence table."""

from __future__ import annotations

import argparse
import json
import math
import os
import xml.etree.ElementTree as ET
from pathlib import Path

DEFAULT_SCOPE = (
    "massive, massive_core, micro_massive, services, backend, forecast, "
    "energy_engine, massive_engine, multilayer_engine, micro_engine, simulator, api"
)


def junit_counts(path: Path) -> dict[str, int]:
    """Return reconciled counts from a pytest JUnit file."""
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    if not suites:
        raise ValueError(f"No testsuite found in {path}")

    counts = {"total": 0, "failures": 0, "errors": 0, "skipped": 0}
    attributes = {
        "total": "tests",
        "failures": "failures",
        "errors": "errors",
        "skipped": "skipped",
    }
    for suite in suites:
        for key, attribute in attributes.items():
            counts[key] += int(suite.attrib.get(attribute, "0"))

    counts["passed"] = counts["total"] - counts["failures"] - counts["errors"] - counts["skipped"]
    if counts["passed"] < 0:
        raise ValueError(f"JUnit counts do not reconcile in {path}")
    if counts["total"] == 0:
        raise ValueError(f"JUnit file contains no tests: {path}")
    return counts


def coverage_percent(json_path: Path, xml_path: Path) -> float:
    """Read coverage JSON and verify it agrees with coverage XML."""
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    percent = float(payload["totals"]["percent_covered"])
    xml_root = ET.parse(xml_path).getroot()
    lines_valid = int(xml_root.attrib["lines-valid"])
    lines_covered = int(xml_root.attrib["lines-covered"])
    branches_valid = int(xml_root.attrib["branches-valid"])
    branches_covered = int(xml_root.attrib["branches-covered"])
    xml_percent = 100.0 * (lines_covered + branches_covered) / (lines_valid + branches_valid)
    if not math.isclose(percent, xml_percent, abs_tol=0.02):
        raise ValueError(f"Coverage JSON/XML mismatch: json={percent:.4f}% xml={xml_percent:.4f}%")
    return percent


def read_duration(path: Path) -> float:
    """Read the wall-clock verification duration in seconds."""
    duration = float(path.read_text(encoding="utf-8").strip())
    if duration < 0:
        raise ValueError("Verification duration cannot be negative")
    return duration


def build_markdown(
    *,
    counts: dict[str, int],
    coverage: float,
    duration: float,
    scope: str,
    sha: str,
    run_url: str,
) -> str:
    """Render the job-summary table without inventing missing measurements."""
    lines = [
        "## MASSIVE test evidence",
        "",
        f"- SHA: `{sha or 'local'}`",
        "- Coverage floor: **30%** (unchanged)",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Tests total | {counts['total']} |",
        f"| Passed | {counts['passed']} |",
        f"| Failed | {counts['failures']} |",
        f"| Errors | {counts['errors']} |",
        f"| Skipped | {counts['skipped']} |",
        f"| Coverage | {coverage:.2f}% |",
        f"| Verification duration | {duration:.1f} s |",
        "",
        f"Coverage scope: `{scope}`.",
        "",
        "Artifacts: `junit.xml`, `coverage.xml`, `coverage.json`, `duration.txt`.",
    ]
    if run_url:
        lines.extend(["", f"Run: {run_url}"])
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junit", type=Path, required=True)
    parser.add_argument("--coverage-json", type=Path, required=True)
    parser.add_argument("--coverage-xml", type=Path, required=True)
    parser.add_argument("--duration-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scope", default=DEFAULT_SCOPE)
    parser.add_argument("--sha", default=os.environ.get("GITHUB_SHA", ""))
    parser.add_argument("--run-url", default=os.environ.get("GITHUB_RUN_URL", ""))
    args = parser.parse_args()

    if not args.run_url and os.environ.get("GITHUB_RUN_ID"):
        args.run_url = (
            f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
            f"{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/"
            f"{os.environ['GITHUB_RUN_ID']}"
        )

    markdown = build_markdown(
        counts=junit_counts(args.junit),
        coverage=coverage_percent(args.coverage_json, args.coverage_xml),
        duration=read_duration(args.duration_file),
        scope=args.scope,
        sha=args.sha,
        run_url=args.run_url,
    )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(markdown, encoding="utf-8")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write(markdown)
    print(markdown, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

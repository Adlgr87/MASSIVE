#!/usr/bin/env python3
"""Validate MASSIVE test artifacts and render a public evidence table."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path

DEFAULT_SCOPE = (
    "massive, massive_core, micro_massive, services, backend, forecast, "
    "energy_engine, massive_engine, multilayer_engine, micro_engine, simulator, api"
)
SHA_PATTERN = re.compile(r"^[0-9a-fA-F]{7,40}$")


def junit_counts(path: Path) -> dict[str, int]:
    """Return reconciled counts from a pytest JUnit file."""
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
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
            value = int(suite.attrib.get(attribute, "0"))
            if value < 0:
                raise ValueError(f"Negative JUnit {key} count in {path}")
            counts[key] += value

    testcases = list(root.iter("testcase"))
    failures = list(root.iter("failure"))
    errors = list(root.iter("error"))
    skipped = list(root.iter("skipped"))
    if counts["total"] != len(testcases):
        raise ValueError(
            f"JUnit total does not match testcases in {path}: "
            f"total={counts['total']} testcases={len(testcases)}"
        )
    if counts["failures"] != len(failures):
        raise ValueError(f"JUnit failure count does not match testcases in {path}")
    if counts["errors"] != len(errors):
        raise ValueError(f"JUnit error count does not match testcases in {path}")
    if counts["skipped"] != len(skipped):
        raise ValueError(f"JUnit skipped count does not match testcases in {path}")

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
    counts = (lines_valid, lines_covered, branches_valid, branches_covered)
    if any(value < 0 for value in counts):
        raise ValueError("Coverage counts cannot be negative")
    if lines_covered > lines_valid or branches_covered > branches_valid:
        raise ValueError("Coverage covered counts exceed valid counts")
    denominator = lines_valid + branches_valid
    if denominator == 0:
        raise ValueError("Coverage XML contains no valid lines or branches")
    xml_percent = 100.0 * (lines_covered + branches_covered) / denominator
    if not math.isfinite(percent) or not 0.0 <= percent <= 100.0:
        raise ValueError(f"Coverage percentage is invalid: {percent}")
    if not math.isclose(percent, xml_percent, abs_tol=0.02):
        raise ValueError(f"Coverage JSON/XML mismatch: json={percent:.4f}% xml={xml_percent:.4f}%")
    return percent


def read_duration(path: Path) -> float:
    """Read and validate the wall-clock verification duration in seconds."""
    duration = float(path.read_text(encoding="utf-8").strip())
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Verification duration must be a finite positive number")
    return duration


def validate_sha(value: str, label: str) -> str:
    """Validate an optional abbreviated or full Git SHA."""
    if not value:
        return ""
    if not SHA_PATTERN.fullmatch(value):
        raise ValueError(f"Invalid {label}: expected 7-40 hexadecimal characters")
    return value


def build_markdown(
    *,
    counts: dict[str, int],
    coverage: float,
    duration: float,
    scope: str,
    head_sha: str,
    merge_sha: str,
    run_url: str,
) -> str:
    """Render the job-summary table without inventing missing measurements."""
    lines = [
        "## MASSIVE test evidence",
        "",
        f"- Head SHA: `{head_sha or 'local'}`",
        f"- Merge SHA: `{merge_sha or 'local'}`",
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
    parser.add_argument("--head-sha", default=os.environ.get("GITHUB_HEAD_SHA", ""))
    parser.add_argument("--merge-sha", default=os.environ.get("GITHUB_SHA", ""))
    parser.add_argument("--sha", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--run-url", default=os.environ.get("GITHUB_RUN_URL", ""))
    args = parser.parse_args()

    merge_sha = args.merge_sha or args.sha or ""
    head_sha = args.head_sha or merge_sha
    head_sha = validate_sha(head_sha, "head SHA")
    merge_sha = validate_sha(merge_sha, "merge SHA")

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
        head_sha=head_sha,
        merge_sha=merge_sha,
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

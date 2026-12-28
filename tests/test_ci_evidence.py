"""Contract tests for CI gates and public evidence generation."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "evidence_summary", ROOT / "scripts" / "evidence_summary.py"
)
assert SPEC is not None and SPEC.loader is not None
evidence_summary = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(evidence_summary)


def _write_evidence(tmp_path: Path, *, xml_percent: float = 50.0) -> dict[str, Path]:
    junit = tmp_path / "junit.xml"
    junit.write_text(
        '<testsuites><testsuite tests="5" failures="1" errors="1" skipped="1"/></testsuites>',
        encoding="utf-8",
    )
    coverage_json = tmp_path / "coverage.json"
    coverage_json.write_text(json.dumps({"totals": {"percent_covered": 50.0}}), encoding="utf-8")
    coverage_xml = tmp_path / "coverage.xml"
    coverage_xml.write_text(
        f'<coverage line-rate="{xml_percent / 100.0}" lines-valid="100" '
        f'lines-covered="{int(xml_percent)}" branches-valid="0" branches-covered="0">'
        "<packages/></coverage>",
        encoding="utf-8",
    )
    duration = tmp_path / "duration.txt"
    duration.write_text("12.5\n", encoding="utf-8")
    return {
        "junit": junit,
        "coverage_json": coverage_json,
        "coverage_xml": coverage_xml,
        "duration": duration,
    }


def test_evidence_summary_reconciles_junit_and_coverage(tmp_path: Path) -> None:
    paths = _write_evidence(tmp_path)
    counts = evidence_summary.junit_counts(paths["junit"])
    assert counts == {"total": 5, "failures": 1, "errors": 1, "skipped": 1, "passed": 2}
    coverage = evidence_summary.coverage_percent(paths["coverage_json"], paths["coverage_xml"])
    markdown = evidence_summary.build_markdown(
        counts=counts,
        coverage=coverage,
        duration=evidence_summary.read_duration(paths["duration"]),
        scope="test-scope",
        sha="abc123",
        run_url="https://example.invalid/run/1",
    )
    assert "| Tests total | 5 |" in markdown
    assert "| Passed | 2 |" in markdown
    assert "| Coverage | 50.00% |" in markdown
    assert "| Verification duration | 12.5 s |" in markdown


def test_evidence_summary_rejects_coverage_mismatch(tmp_path: Path) -> None:
    paths = _write_evidence(tmp_path, xml_percent=49.0)
    with pytest.raises(ValueError, match="mismatch"):
        evidence_summary.coverage_percent(paths["coverage_json"], paths["coverage_xml"])


def test_pytest_workflow_publishes_evidence_and_keeps_floor() -> None:
    workflow = (ROOT / ".github/workflows/pytest.yml").read_text(encoding="utf-8")
    assert "--junitxml=artifacts/junit/junit.xml" in workflow
    assert "--cov-report=xml:artifacts/coverage/coverage.xml" in workflow
    assert "--cov-report=json:artifacts/coverage/coverage.json" in workflow
    assert "--cov-fail-under=30" in workflow
    assert workflow.count("if: always()") >= 6
    assert "needs: [core, scientific, api, full]" in workflow


def test_lint_and_publish_use_tracked_files_and_pins() -> None:
    for name in ("lint.yml", "publish.yml"):
        workflow = (ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
        assert "mypy.ini" not in workflow
        assert "git ls-files -z '*.py'" in workflow
        assert '"ruff==0.16.3"' in workflow
        assert '"black==24.10.0"' in workflow


def test_secret_scan_uses_classified_config_in_both_jobs() -> None:
    workflow = (ROOT / ".github/workflows/secret_scan.yml").read_text(encoding="utf-8")
    assert workflow.count("GITLEAKS_CONFIG: configs/gitleaks.toml") == 2
    assert "fetch-depth: 0" in workflow
    assert "if: github.event_name != 'schedule'" in workflow
    assert "if: github.event_name == 'schedule'" in workflow


def test_docker_smoke_checks_real_container_from_host() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    script = (ROOT / "scripts/docker_smoke.sh").read_text(encoding="utf-8")
    assert "COPY docker/nginx.conf" in dockerfile
    assert "COPY docker/supervisord.conf" in dockerfile
    assert "COPY --from=builder-py /wheels /wheels" not in dockerfile
    assert "RUN --mount=type=bind,from=builder-py" in dockerfile
    assert "docker run -d" in script
    assert "http://127.0.0.1:${PORT}/health" in script
    assert "http://127.0.0.1:${PORT}/version" in script

"""Contract tests for CI gates and public evidence generation."""

from __future__ import annotations

import importlib.util
import json
import tomllib
from pathlib import Path

import pytest
import yaml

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
        '<testsuites><testsuite tests="5" failures="1" errors="1" skipped="1">'
        '<testcase name="passed-1"/><testcase name="passed-2"/>'
        '<testcase name="failed"><failure/></testcase>'
        '<testcase name="errored"><error/></testcase>'
        '<testcase name="skipped"><skipped/></testcase>'
        "</testsuite></testsuites>",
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
        head_sha="abc1234",
        merge_sha="def5678",
        run_url="https://example.invalid/run/1",
    )
    assert "| Tests total | 5 |" in markdown
    assert "| Passed | 2 |" in markdown
    assert "| Coverage | 50.00% |" in markdown
    assert "| Verification duration | 12.5 s |" in markdown
    assert "- Head SHA: `abc1234`" in markdown
    assert "- Merge SHA: `def5678`" in markdown


def test_evidence_summary_rejects_coverage_mismatch(tmp_path: Path) -> None:
    paths = _write_evidence(tmp_path, xml_percent=49.0)
    with pytest.raises(ValueError, match="mismatch"):
        evidence_summary.coverage_percent(paths["coverage_json"], paths["coverage_xml"])


def test_evidence_summary_rejects_junit_counter_mismatch(tmp_path: Path) -> None:
    paths = _write_evidence(tmp_path)
    paths["junit"].write_text(
        '<testsuites><testsuite tests="6" failures="1" errors="1" skipped="1">'
        '<testcase name="passed-1"/><testcase name="passed-2"/>'
        '<testcase name="failed"><failure/></testcase>'
        '<testcase name="errored"><error/></testcase>'
        '<testcase name="skipped"><skipped/></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="total does not match testcases"):
        evidence_summary.junit_counts(paths["junit"])


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_evidence_summary_rejects_invalid_duration(tmp_path: Path, value: str) -> None:
    path = tmp_path / "duration.txt"
    path.write_text(value, encoding="utf-8")
    with pytest.raises(ValueError, match="finite positive"):
        evidence_summary.read_duration(path)


def test_evidence_summary_rejects_invalid_sha() -> None:
    with pytest.raises(ValueError, match="Invalid head SHA"):
        evidence_summary.validate_sha("not-a-sha", "head SHA")


def test_pytest_workflow_publishes_evidence_and_keeps_floor() -> None:
    workflow = (ROOT / ".github/workflows/pytest.yml").read_text(encoding="utf-8")
    assert "--junitxml=artifacts/junit/junit.xml" in workflow
    assert "--cov-report=xml:artifacts/coverage/coverage.xml" in workflow
    assert "--cov-report=json:artifacts/coverage/coverage.json" in workflow
    assert "--cov-fail-under=30" in workflow
    assert workflow.count("if: always()") >= 6
    assert "needs: [core, scientific, api, full]" in workflow
    assert "--head-sha" in workflow
    assert "--merge-sha" in workflow


def _workflow_job_run_commands(workflow: dict, job_name: str) -> list[str]:
    return [
        step["run"]
        for step in workflow["jobs"][job_name].get("steps", [])
        if isinstance(step, dict) and isinstance(step.get("run"), str)
    ]


def test_lint_and_publish_use_tracked_files_and_pins() -> None:
    workflows = {}
    for name, job_name in (("lint.yml", "lint-python"), ("publish.yml", "lint")):
        workflow = yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))
        workflows[name] = workflow
        active_yaml = yaml.safe_dump(workflow)
        assert "mypy.ini" not in active_yaml
        commands = _workflow_job_run_commands(workflow, job_name)
        assert "git ls-files -z '*.py' | xargs -0 ruff check" in commands
        assert "git ls-files -z '*.py' | xargs -0 black --check" in commands

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dev_dependencies = pyproject["project"]["optional-dependencies"]["dev"]
    assert "ruff==0.16.3" in dev_dependencies
    assert "black==24.10.0" in dev_dependencies
    assert any(
        'pyproject["project"]["optional-dependencies"]["dev"]' in command
        and '{"ruff", "black", "mypy"}' in command
        and "pip install -r /tmp/lint-pins.txt" in command
        for command in _workflow_job_run_commands(workflows["lint.yml"], "lint-python")
    )

    publish = workflows["publish.yml"]
    assert any(
        'pip install "ruff==0.16.3" "black==24.10.0"' in command
        for command in _workflow_job_run_commands(publish, "lint")
    )
    active_publish = yaml.safe_dump(publish)
    assert "github.repository_owner" not in active_publish
    assert "ghcr.io/adlgr87/massive" in active_publish


def test_secret_scan_uses_path_scoped_allowlists_and_negative_control() -> None:
    config = tomllib.loads((ROOT / "configs/gitleaks.toml").read_text(encoding="utf-8"))
    allowlists = config["allowlists"]
    assert allowlists
    assert all("stopwords" not in allowlist for allowlist in allowlists)
    assert all(allowlist.get("condition") == "AND" for allowlist in allowlists)
    assert all(allowlist.get("paths") for allowlist in allowlists)
    assert all(allowlist.get("regexes") for allowlist in allowlists)

    workflow = (ROOT / ".github/workflows/secret_scan.yml").read_text(encoding="utf-8")
    assert workflow.count("GITLEAKS_CONFIG: configs/gitleaks.toml") == 2
    assert "fetch-depth: 0" in workflow
    assert "cancel-in-progress: false" in workflow
    assert "if: github.event_name != 'schedule'" in workflow
    assert "if: github.event_name == 'schedule'" in workflow
    assert "./scripts/test_gitleaks_allowlist.sh" in workflow


def test_docker_smoke_checks_nginx_port_endpoints_and_mime_types() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    script = (ROOT / "scripts/docker_smoke.sh").read_text(encoding="utf-8")
    nginx = (ROOT / "docker/nginx.conf").read_text(encoding="utf-8")
    workflow = (ROOT / ".github/workflows/docker-e2e.yml").read_text(encoding="utf-8")
    assert "COPY docker/nginx.conf" in dockerfile
    assert "COPY docker/supervisord.conf" in dockerfile
    assert "COPY --from=builder-py /wheels /wheels" not in dockerfile
    assert "RUN --mount=type=bind,from=builder-py" in dockerfile
    assert "include /etc/nginx/mime.types;" in nginx
    assert "client_max_body_size 10m;" in nginx
    assert "openapi/v1\\.json" in nginx
    assert "https://cdn.jsdelivr.net" in nginx
    assert "'unsafe-inline'" in nginx
    assert 'add_header Content-Security-Policy "$content_security_policy" always;' in nginx
    assert "cdn.jsdelivr.net" in script
    assert "cdn.jsdelivr.net" in workflow
    assert "docker run -d" in script
    assert '-p "127.0.0.1:${PORT}:80"' in script
    assert "http://127.0.0.1:8000" not in script
    for endpoint in ("/health", "/version", "/docs", "/openapi.json", "/openapi/v1.json"):
        assert endpoint in script
        assert endpoint in workflow
    assert "application/json" in script
    assert "text/html" in script
    assert "text/css" in script
    assert "javascript" in script
    assert "http://127.0.0.1:8000" not in workflow
    assert "if-no-files-found: error" in workflow


def test_verify_restores_deterministic_guardrails_and_both_shas() -> None:
    verify = (ROOT / "scripts/verify.sh").read_text(encoding="utf-8")
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert 'run_gate "g1-guardrails" "$PY" scripts/guardrails.py' in verify
    assert 'rm -rf "$ARTIFACTS"' in verify
    assert 'UV_PROJECT_ENVIRONMENT="$VENV"' in verify
    assert "mapfile" not in verify
    assert "--head-sha" in verify
    assert "--merge-sha" in verify
    assert "deterministic G-1 guardrails" in makefile
    assert "pip-audit" in readme
    assert "verify_harness.py --baseline" in readme


def test_audit_mypy_baseline_table_reconciles() -> None:
    audit = (ROOT / "docs/team/AUDIT.md").read_text(encoding="utf-8")
    section = audit.split("## 3. mypy baseline", 1)[1].split("## 4.", 1)[0]
    rows = [line for line in section.splitlines() if line.startswith("| `")]
    counts = [int(line.split("|")[2].strip()) for line in rows]
    assert len(rows) == 8
    assert sum(counts) == 36
    assert "36 errors in 8 files" in section

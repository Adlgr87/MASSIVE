#!/usr/bin/env python3
"""Run deterministic G-1 guardrails used by the MASSIVE verification workflow.

The network-dependent ``pip-audit`` guardrail remains available in
``scripts/verify_harness.py --baseline``; it is intentionally not part of the
default offline/reproducible ``scripts/verify.sh`` gate.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(command: list[str], *, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _tracked_python_files() -> list[Path]:
    proc = _run(["git", "ls-files", "-z", "*.py"])
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "git ls-files failed")
    return [ROOT / name for name in proc.stdout.split("\0") if name]


def check_ast_and_bare_except(files: list[Path]) -> tuple[bool, str]:
    syntax_errors: list[str] = []
    bare_excepts: list[str] = []
    for path in files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            syntax_errors.append(f"{path.relative_to(ROOT)}:{exc.lineno}: {exc.msg}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                bare_excepts.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    problems = syntax_errors + bare_excepts
    if problems:
        return False, "; ".join(problems)
    return True, f"{len(files)} tracked Python files parsed; no bare except"


def check_todo_triage() -> tuple[bool, str]:
    proc = _run([sys.executable, "scripts/todo_triage.py"])
    output = (proc.stdout + proc.stderr).strip()
    passed = proc.returncode == 0 and "No TODO/FIXME markers" in output
    return passed, output[-1000:]


def check_ts_types() -> tuple[bool, str]:
    proc = _run([sys.executable, "scripts/gen_ts_types.py", "--check"])
    output = (proc.stdout + proc.stderr).strip()
    return proc.returncode == 0, output[-1000:]


def check_simulator_smoke() -> tuple[bool, str]:
    code = (
        "from simulator import simular, resumen_historial\n"
        "h = simular({'opinion':0.5,'propaganda':0.7,'confianza':0.4,"
        "'opinion_grupo_a':0.72,'opinion_grupo_b':0.28,'pertenencia_grupo':0.65},"
        " pasos=30, verbose=False)\n"
        "assert resumen_historial(h)['pasos'] == 30\n"
        "print('smoke OK')\n"
    )
    proc = _run([sys.executable, "-c", code], timeout=300)
    output = (proc.stdout + proc.stderr).strip()
    return proc.returncode == 0, output[-1000:]


def main() -> int:
    files = _tracked_python_files()
    checks = [
        ("G1-ast-and-bare-except", check_ast_and_bare_except(files)),
        ("G1-todo-triage", check_todo_triage()),
        ("G1-ts-types-sync", check_ts_types()),
        ("G1-simulator-smoke", check_simulator_smoke()),
    ]
    failed = False
    for name, (passed, detail) in checks:
        print(f"[{'PASS' if passed else 'FAIL'}] {name}: {detail}")
        failed = failed or not passed
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

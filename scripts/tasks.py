"""Cross-platform task runner used by the Makefile and directly on any OS.

Usage (from anywhere):
    python scripts/tasks.py install
    python scripts/tasks.py lint
    python scripts/tasks.py typecheck
    python scripts/tasks.py test
    python scripts/tasks.py demo
    python scripts/tasks.py eval
    python scripts/tasks.py eval-bad          # expected exit 1: bad policy trips the gate
    python scripts/tasks.py eval-regression
    python scripts/tasks.py api
    python scripts/tasks.py clean

Every task runs as a subprocess without ``shell=True``, so it behaves identically under cmd.exe,
PowerShell, Git Bash, MSYS2 and POSIX shells. GNU make remains the primary interface; ``run_all.py``
is a make-free one-command pipeline.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from env_setup import ensure_venv, install_requirements, venv_python  # noqa: E402


def _venv_python() -> Path:
    return venv_python(ROOT) or Path(sys.executable)


def _run(label: str, args: list[str]) -> int:
    print(f"[task] {label}: {' '.join(args)}", flush=True)
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    completed = subprocess.run(args, cwd=str(ROOT), env=env, check=False)
    code = completed.returncode
    print(f"[task] {label}: exit={code}", flush=True)
    if code != 0:
        raise SystemExit(code)
    return code


def main() -> None:
    parser = argparse.ArgumentParser(description="agent-runtime-eval task runner")
    parser.add_argument(
        "task",
        choices=[
            "install",
            "lint",
            "format",
            "typecheck",
            "test",
            "coverage",
            "demo",
            "eval",
            "eval-bad",
            "eval-regression",
            "eval-extended",
            "eval-openai",
            "api",
            "clean",
        ],
    )
    args = parser.parse_args()

    if args.task == "install":
        python = ensure_venv(ROOT)
        print(f"[task] venv python: {python}", flush=True)
        code = install_requirements(python, ROOT)
        print(f"[task] install: exit={code}", flush=True)
        if code != 0:
            raise SystemExit(code)
        return

    py = str(_venv_python())

    if args.task == "lint":
        _run("ruff", [py, "-m", "ruff", "check", "app", "tests", "scripts", "run_all.py"])
        _run("mypy", [py, "-m", "mypy", "app"])
    elif args.task == "format":
        _run("ruff-format", [py, "-m", "ruff", "format", "app", "tests", "scripts", "run_all.py"])
        _run("ruff-fix", [py, "-m", "ruff", "check", "--fix", "app", "tests", "scripts", "run_all.py"])
    elif args.task == "typecheck":
        _run("mypy", [py, "-m", "mypy", "app"])
    elif args.task == "test":
        _run("pytest", [py, "-m", "pytest", "-q"])
    elif args.task == "coverage":
        (ROOT / "artifacts").mkdir(parents=True, exist_ok=True)
        _run(
            "coverage",
            [
                py,
                "-m",
                "pytest",
                "-q",
                "--cov=app",
                "--cov-report=term-missing",
                "--cov-report=xml:artifacts/coverage.xml",
                "--cov-fail-under=75",
            ],
        )
    elif args.task == "demo":
        _run("demo", [py, "-m", "app.cli", "demo", "--artifacts-dir", "artifacts/demo"])
    elif args.task == "eval":
        _run(
            "eval",
            [
                py,
                "-m",
                "app.cli",
                "eval",
                "run",
                "--dataset",
                "data/eval/baseline.jsonl",
                "--policy-file",
                "data/policies/policy-v1.json",
                "--prompt-version",
                "planner_v1",
                "--baseline",
                "latest",
                "--out-dir",
                "artifacts/eval",
            ],
        )
    elif args.task == "eval-bad":
        _run(
            "eval-bad",
            [
                py,
                "-m",
                "app.cli",
                "eval",
                "run",
                "--dataset",
                "data/eval/baseline.jsonl",
                "--policy-file",
                "data/policies/policy-v2-bad.json",
                "--prompt-version",
                "planner_v1",
                "--baseline",
                "latest",
                "--out-dir",
                "artifacts/eval",
            ],
        )
    elif args.task == "eval-regression":
        _run(
            "eval-regression",
            [
                py,
                "-m",
                "app.cli",
                "eval",
                "run",
                "--dataset",
                "data/eval/regression.jsonl",
                "--policy-file",
                "data/policies/policy-v1.json",
                "--prompt-version",
                "planner_v1",
                "--out-dir",
                "artifacts/eval",
            ],
        )
    elif args.task == "eval-extended":
        _run(
            "eval-extended",
            [
                py,
                "-m",
                "app.cli",
                "eval",
                "run",
                "--dataset",
                "data/eval/extended.jsonl",
                "--policy-file",
                "data/policies/policy-v1.json",
                "--prompt-version",
                "planner_v1",
                "--baseline",
                "none",
                "--out-dir",
                "artifacts/eval",
            ],
        )
    elif args.task == "eval-openai":
        _run(
            "eval-openai",
            [py, "scripts/openai_compat_eval.py", "--dataset", "data/eval/baseline.jsonl"],
        )
    elif args.task == "api":
        # Local dev defaults make `make api` work out of the box; override in production.
        os.environ.setdefault(
            "API_KEYS",
            "admin-dev-key:admin:alice,approver-dev-key:approver:bob,viewer-dev-key:viewer:carol",
        )
        os.environ.setdefault("API_AUTH_REQUIRED", "true")
        _run("api", [py, "-m", "uvicorn", "app.api.app:app", "--host", "0.0.0.0", "--port", "8000"])
    elif args.task == "clean":
        _run("clean", [py, str(ROOT / "scripts" / "clean.py")])


if __name__ == "__main__":
    main()

#!/usr/bin/env python
"""Make-free one-command entry point for agent-runtime-eval.

From the repository root:

    python run_all.py

Default pipeline: create ``.venv`` if missing -> install pinned requirements -> ruff -> mypy
-> pytest with coverage gate -> demo -> baseline eval gate (expect PASS/0) -> extended eval gate
-> bad-policy eval gate (expect FAIL/1) -> regression eval gate (expect PASS/0) -> local
OpenAI-compatible HTTP eval gate (expect PASS/0).

Pass ``--skip-install`` when dependencies are already installed, or ``--skip-demo`` /
``--skip-eval`` for a shorter run. Paths are resolved relative to this file, so the script
works from any working directory on Windows, Linux or macOS.
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.env_setup import ensure_venv, install_requirements  # noqa: E402

EVAL_BASE = [
    "-m",
    "app.cli",
    "eval",
    "run",
    "--dataset",
    "data/eval/baseline.jsonl",
    "--prompt-version",
    "planner_v1",
    "--baseline",
    "latest",
    "--out-dir",
    "artifacts/eval",
]


def _display(args: list[str]) -> str:
    return shlex.join(args) if os.name != "nt" else subprocess.list2cmdline(args)


def _run(label: str, args: list[str], *, expected_exit: int = 0) -> int:
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    print(f"\n[run_all] {label}: {_display(args)}", flush=True)
    started = time.perf_counter()
    completed = subprocess.run(args, cwd=str(ROOT), env=env, check=False)
    elapsed = time.perf_counter() - started
    code = completed.returncode
    suffix = " (expected failure: gate rejects the injected bad policy)" if expected_exit else ""
    print(f"[run_all] {label}: exit={code} elapsed={elapsed:.1f}s{suffix}", flush=True)
    if code != expected_exit:
        print(
            f"[run_all] ERROR: {label} exited {code}, expected {expected_exit}",
            file=sys.stderr,
            flush=True,
        )
        return code if code != 0 else 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="agent-runtime-eval one-command pipeline")
    parser.add_argument(
        "--skip-install",
        action="store_true",
        help="skip .venv creation / pip install and use the current Python interpreter",
    )
    parser.add_argument("--skip-demo", action="store_true", help="skip the end-to-end demo")
    parser.add_argument("--skip-eval", action="store_true", help="skip EvalOps gate runs")
    args = parser.parse_args()

    started = time.perf_counter()
    if args.skip_install:
        # Use the interpreter that is already running this script, so CI / containers can
        # install dependencies into the active environment and skip .venv creation.
        python = Path(sys.executable)
    else:
        python = ensure_venv(ROOT)
        print(f"[run_all] venv python: {python}", flush=True)
        install_code = install_requirements(python, ROOT)
        if install_code != 0:
            print(f"[run_all] FAIL: dependency installation exited {install_code}", file=sys.stderr)
            return install_code
    py = str(python)
    (ROOT / "artifacts").mkdir(parents=True, exist_ok=True)
    steps: list[tuple[str, list[str], int]] = [
        ("ruff", [py, "-m", "ruff", "check", "app", "tests", "scripts", "run_all.py"], 0),
        ("mypy", [py, "-m", "mypy", "app"], 0),
        (
            "pytest",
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
            0,
        ),
    ]
    if not args.skip_demo:
        steps.append(("demo", [py, "-m", "app.cli", "demo", "--artifacts-dir", "artifacts/demo"], 0))
    if not args.skip_eval:
        steps.append(
            (
                "eval-baseline",
                [py, *EVAL_BASE, "--policy-file", "data/policies/policy-v1.json"],
                0,
            )
        )
        steps.append(
            (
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
                0,
            )
        )
        steps.append(
            (
                "eval-bad-policy",
                [py, *EVAL_BASE, "--policy-file", "data/policies/policy-v2-bad.json"],
                1,
            )
        )
        steps.append(
            (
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
                0,
            )
        )
        steps.append(
            (
                "eval-openai",
                [py, "scripts/openai_compat_eval.py", "--dataset", "data/eval/baseline.jsonl"],
                0,
            )
        )

    passed = 0
    for label, command, expected in steps:
        failure = _run(label, command, expected_exit=expected)
        if failure:
            print(
                f"[run_all] RESULT: FAIL after {passed}/{len(steps)} steps "
                f"({time.perf_counter() - started:.1f}s)",
                file=sys.stderr,
            )
            return failure
        passed += 1

    print(f"\n[run_all] RESULT: PASS ({passed}/{len(steps)} steps, {time.perf_counter() - started:.1f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

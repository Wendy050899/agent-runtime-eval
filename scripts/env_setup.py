"""Cross-platform virtual environment bootstrap.

Shared by ``make install``, ``python run_all.py`` and ``python scripts/tasks.py install``.
No shell syntax or POSIX-only commands are required on Windows.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def venv_python(root: Path = ROOT) -> Path | None:
    """Return the interpreter inside ``.venv`` if it exists (Windows or POSIX layout)."""
    candidates = [
        root / ".venv" / "Scripts" / "python.exe",
        root / ".venv" / "bin" / "python",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _venv_commands(root: Path) -> list[list[str]]:
    venv_dir = str(root / ".venv")
    commands = [[sys.executable, "-m", "venv", venv_dir]]
    if os.name == "nt":
        commands.extend(
            [
                ["py", "-3.11", "-m", "venv", venv_dir],
                ["py", "-3", "-m", "venv", venv_dir],
            ]
        )
    else:
        commands.extend(
            [
                ["python3.11", "-m", "venv", venv_dir],
                ["python3", "-m", "venv", venv_dir],
            ]
        )
    return commands


def ensure_venv(root: Path = ROOT, *, verbose: bool = True) -> Path:
    """Create ``.venv`` when missing and return its Python.

    Some bundled/embedded Windows interpreters do not ship the ``venv`` stdlib module. In
    that case fall back to the ``py -3.11`` launcher (Windows) or ``python3.11`` (POSIX) so
    ``python run_all.py`` still works from a clean checkout.
    """
    existing = venv_python(root)
    if existing is not None:
        return existing

    last_code = 1
    for cmd in _venv_commands(root):
        if verbose:
            print(f"[env] creating virtual environment: {' '.join(cmd)}", flush=True)
        completed = subprocess.run(cmd, cwd=str(root), check=False)
        last_code = completed.returncode
        if last_code == 0:
            python = venv_python(root)
            if python is not None:
                return python
    raise SystemExit(
        f"[env] could not create .venv (last exit {last_code}); install Python 3.11 with venv support"
    )


def install_requirements(python: Path, root: Path = ROOT) -> int:
    """Install pinned requirements into the selected interpreter; return the exit code."""
    cmd = [
        str(python),
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--no-input",
        "-r",
        "requirements.txt",
    ]
    print(f"[env] installing dependencies: {' '.join(cmd)}", flush=True)
    completed = subprocess.run(cmd, cwd=str(root), check=False)
    return completed.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description="Create .venv if needed and install requirements")
    parser.add_argument("--skip-install", action="store_true", help="only ensure .venv exists")
    args = parser.parse_args()

    python = ensure_venv()
    print(f"[env] venv python: {python}", flush=True)
    if args.skip_install:
        return 0
    return install_requirements(python)


if __name__ == "__main__":
    raise SystemExit(main())

"""Remove generated artifacts and tool caches without shell-specific commands."""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = ("artifacts", ".pytest_cache", ".mypy_cache", ".ruff_cache")


def main() -> int:
    parser = argparse.ArgumentParser(description="Remove generated artifacts and caches")
    parser.add_argument("--dry-run", action="store_true", help="print what would be removed")
    args = parser.parse_args()

    for name in TARGETS:
        target = (ROOT / name).resolve()
        if target.parent != ROOT:
            raise SystemExit(f"[clean] refusing to remove path outside repository: {target}")
        if target.is_dir():
            if args.dry_run:
                print(f"[clean] would remove directory: {target}", flush=True)
            else:
                shutil.rmtree(target)
                print(f"[clean] removed directory: {target}", flush=True)
        elif target.exists():
            if args.dry_run:
                print(f"[clean] would remove file: {target}", flush=True)
            else:
                target.unlink()
                print(f"[clean] removed file: {target}", flush=True)
        else:
            print(f"[clean] not present (skipped): {target}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

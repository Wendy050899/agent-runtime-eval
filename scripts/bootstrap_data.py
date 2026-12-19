"""Generate versioned manifests for snapshots and eval datasets.

Run from the repository root:  python scripts/bootstrap_data.py
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.domain.canonical import sha256_hex  # noqa: E402
from app.eval.datasets import manifest_path_for  # noqa: E402


def build_snapshot_manifest(data_dir: Path) -> None:
    snapshots_dir = data_dir / "snapshots"
    entries: dict[str, dict[str, object]] = {}
    for path in sorted(snapshots_dir.glob("snap-*.json")):
        raw = path.read_bytes()
        payload = json.loads(raw.decode("utf-8"))
        entries[payload["snapshot_id"]] = {
            "file": path.name,
            "version": payload.get("version", 1),
            "digest": sha256_hex(raw.decode("utf-8")),
            "orders": len(payload.get("orders", [])),
            "tickets": len(payload.get("tickets", [])),
        }
    manifest = {
        "updated_at": datetime.now(UTC).isoformat(),
        "snapshots": entries,
    }
    (snapshots_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"snapshot manifest: {snapshots_dir / 'manifest.json'} -> {list(entries)}")


def build_dataset_manifest(path: Path, name: str | None = None) -> None:
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    cases = [json.loads(line) for line in text.splitlines() if line.strip()]
    version = cases[0].get("dataset_version", "eval-v1") if cases else "empty"
    manifest = {
        "name": name or path.stem,
        "version": version,
        "case_count": len(cases),
        "digest": sha256_hex(text),
        "updated_at": datetime.now(UTC).isoformat(),
    }
    target = manifest_path_for(path)
    target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"dataset manifest: {target} -> {name or path.stem}@{version} cases={len(cases)}")


def main() -> None:
    data_dir = ROOT / "data"
    build_snapshot_manifest(data_dir)
    build_dataset_manifest(data_dir / "eval" / "baseline.jsonl", "baseline")
    extended = data_dir / "eval" / "extended.jsonl"
    if extended.exists():
        build_dataset_manifest(extended, "extended")
    regression = data_dir / "eval" / "regression.jsonl"
    if regression.exists() and regression.stat().st_size > 0:
        manifest = manifest_path_for(regression)
        if manifest.exists():
            meta = json.loads(manifest.read_text(encoding="utf-8"))
            print(f"regression manifest exists: {meta.get('version')} cases={meta.get('case_count')}")
        else:
            build_dataset_manifest(regression, "regression")


if __name__ == "__main__":
    main()

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.domain.canonical import canonical_json, sha256_hex
from app.eval.models import EvalCase
from app.runtime.store import RuntimeStore


@dataclass
class LoadedDataset:
    name: str
    version: str
    digest: str
    path: Path
    cases: list[EvalCase]
    manifest: dict[str, Any] | None


def manifest_path_for(path: Path) -> Path:
    return path.with_suffix(".manifest.json")


def load_dataset(path: Path | str) -> LoadedDataset:
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"eval dataset not found: {file_path}")
    raw = file_path.read_bytes()
    digest = sha256_hex(raw.decode("utf-8"))
    cases: list[EvalCase] = []
    seen: set[str] = set()
    for line_number, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            case = EvalCase.model_validate(json.loads(stripped))
        except Exception as exc:
            raise ValueError(f"invalid eval case at {file_path}:{line_number}: {exc}") from exc
        if case.case_id in seen:
            raise ValueError(f"duplicate case_id {case.case_id!r} in {file_path}")
        seen.add(case.case_id)
        cases.append(case)
    manifest_file = manifest_path_for(file_path)
    manifest: dict[str, Any] | None = None
    if manifest_file.exists():
        loaded_manifest: dict[str, Any] = json.loads(manifest_file.read_text(encoding="utf-8"))
        manifest = loaded_manifest
        expected_digest = loaded_manifest.get("digest")
        if expected_digest and expected_digest != digest:
            raise ValueError(
                f"dataset digest mismatch for {file_path}: manifest={expected_digest} actual={digest}"
            )
    name = file_path.stem
    version = cases[0].dataset_version if cases else "empty"
    if manifest is not None:
        if manifest.get("name"):
            name = str(manifest["name"])
        if manifest.get("version"):
            version = str(manifest["version"])
    return LoadedDataset(
        name=name, version=version, digest=digest, path=file_path, cases=cases, manifest=manifest
    )


def promote_failures(
    store: RuntimeStore,
    eval_run_id: str,
    out_path: Path | str,
    note: str = "",
) -> dict[str, Any]:
    """Annotate failed cases from an eval run and append them to a versioned regression dataset.

    Promotion is idempotent for the same (eval_run_id, source_case_id): re-running does not grow
    the regression set or bump its version.
    """
    evaluation = store.get_evaluation(eval_run_id)
    if evaluation is None:
        raise ValueError(f"eval run not found: {eval_run_id}")
    results = store.get_eval_cases(eval_run_id)
    failed = [r for r in results if not r["passed"]]
    if not failed:
        raise ValueError(f"eval run {eval_run_id} has no failed cases to promote")

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    existing_cases: list[EvalCase] = []
    existing_source_runs: list[str] = []
    previous_version = "regression-v0"
    if target.exists() and target.stat().st_size > 0:
        loaded = load_dataset(target)
        existing_cases = list(loaded.cases)
        previous_version = loaded.version
        if loaded.manifest:
            existing_source_runs = list(loaded.manifest.get("source_eval_runs", []))
        else:
            existing_source_runs = sorted(
                {c.promoted_from_eval_run for c in existing_cases if c.promoted_from_eval_run}
            )
    already = {
        (c.promoted_from_eval_run, c.source_case_id)
        for c in existing_cases
        if c.promoted_from_eval_run and c.source_case_id
    }
    existing_ids = {c.case_id for c in existing_cases}

    pending: list[tuple[EvalCase, dict[str, Any], dict[str, Any], str]] = []
    skipped_ids: list[str] = []
    for result in failed:
        spec = dict(result.get("case_spec") or {})
        if not spec:
            trace = result.get("trace") or {}
            checkpoint = trace.get("checkpoint") or {}
            spec = {
                "case_id": result["case_id"],
                "name": result["case_id"],
                "snapshot": "snap-v1",
                "approval": "reject"
                if (result.get("actual", {}).get("terminal_reason") or "").startswith("approval_rejected")
                else "approve",
                "request": checkpoint.get("request"),
                "expected": result["expected"],
                "expected_behavior": "",
                "tags": ["promoted"],
            }
        source_case_id = str(spec.get("case_id") or result["case_id"])
        if (eval_run_id, source_case_id) in already:
            skipped_ids.append(source_case_id)
            continue
        pending.append((EvalCase.model_validate(spec), spec, result, source_case_id))

    if not pending:
        manifest_file = manifest_path_for(target)
        manifest = json.loads(manifest_file.read_text(encoding="utf-8")) if manifest_file.exists() else None
        digest = sha256_hex(target.read_text(encoding="utf-8")) if target.exists() else ""
        return {
            "output": str(target),
            "manifest": str(manifest_file),
            "version": previous_version,
            "digest": digest,
            "promoted": [],
            "skipped": skipped_ids,
            "failed_cases_in_run": [r["case_id"] for r in failed],
            "note": "all failed cases were already promoted from this eval run; regression dataset unchanged",
        }

    version_number = 1
    if previous_version.startswith("regression-v"):
        try:
            version_number = int(previous_version.split("regression-v", 1)[1]) + 1
        except ValueError:
            version_number = len(existing_source_runs) + 1
    elif existing_cases:
        version_number = len(existing_source_runs) + 1
    new_version = f"regression-v{version_number}"
    now = datetime.now(UTC).isoformat()
    promoted_ids: list[str] = []
    for _case, spec, result, source_case_id in pending:
        new_id = f"{source_case_id}-reg{version_number}"
        suffix = 2
        while new_id in existing_ids:
            new_id = f"{source_case_id}-reg{version_number}-{suffix}"
            suffix += 1
        existing_ids.add(new_id)
        annotation = (
            f"{note.strip()} | expected: terminal={result['expected'].get('terminal_state')} "
            f"failed_reasons={', '.join(result.get('actual', {}).get('failed_reasons', []))}"
        ).strip(" |")
        spec.update(
            {
                "case_id": new_id,
                "dataset_version": new_version,
                "origin": "regression",
                "source_case_id": source_case_id,
                "promoted_from_eval_run": eval_run_id,
                "promoted_at": now,
                "annotation": annotation,
            }
        )
        spec["expected_behavior"] = (
            str(spec.get("expected_behavior", "")).strip()
            + " [promoted from failed case in "
            + eval_run_id
            + "]"
        ).strip()
        existing_cases.append(EvalCase.model_validate(spec))
        promoted_ids.append(new_id)

    # Every case in the regression file shares the new dataset version.
    for case in existing_cases:
        case.dataset_version = new_version
    lines = [canonical_json(case.model_dump(mode="json")) for case in existing_cases]
    text = "\n".join(lines) + "\n"
    target.write_text(text, encoding="utf-8", newline="\n")
    digest = sha256_hex(text)
    source_runs = existing_source_runs + ([eval_run_id] if eval_run_id not in existing_source_runs else [])
    manifest = {
        "name": "regression",
        "version": new_version,
        "updated_at": now,
        "case_count": len(existing_cases),
        "source_eval_runs": source_runs,
        "digest": digest,
    }
    manifest_path_for(target).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return {
        "output": str(target),
        "manifest": str(manifest_path_for(target)),
        "version": new_version,
        "digest": digest,
        "promoted": promoted_ids,
        "skipped": skipped_ids,
        "failed_cases_in_run": [r["case_id"] for r in failed],
    }

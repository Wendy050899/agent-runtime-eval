from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.agents.llm import LLMClient, build_llm_client
from app.agents.planner import LLMPlanner
from app.agents.verifier import IndependentVerifier
from app.config import Settings
from app.domain.canonical import sha256_hex
from app.policy.engine import PolicyEngine
from app.rag.retriever import KnowledgeBase, RAGRetriever
from app.runtime.engine import CrashHook, RuntimeEngine
from app.runtime.store import RuntimeStore, create_store
from app.tools.business import ToolBackend
from app.tools.registry import ToolRegistry


def load_snapshot(
    settings: Settings, snapshot_id: str, *, verify_manifest: bool = True
) -> tuple[dict[str, Any], str]:
    """Load a fixed business snapshot and verify its digest against data/snapshots/manifest.json."""
    path = settings.snapshot_path(snapshot_id)
    if not path.exists():
        raise FileNotFoundError(f"snapshot not found: {path}")
    raw = path.read_bytes()
    digest = sha256_hex(raw.decode("utf-8"))
    payload: dict[str, Any] = json.loads(raw.decode("utf-8"))
    if payload.get("snapshot_id") != snapshot_id:
        raise ValueError(
            f"snapshot file {path} declares id {payload.get('snapshot_id')!r}, expected {snapshot_id!r}"
        )
    if verify_manifest:
        manifest_path = settings.data_dir / "snapshots" / "manifest.json"
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            entry = manifest.get("snapshots", {}).get(snapshot_id)
            if entry is None:
                raise ValueError(f"snapshot {snapshot_id!r} is not registered in {manifest_path}")
            if entry.get("digest") != digest:
                raise ValueError(
                    f"snapshot {snapshot_id!r} digest mismatch: manifest={entry.get('digest')} file={digest}"
                )
    return payload, digest


def ensure_seeded(store: RuntimeStore, settings: Settings, snapshot_id: str = "snap-v1") -> str:
    """Seed an empty business database from the versioned snapshot; return the snapshot digest."""
    payload, digest = load_snapshot(settings, snapshot_id)
    if not store.is_seeded():
        store.seed_business(payload["orders"], payload["tickets"])
    return digest


def build_engine(
    settings: Settings,
    *,
    store: RuntimeStore | None = None,
    policy_file: str | Path | None = None,
    prompt_version: str | None = None,
    llm_client: LLMClient | None = None,
    crash_hook: CrashHook | None = None,
    seed: bool = False,
    snapshot_id: str = "snap-v1",
) -> RuntimeEngine:
    store = store or create_store(settings)
    if seed:
        ensure_seeded(store, settings, snapshot_id)
    kb = KnowledgeBase.from_directory(settings.data_dir / "rag")
    retriever = RAGRetriever(kb)
    policy_path = settings.policy_path(policy_file)
    policy = PolicyEngine.from_file(policy_path)
    version = prompt_version or settings.prompt_version
    llm = llm_client or build_llm_client(settings)
    planner = LLMPlanner(llm, version)
    backend = ToolBackend(store, retriever, settings)
    registry = ToolRegistry(store, backend, policy, settings)
    verifier = IndependentVerifier(store, kb)
    return RuntimeEngine(
        store=store,
        policy=policy,
        planner=planner,
        verifier=verifier,
        registry=registry,
        settings=settings,
        crash_hook=crash_hook,
    )

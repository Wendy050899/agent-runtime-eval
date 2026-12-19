from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path

from app.domain.models import Budget, BudgetOverrides, RunRequest


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return float(raw)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def parse_api_keys(raw: str) -> dict[str, str]:
    """Parse ``API_KEYS`` as ``key:role:name[,key:role:name...]``.

    Returns a mapping of API key -> ``"role:name"``. Keys and names must not contain ``:`` or ``,``.
    """
    result: dict[str, str] = {}
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split(":")
        if len(parts) != 3 or not all(part.strip() for part in parts):
            raise ValueError("API_KEYS entries must use key:role:name format")
        key, role, name = (part.strip() for part in parts)
        if key in result:
            raise ValueError(f"duplicate API key entry: {key[:4]}...")
        result[key] = f"{role}:{name}"
    return result


@dataclass(frozen=True)
class Settings:
    db_path: Path
    data_dir: Path
    artifacts_dir: Path
    llm_mode: str = "mock"
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 1
    llm_retry_backoff_seconds: float = 0.2
    policy_file: Path = Path("data/policies/policy-v1.json")
    prompt_version: str = "planner_v1"
    max_steps: int = 12
    max_tokens: int = 20_000
    max_cost_micros: int = 100_000
    max_duration_seconds: float = 60.0
    max_write_retries: int = 1
    lease_ttl_seconds: float = 30.0
    tool_timeout_delay_ms: float = 5.0
    log_level: str = "INFO"
    local_state_dir: Path = field(default_factory=lambda: Path(tempfile.gettempdir()) / "agent-runtime-eval")
    api_auth_required: bool = True
    api_keys: dict[str, str] = field(default_factory=dict)
    api_rate_limit_per_minute: int = 240
    database_backend: str = "sqlite"
    database_url: str = ""

    @classmethod
    def from_env(cls) -> Settings:
        data_dir = Path(os.getenv("DATA_DIR", "data"))
        artifacts_dir = Path(os.getenv("ARTIFACTS_DIR", "artifacts"))
        local_state_dir = Path(
            os.getenv("LOCAL_STATE_DIR", str(Path(tempfile.gettempdir()) / "agent-runtime-eval"))
        )
        # SQLite lives on a fast local disk by default (reports/case DB copies still go to
        # artifacts/). Point DATABASE_PATH at artifacts/runtime.db if the workspace disk is fast.
        db_env = os.getenv("DATABASE_PATH")
        db_path = Path(db_env) if db_env else local_state_dir / "runtime.db"
        policy_file = Path(os.getenv("POLICY_FILE", str(data_dir / "policies" / "policy-v1.json")))
        return cls(
            db_path=db_path,
            data_dir=data_dir,
            artifacts_dir=artifacts_dir,
            local_state_dir=local_state_dir,
            llm_mode=os.getenv("LLM_MODE", "mock").lower(),
            openai_api_key=os.getenv("OPENAI_API_KEY", ""),
            openai_base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            openai_model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
            llm_timeout_seconds=_env_float("LLM_TIMEOUT_SECONDS", 30.0),
            llm_max_retries=_env_int("LLM_MAX_RETRIES", 1),
            llm_retry_backoff_seconds=_env_float("LLM_RETRY_BACKOFF_SECONDS", 0.2),
            policy_file=policy_file,
            prompt_version=os.getenv("PROMPT_VERSION", "planner_v1"),
            max_steps=_env_int("MAX_STEPS", 12),
            max_tokens=_env_int("MAX_TOKENS", 20_000),
            max_cost_micros=_env_int("MAX_COST_MICROS", 100_000),
            max_duration_seconds=_env_float("MAX_DURATION_SECONDS", 60.0),
            max_write_retries=_env_int("MAX_WRITE_RETRIES", 1),
            lease_ttl_seconds=_env_float("LEASE_TTL_SECONDS", 30.0),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            api_auth_required=_env_bool("API_AUTH_REQUIRED", True),
            api_keys=parse_api_keys(os.getenv("API_KEYS", "")),
            api_rate_limit_per_minute=_env_int("API_RATE_LIMIT_PER_MINUTE", 240),
            database_backend=os.getenv("DATABASE_BACKEND", "sqlite").strip().lower(),
            database_url=os.getenv("DATABASE_URL", ""),
        )

    def default_budget(self) -> Budget:
        return Budget(
            max_steps=self.max_steps,
            max_tokens=self.max_tokens,
            max_cost_micros=self.max_cost_micros,
            max_duration_seconds=self.max_duration_seconds,
            max_write_retries=self.max_write_retries,
        )

    def resolve_budget(self, overrides: BudgetOverrides | None) -> Budget:
        base = self.default_budget()
        if overrides is None:
            return base
        updates = overrides.model_dump(exclude_none=True)
        return base.model_copy(update=updates)

    def with_db(self, db_path: Path) -> Settings:
        return replace(self, db_path=db_path)

    def policy_path(self, override: str | Path | None = None) -> Path:
        if override is None:
            return self.policy_file
        path = Path(override)
        if path.is_absolute() or path.exists():
            return path
        if path.parent.name == "policies":
            return self.data_dir / "policies" / path.name
        return self.data_dir / path

    def snapshot_path(self, snapshot_id: str) -> Path:
        return self.data_dir / "snapshots" / f"{snapshot_id}.json"

    def dataset_path(self, name_or_path: str) -> Path:
        candidate = Path(name_or_path)
        if candidate.exists():
            return candidate
        return self.data_dir / "eval" / name_or_path

    def ensure_dirs(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

    def require_run_request_ready(self, request: RunRequest) -> None:
        # Placeholder for future config validation; kept explicit so callers can rely on a single hook.
        _ = request

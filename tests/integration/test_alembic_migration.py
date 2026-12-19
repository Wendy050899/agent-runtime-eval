from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[2]


def test_alembic_upgrade_head_creates_all_tables(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "alembic.db"
    url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")
    connection = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        connection.close()
    expected = {"runs", "checkpoints", "approvals", "tool_audits", "trace_events", "evaluations", "orders"}
    assert expected <= tables
    assert "alembic_version" in tables
    command.downgrade(config, "base")
    connection = sqlite3.connect(db_path)
    try:
        remaining = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        connection.close()
    assert not (expected & remaining)

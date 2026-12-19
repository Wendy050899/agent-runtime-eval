"""Postgres persistence adapter for RuntimeStore.

The runtime's storage API is SQL-shaped and uses ``?`` parameters, SQLite-style upserts and
row-major dict rows. This adapter keeps that seam intact and translates those constructs to
PostgreSQL through psycopg 3, so the exact same engine/verifier/EvalOps code runs on SQLite or
Postgres. Schema creation is shared with the Alembic initial migration.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Any

import psycopg
from psycopg import errors as pg_errors
from psycopg.rows import dict_row

from app.runtime.store import SCHEMA, RuntimeStore

PG_SCHEMA = SCHEMA.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY").replace(
    "lease_expires_at REAL", "lease_expires_at DOUBLE PRECISION"
)
_CONFLICT_KEYS: dict[str, list[str]] = {
    "checkpoints": ["run_id", "version"],
    "evaluations": ["eval_run_id"],
    "eval_case_results": ["eval_run_id", "case_id"],
}
_INSERT_REPLACE = re.compile(
    r"^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+([A-Za-z_]+)\s*\(([^)]*)\)", re.IGNORECASE | re.DOTALL
)
_INSERT_IGNORE = re.compile(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO", re.IGNORECASE)


def translate_sql(sql: str) -> str:
    """Translate SQLite-flavoured SQL used by RuntimeStore into PostgreSQL SQL."""
    if sql.strip().upper().startswith("BEGIN IMMEDIATE"):
        return "SELECT 1"
    translated = sql.replace("?", "%s")
    if _INSERT_IGNORE.match(translated):
        translated = _INSERT_IGNORE.sub("INSERT INTO", translated, count=1)
        translated = translated.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    match = _INSERT_REPLACE.match(translated)
    if match:
        table = match.group(1)
        columns = [c.strip() for c in match.group(2).split(",")]
        keys = _CONFLICT_KEYS.get(table)
        if keys is None:
            raise ValueError(f"no conflict key registered for INSERT OR REPLACE into {table}")
        translated = _INSERT_REPLACE.sub(
            f"INSERT INTO {table} ({match.group(2)})", translated, count=1
        )
        updates = [c for c in columns if c not in keys]
        clause = " ON CONFLICT (" + ", ".join(keys) + ") DO UPDATE SET " + ", ".join(
            f"{column} = EXCLUDED.{column}" for column in updates
        )
        translated = translated.rstrip().rstrip(";") + clause
    translated = re.sub(r"\browid\b", "ctid", translated, flags=re.IGNORECASE)
    return translated


class _PgCursorProxy:
    def __init__(self, cursor: Any, lastrowid: int | None = None) -> None:
        self._cursor = cursor
        self.lastrowid = lastrowid

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)

    def __iter__(self) -> Any:
        return iter(self._cursor)


class _PgConnectionProxy:
    """Lock-guarded proxy mirroring RuntimeStore's SQLite connection proxy."""

    def __init__(self, conn: Any, lock: threading.RLock) -> None:
        self._conn = conn
        self._lock = lock
        self._closed = False

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _PgCursorProxy:
        translated = translate_sql(sql)
        returning_id = translated.lstrip().upper().startswith("INSERT INTO TOOL_AUDITS")
        if returning_id:
            translated = translated.rstrip().rstrip(";") + " RETURNING id"
        safe_params = tuple(int(value) if isinstance(value, bool) else value for value in params)
        cursor = self._conn.cursor(row_factory=dict_row)
        try:
            cursor.execute(translated, safe_params)
        except pg_errors.IntegrityError as exc:
            cursor.close()
            raise sqlite3.IntegrityError(str(exc)) from exc
        except Exception:
            cursor.close()
            raise
        lastrowid: int | None = None
        if returning_id:
            row = cursor.fetchone()
            lastrowid = int(row["id"]) if row else None
        return _PgCursorProxy(cursor, lastrowid)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._lock.release()


class PostgresRuntimeStore(RuntimeStore):
    """RuntimeStore backed by PostgreSQL (psycopg 3), selected via DATABASE_BACKEND=postgres."""

    def __init__(self, dsn: str, synchronous: str | None = None) -> None:
        self.dsn = dsn
        self.db_path = Path("postgresql")
        self._lock = threading.RLock()
        self._closed = False
        self.synchronous = "NORMAL"
        self._conn = psycopg.connect(dsn, autocommit=False, connect_timeout=10)  # type: ignore[assignment]
        try:
            with closing(self._conn.cursor()) as cursor:
                for statement in PG_SCHEMA.split(";\n"):
                    cleaned = statement.strip()
                    if cleaned:
                        cursor.execute(cleaned)
            self._conn.commit()
            self._ensure_chain_schema()
        except Exception:
            self._conn.rollback()
            raise

    def _ensure_chain_schema(self) -> None:
        # New Postgres schemas already include chain/lease/anchor columns; only backfill anchors
        # for legacy runs, without overwriting an existing (possibly tampered) anchor.
        self._backfill_missing_anchors()

    def _connect(self) -> Any:
        self._lock.acquire()
        try:
            if self._closed:
                raise sqlite3.ProgrammingError("store is closed")
            return _PgConnectionProxy(self._conn, self._lock)
        except Exception:
            self._lock.release()
            raise

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

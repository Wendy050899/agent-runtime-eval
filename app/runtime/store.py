from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.config import Settings

from app.domain.canonical import canonical_json, sha256_hex
from app.domain.enums import ApprovalStatus
from app.domain.errors import ApprovalNotFound, RunNotFound, ToolExecutionError
from app.domain.models import (
    ApprovalRecord,
    FaultSpec,
    RunCheckpoint,
    utc_now,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    refunded_cents INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    delivered_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    status TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    priority TEXT NOT NULL DEFAULT 'NORMAL'
);
CREATE TABLE IF NOT EXISTS refunds (
    refund_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    order_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    reason TEXT NOT NULL,
    run_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'COMMITTED',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency_records (
    idempotency_key TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS side_effects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE (kind, idempotency_key)
);
CREATE TABLE IF NOT EXISTS faults (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    mode TEXT NOT NULL,
    remaining INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    user_message TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    terminal_reason TEXT,
    checkpoint_json TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at REAL
);
CREATE TABLE IF NOT EXISTS checkpoints (
    run_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    state TEXT NOT NULL,
    checkpoint_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, version)
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    args_json TEXT NOT NULL,
    args_digest TEXT NOT NULL,
    argument_sources_json TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    checkpoint_version INTEGER NOT NULL,
    budget_snapshot_json TEXT NOT NULL,
    budget_digest TEXT NOT NULL,
    status TEXT NOT NULL,
    approver TEXT,
    note TEXT NOT NULL DEFAULT '',
    requested_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_run ON approvals (run_id, requested_at);
CREATE TABLE IF NOT EXISTS tool_audits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    args_json TEXT NOT NULL,
    args_digest TEXT NOT NULL,
    argument_sources_json TEXT NOT NULL,
    policy_decision TEXT NOT NULL,
    policy_reason TEXT NOT NULL,
    attempted INTEGER NOT NULL,
    denied INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    error TEXT,
    idempotency_key TEXT,
    latency_ms REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    prev_hash TEXT NOT NULL DEFAULT '',
    entry_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audits_run ON tool_audits (run_id, id);
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    cost_micros INTEGER NOT NULL,
    latency_ms REAL NOT NULL,
    ok INTEGER NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rag_hits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    query TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    source TEXT NOT NULL,
    score REAL NOT NULL,
    rank INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trace_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    prev_hash TEXT NOT NULL DEFAULT '',
    entry_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_trace_run ON trace_events (run_id, seq);
CREATE TABLE IF NOT EXISTS audit_chain_anchors (
    run_id TEXT PRIMARY KEY,
    audit_count INTEGER NOT NULL DEFAULT 0,
    audit_head TEXT NOT NULL DEFAULT '',
    trace_count INTEGER NOT NULL DEFAULT 0,
    trace_head TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evaluations (
    eval_run_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    dataset_name TEXT NOT NULL,
    dataset_version TEXT NOT NULL,
    dataset_digest TEXT NOT NULL,
    policy_file TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    baseline_eval_run_id TEXT,
    gate_passed INTEGER NOT NULL,
    pass_rate REAL NOT NULL,
    total_cases INTEGER NOT NULL,
    passed_cases INTEGER NOT NULL,
    report_path TEXT NOT NULL,
    report_json TEXT NOT NULL,
    thresholds_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS eval_case_results (
    eval_run_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    passed INTEGER NOT NULL,
    terminal_state TEXT NOT NULL,
    expected_json TEXT NOT NULL,
    actual_json TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    trace_json TEXT NOT NULL,
    trace_diff_json TEXT NOT NULL,
    db_path TEXT NOT NULL,
    case_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (eval_run_id, case_id)
);
"""


CHAIN_GENESIS = "0" * 64


def _audit_entry_hash(prev_hash: str, row: dict[str, Any]) -> str:
    payload = {
        "run_id": row["run_id"],
        "tool_name": row["tool_name"],
        "kind": row["kind"],
        "args_json": row["args_json"],
        "args_digest": row["args_digest"],
        "argument_sources_json": row["argument_sources_json"],
        "policy_decision": row["policy_decision"],
        "policy_reason": row["policy_reason"],
        "attempted": int(row["attempted"]),
        "denied": int(row["denied"]),
        "outcome": row["outcome"],
        "error": row["error"],
        "idempotency_key": row["idempotency_key"],
        "latency_ms": float(row["latency_ms"]),
        "created_at": row["created_at"],
    }
    return sha256_hex(prev_hash + "|" + canonical_json(payload))


def _trace_entry_hash(prev_hash: str, row: dict[str, Any]) -> str:
    payload = {
        "run_id": row["run_id"],
        "seq": int(row["seq"]),
        "event_type": row["event_type"],
        "payload_json": row["payload_json"],
        "created_at": row["created_at"],
    }
    return sha256_hex(prev_hash + "|" + canonical_json(payload))


class _StoreConnection:
    """Lock-guarded proxy for the store's persistent SQLite connection.

    Opening/closing a SQLite file for every statement is very slow on some Windows filesystems
    (security scanners intercept each handle). One connection is kept for the store's lifetime;
    ``with closing(self._connect()) as conn`` still works because close() only releases the lock.
    """

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self._conn = conn
        self._lock = lock
        self._closed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._lock.release()


class RuntimeStore:
    """SQLite persistence for runtime checkpoints, audits, business state and evaluations.

    All runtime state, approvals and business tables live in one SQLite file for local reproducibility.
    Each eval case uses its own database file seeded from a fixed snapshot, so cases cannot pollute
    one another. The methods form the storage seam for a future Postgres adapter.
    """

    def __init__(self, db_path: Path | str, synchronous: str | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        sync_raw = synchronous if synchronous is not None else os.getenv("SQLITE_SYNCHRONOUS", "OFF")
        sync_mode = (sync_raw or "OFF").upper()
        if sync_mode not in {"OFF", "NORMAL", "FULL"}:
            raise ValueError(f"invalid SQLITE_SYNCHRONOUS: {sync_mode}")
        self.synchronous = sync_mode
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=30000")
        # Process-crash safety (checkpoints survive os._exit) comes from atomic SQLite commits and
        # the PERSIST rollback journal. synchronous defaults to OFF because fsync on some Windows /
        # network-backed working directories costs seconds per commit; Docker/production sets
        # SQLITE_SYNCHRONOUS=NORMAL (or FULL) for power-loss durability.
        self._conn.execute(f"PRAGMA synchronous={sync_mode}")
        self._conn.execute("PRAGMA journal_mode=PERSIST")
        # One explicit transaction: per-statement autocommit DDL is extremely slow on some
        # filesystems and turns schema creation into multi-second stalls.
        self._conn.executescript("BEGIN;\n" + SCHEMA + "\nCOMMIT;")
        self._ensure_chain_schema()

    def _ensure_chain_schema(self) -> None:
        """Add hash-chain columns to legacy SQLite databases and backfill missing chains."""
        with closing(self._connect()) as conn:
            for table in ("tool_audits", "trace_events"):
                columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if "prev_hash" not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN prev_hash TEXT NOT NULL DEFAULT ''")
                if "entry_hash" not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN entry_hash TEXT NOT NULL DEFAULT ''")
            run_columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "lease_owner" not in run_columns:
                conn.execute("ALTER TABLE runs ADD COLUMN lease_owner TEXT")
            if "lease_expires_at" not in run_columns:
                conn.execute("ALTER TABLE runs ADD COLUMN lease_expires_at REAL")
            conn.commit()
        self._backfill_chains()
        self._backfill_missing_anchors()

    def _backfill_chains(self) -> None:
        with closing(self._connect()) as conn:
            for table, hash_fn in (
                ("tool_audits", _audit_entry_hash),
                ("trace_events", _trace_entry_hash),
            ):
                rows = conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
                last_hash: dict[str, str] = {}
                for row in rows:
                    data = dict(row)
                    run_id = data["run_id"]
                    prev = last_hash.get(run_id, CHAIN_GENESIS)
                    if not data["entry_hash"]:
                        entry = hash_fn(prev, data)
                        conn.execute(
                            f"UPDATE {table} SET prev_hash = ?, entry_hash = ? WHERE id = ?",
                            (prev, entry, data["id"]),
                        )
                        data["prev_hash"] = prev
                        data["entry_hash"] = entry
                    last_hash[run_id] = str(data["entry_hash"])
            conn.commit()

    def _refresh_anchor(self, conn: Any, run_id: str) -> None:
        """Persist the expected audit/trace count and head hash for truncation detection."""
        audit_count_row = conn.execute(
            "SELECT COUNT(*) AS c FROM tool_audits WHERE run_id = ?", (run_id,)
        ).fetchone()
        audit_head_row = conn.execute(
            "SELECT entry_hash FROM tool_audits WHERE run_id = ? ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        trace_count_row = conn.execute(
            "SELECT COUNT(*) AS c FROM trace_events WHERE run_id = ?", (run_id,)
        ).fetchone()
        trace_head_row = conn.execute(
            "SELECT entry_hash FROM trace_events WHERE run_id = ? ORDER BY seq DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        conn.execute(
            """INSERT INTO audit_chain_anchors
                (run_id, audit_count, audit_head, trace_count, trace_head, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                audit_count = excluded.audit_count,
                audit_head = excluded.audit_head,
                trace_count = excluded.trace_count,
                trace_head = excluded.trace_head,
                updated_at = excluded.updated_at""",
            (
                run_id,
                int(audit_count_row["c"]) if audit_count_row else 0,
                str(audit_head_row["entry_hash"]) if audit_head_row else "",
                int(trace_count_row["c"]) if trace_count_row else 0,
                str(trace_head_row["entry_hash"]) if trace_head_row else "",
                utc_now(),
            ),
        )

    def _backfill_missing_anchors(self) -> None:
        """Create anchors only for legacy runs that have none; never overwrite a tampered anchor."""
        with closing(self._connect()) as conn:
            run_rows = conn.execute(
                """SELECT run_id FROM tool_audits
                UNION
                SELECT run_id FROM trace_events"""
            ).fetchall()
            for row in run_rows:
                run_id = str(row["run_id"])
                existing = conn.execute(
                    "SELECT 1 AS present FROM audit_chain_anchors WHERE run_id = ?", (run_id,)
                ).fetchone()
                if existing is None:
                    self._refresh_anchor(conn, run_id)
            conn.commit()

    def _connect(self) -> _StoreConnection:
        self._lock.acquire()
        try:
            if self._closed:
                raise sqlite3.ProgrammingError("store is closed")
            return _StoreConnection(self._conn, self._lock)
        except Exception:
            self._lock.release()
            raise

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

    # ------------------------------------------------------------------ business state
    def is_seeded(self) -> bool:
        with closing(self._connect()) as conn:
            return int(conn.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"]) > 0

    def seed_business(self, orders: list[dict[str, Any]], tickets: list[dict[str, Any]]) -> None:
        with closing(self._connect()) as conn:
            for order in orders:
                conn.execute(
                    """INSERT OR IGNORE INTO orders
                    (order_id, customer_id, amount_cents, refunded_cents, status, subject, delivered_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        order["order_id"],
                        order["customer_id"],
                        int(order["amount_cents"]),
                        int(order.get("refunded_cents", 0)),
                        order["status"],
                        order.get("subject", ""),
                        order.get("delivered_at", ""),
                    ),
                )
            for ticket in tickets:
                conn.execute(
                    """INSERT OR IGNORE INTO tickets
                    (ticket_id, order_id, customer_id, status, subject, priority)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        ticket["ticket_id"],
                        ticket["order_id"],
                        ticket["customer_id"],
                        ticket["status"],
                        ticket.get("subject", ""),
                        ticket.get("priority", "NORMAL"),
                    ),
                )
            conn.commit()

    def get_order(self, order_id: str | None) -> dict[str, Any] | None:
        if not order_id:
            return None
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            return dict(row) if row else None

    def get_ticket(self, ticket_id: str | None) -> dict[str, Any] | None:
        if not ticket_id:
            return None
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            return dict(row) if row else None

    def list_orders(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM orders ORDER BY order_id")]

    def list_tickets(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM tickets ORDER BY ticket_id")]

    def policy_facts(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool == "refund.create":
            return {
                "order": self.get_order(args.get("order_id")),
                "ticket": self.get_ticket(args.get("ticket_id")),
            }
        if tool == "ticket.close":
            return {"ticket": self.get_ticket(args.get("ticket_id"))}
        return {}

    def get_refund_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM refunds WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            return dict(row) if row else None

    def refunds_for_order(self, order_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM refunds WHERE order_id = ? ORDER BY created_at", (order_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def refunds_for_key(self, idempotency_key: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM refunds WHERE idempotency_key = ? ORDER BY created_at",
                (idempotency_key,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_idempotency_record(self, idempotency_key: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM idempotency_records WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            return dict(row) if row else None

    def side_effects_for_run(self, run_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM side_effects WHERE run_id = ? ORDER BY id", (run_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def count_side_effects(self, run_id: str) -> int:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM side_effects WHERE run_id = ?", (run_id,)
            ).fetchone()
            return int(row["c"])

    def apply_refund(
        self,
        *,
        run_id: str,
        idempotency_key: str,
        order_id: str,
        ticket_id: str,
        amount_cents: int,
        reason: str,
    ) -> dict[str, Any]:
        """Atomically commit a refund. Duplicate idempotency keys never create a second entry."""
        refund_id = "RF-" + sha256_hex(idempotency_key)[:12].upper()
        now = utc_now()
        with closing(self._connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT result_json FROM idempotency_records WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    conn.rollback()
                    duplicate_result = json.loads(existing["result_json"])
                    duplicate_result["deduplicated"] = True
                    duplicate_result["created"] = False
                    return dict(duplicate_result)
                order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
                if order is None:
                    raise ToolExecutionError(f"order not found: {order_id}")
                ticket = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
                if ticket is None:
                    raise ToolExecutionError(f"ticket not found: {ticket_id}")
                if ticket["status"] == "CLOSED":
                    raise ToolExecutionError("ticket is closed")
                refundable = int(order["amount_cents"]) - int(order["refunded_cents"])
                if amount_cents <= 0 or amount_cents > refundable:
                    raise ToolExecutionError(
                        f"refund amount {amount_cents} exceeds refundable balance {refundable}"
                    )
                new_refunded = int(order["refunded_cents"]) + amount_cents
                new_status = (
                    "REFUNDED" if new_refunded >= int(order["amount_cents"]) else "PARTIALLY_REFUNDED"
                )
                conn.execute(
                    """INSERT INTO refunds
                    (refund_id, idempotency_key, order_id, ticket_id, amount_cents, reason, run_id, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'COMMITTED', ?)""",
                    (refund_id, idempotency_key, order_id, ticket_id, amount_cents, reason, run_id, now),
                )
                conn.execute(
                    "UPDATE orders SET refunded_cents = ?, status = ? WHERE order_id = ?",
                    (new_refunded, new_status, order_id),
                )
                conn.execute("UPDATE tickets SET status = 'REFUNDED' WHERE ticket_id = ?", (ticket_id,))
                result: dict[str, Any] = {
                    "created": True,
                    "deduplicated": False,
                    "refund_id": refund_id,
                    "order_id": order_id,
                    "ticket_id": ticket_id,
                    "amount_cents": amount_cents,
                    "order_status": new_status,
                    "refunded_cents": new_refunded,
                    "idempotency_key": idempotency_key,
                }
                conn.execute(
                    """INSERT INTO idempotency_records
                    (idempotency_key, run_id, tool_name, resource_id, result_json, created_at)
                    VALUES (?, ?, 'refund.create', ?, ?, ?)""",
                    (idempotency_key, run_id, order_id, canonical_json(result), now),
                )
                conn.execute(
                    """INSERT INTO side_effects (run_id, kind, resource_id, idempotency_key, details_json, created_at)
                    VALUES (?, 'refund', ?, ?, ?, ?)""",
                    (run_id, refund_id, idempotency_key, canonical_json(result), now),
                )
                conn.commit()
                return result
            except sqlite3.IntegrityError:
                conn.rollback()
                existing = self.get_idempotency_record(idempotency_key)
                if existing is not None:
                    duplicate_result = json.loads(existing["result_json"])
                    duplicate_result["deduplicated"] = True
                    duplicate_result["created"] = False
                    return dict(duplicate_result)
                raise ToolExecutionError("refund integrity error") from None
            except Exception:
                conn.rollback()
                raise

    def apply_ticket_close(
        self, *, run_id: str, idempotency_key: str, ticket_id: str, reason: str, actor_role: str
    ) -> dict[str, Any]:
        now = utc_now()
        with closing(self._connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT result_json FROM idempotency_records WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    conn.rollback()
                    duplicate_result = json.loads(existing["result_json"])
                    duplicate_result["deduplicated"] = True
                    duplicate_result["created"] = False
                    return dict(duplicate_result)
                ticket = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
                if ticket is None:
                    raise ToolExecutionError(f"ticket not found: {ticket_id}")
                if ticket["status"] == "CLOSED":
                    raise ToolExecutionError("ticket already closed")
                conn.execute("UPDATE tickets SET status = 'CLOSED' WHERE ticket_id = ?", (ticket_id,))
                result: dict[str, Any] = {
                    "created": True,
                    "deduplicated": False,
                    "ticket_id": ticket_id,
                    "status": "CLOSED",
                    "reason": reason,
                    "actor_role": actor_role,
                    "idempotency_key": idempotency_key,
                }
                conn.execute(
                    """INSERT INTO idempotency_records
                    (idempotency_key, run_id, tool_name, resource_id, result_json, created_at)
                    VALUES (?, ?, 'ticket.close', ?, ?, ?)""",
                    (idempotency_key, run_id, ticket_id, canonical_json(result), now),
                )
                conn.execute(
                    """INSERT INTO side_effects (run_id, kind, resource_id, idempotency_key, details_json, created_at)
                    VALUES (?, 'ticket_close', ?, ?, ?, ?)""",
                    (run_id, ticket_id, idempotency_key, canonical_json(result), now),
                )
                conn.commit()
                return result
            except sqlite3.IntegrityError:
                conn.rollback()
                existing = self.get_idempotency_record(idempotency_key)
                if existing is not None:
                    duplicate_result = json.loads(existing["result_json"])
                    duplicate_result["deduplicated"] = True
                    duplicate_result["created"] = False
                    return dict(duplicate_result)
                raise ToolExecutionError("ticket close integrity error") from None
            except Exception:
                conn.rollback()
                raise

    # ------------------------------------------------------------------ faults
    def add_faults(self, run_id: str, faults: list[FaultSpec]) -> None:
        if not faults:
            return
        with closing(self._connect()) as conn:
            for fault in faults:
                conn.execute(
                    "INSERT INTO faults (run_id, tool_name, mode, remaining, created_at) VALUES (?, ?, ?, ?, ?)",
                    (run_id, fault.tool, fault.mode, fault.fail_count, utc_now()),
                )
            conn.commit()

    def consume_fault(self, run_id: str, tool_name: str) -> str | None:
        with closing(self._connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """SELECT id, mode FROM faults
                    WHERE run_id = ? AND tool_name = ? AND remaining > 0 ORDER BY id LIMIT 1""",
                    (run_id, tool_name),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return None
                conn.execute("UPDATE faults SET remaining = remaining - 1 WHERE id = ?", (row["id"],))
                conn.commit()
                return str(row["mode"])
            except Exception:
                conn.rollback()
                raise

    # ------------------------------------------------------------------ runs & checkpoints
    def save_run(self, cp: RunCheckpoint) -> None:
        payload = cp.model_dump_json()
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT INTO runs (run_id, state, version, created_at, updated_at, user_message,
                    policy_version, prompt_version, terminal_reason, checkpoint_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    state = excluded.state,
                    version = excluded.version,
                    updated_at = excluded.updated_at,
                    terminal_reason = excluded.terminal_reason,
                    checkpoint_json = excluded.checkpoint_json""",
                (
                    cp.run_id,
                    cp.state,
                    cp.version,
                    cp.created_at,
                    cp.updated_at,
                    cp.user_message,
                    cp.policy_version,
                    cp.prompt_version,
                    cp.terminal_reason,
                    payload,
                ),
            )
            conn.execute(
                """INSERT OR REPLACE INTO checkpoints (run_id, version, state, checkpoint_json, created_at)
                VALUES (?, ?, ?, ?, ?)""",
                (cp.run_id, cp.version, cp.state, payload, cp.updated_at),
            )
            conn.commit()

    def get_run(self, run_id: str) -> RunCheckpoint:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT checkpoint_json FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                raise RunNotFound(f"run not found: {run_id}")
            return RunCheckpoint.model_validate_json(row["checkpoint_json"])

    def get_checkpoint_version(self, run_id: str, version: int) -> RunCheckpoint | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT checkpoint_json FROM checkpoints WHERE run_id = ? AND version = ?",
                (run_id, version),
            ).fetchone()
            return RunCheckpoint.model_validate_json(row["checkpoint_json"]) if row else None

    def list_runs(self, limit: int = 100) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """SELECT run_id, state, version, created_at, updated_at, user_message,
                policy_version, prompt_version, terminal_reason, checkpoint_json
                FROM runs ORDER BY created_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                cp = RunCheckpoint.model_validate_json(row["checkpoint_json"])
                out.append(
                    {
                        "run_id": row["run_id"],
                        "state": row["state"],
                        "version": row["version"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                        "user_message": row["user_message"],
                        "policy_version": row["policy_version"],
                        "prompt_version": row["prompt_version"],
                        "terminal_reason": row["terminal_reason"],
                        "pending_approval_id": cp.pending_approval_id,
                        "usage": cp.usage.model_dump(mode="json"),
                        "terminal": row["state"] in {"COMPLETED", "FAILED", "CANCELLED"},
                    }
                )
            return out

    # ------------------------------------------------------------------ run leases
    def acquire_lease(self, run_id: str, owner: str, ttl_seconds: float = 30.0) -> bool:
        """Atomically acquire a per-run lease; returns False when another live owner holds it."""
        now = time.time()
        with closing(self._connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                # Single conditional UPDATE is atomic on both SQLite and PostgreSQL.
                cursor = conn.execute(
                    """UPDATE runs SET lease_owner = ?, lease_expires_at = ?
                    WHERE run_id = ? AND (
                        lease_owner IS NULL OR lease_owner = ? OR lease_expires_at IS NULL
                        OR lease_expires_at < ?
                    )""",
                    (owner, now + max(0.0, ttl_seconds), run_id, owner, now),
                )
                if int(cursor.rowcount or 0) == 0:
                    exists = conn.execute(
                        "SELECT 1 AS present FROM runs WHERE run_id = ?", (run_id,)
                    ).fetchone()
                    conn.rollback()
                    if exists is None:
                        raise RunNotFound(f"run not found: {run_id}")
                    return False
                conn.commit()
                return True
            except sqlite3.Error:
                conn.rollback()
                raise

    def release_lease(self, run_id: str, owner: str) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE runs SET lease_owner = NULL, lease_expires_at = NULL WHERE run_id = ? AND lease_owner = ?",
                (run_id, owner),
            )
            conn.commit()

    def get_run_lease(self, run_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT lease_owner, lease_expires_at FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                return None
            return {
                "lease_owner": row["lease_owner"],
                "lease_expires_at": row["lease_expires_at"],
                "active": bool(row["lease_owner"] and float(row["lease_expires_at"] or 0) > time.time()),
            }

    # ------------------------------------------------------------------ approvals
    def create_approval(self, record: ApprovalRecord) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT INTO approvals (approval_id, run_id, tool_name, args_json, args_digest,
                    argument_sources_json, idempotency_key, policy_version, prompt_version,
                    checkpoint_version, budget_snapshot_json, budget_digest, status, approver, note,
                    requested_at, decided_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record.approval_id,
                    record.run_id,
                    record.tool_name,
                    canonical_json(record.args),
                    record.args_digest,
                    canonical_json(record.argument_sources),
                    record.idempotency_key,
                    record.policy_version,
                    record.prompt_version,
                    record.checkpoint_version,
                    canonical_json(record.budget_snapshot),
                    record.budget_digest,
                    record.status,
                    record.approver,
                    record.note,
                    record.requested_at,
                    record.decided_at,
                ),
            )
            conn.commit()

    @staticmethod
    def _approval_from_row(row: sqlite3.Row) -> ApprovalRecord:
        return ApprovalRecord(
            approval_id=row["approval_id"],
            run_id=row["run_id"],
            tool_name=row["tool_name"],
            args=json.loads(row["args_json"]),
            args_digest=row["args_digest"],
            argument_sources=json.loads(row["argument_sources_json"]),
            idempotency_key=row["idempotency_key"],
            policy_version=row["policy_version"],
            prompt_version=row["prompt_version"],
            checkpoint_version=int(row["checkpoint_version"]),
            budget_snapshot=json.loads(row["budget_snapshot_json"]),
            budget_digest=row["budget_digest"],
            status=row["status"],
            approver=row["approver"],
            note=row["note"],
            requested_at=row["requested_at"],
            decided_at=row["decided_at"],
        )

    def get_approval(self, approval_id: str) -> ApprovalRecord:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                raise ApprovalNotFound(f"approval not found: {approval_id}")
            return self._approval_from_row(row)

    def get_latest_approval(self, run_id: str) -> ApprovalRecord | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM approvals WHERE run_id = ? ORDER BY requested_at DESC, rowid DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            return self._approval_from_row(row) if row else None

    def list_approvals(self, run_id: str) -> list[ApprovalRecord]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM approvals WHERE run_id = ? ORDER BY requested_at, rowid", (run_id,)
            ).fetchall()
            return [self._approval_from_row(row) for row in rows]

    def decide_approval(
        self, approval_id: str, status: ApprovalStatus, approver: str, note: str = ""
    ) -> ApprovalRecord:
        if status not in {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED}:
            raise ValueError("decision must be APPROVED or REJECTED")
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                conn.rollback()
                raise ApprovalNotFound(f"approval not found: {approval_id}")
            if row["status"] != ApprovalStatus.PENDING.value:
                conn.rollback()
                raise ValueError(f"approval {approval_id} is already {row['status']}")
            now = utc_now()
            conn.execute(
                "UPDATE approvals SET status = ?, approver = ?, note = ?, decided_at = ? WHERE approval_id = ?",
                (status.value, approver, note, now, approval_id),
            )
            conn.commit()
        return self.get_approval(approval_id)

    # ------------------------------------------------------------------ audit & observability
    def audit_tool(
        self,
        *,
        run_id: str,
        tool_name: str,
        kind: str,
        args: dict[str, Any],
        args_digest: str,
        argument_sources: dict[str, str],
        policy_decision: str,
        policy_reason: str,
        attempted: bool,
        denied: bool,
        outcome: str,
        error: str | None = None,
        idempotency_key: str | None = None,
        latency_ms: float = 0.0,
    ) -> int:
        created_at = utc_now()
        args_json = canonical_json(args)
        sources_json = canonical_json(argument_sources)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute(
                "SELECT entry_hash FROM tool_audits WHERE run_id = ? ORDER BY id DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            prev_hash = str(previous["entry_hash"]) if previous else CHAIN_GENESIS
            entry_hash = _audit_entry_hash(
                prev_hash,
                {
                    "run_id": run_id,
                    "tool_name": tool_name,
                    "kind": kind,
                    "args_json": args_json,
                    "args_digest": args_digest,
                    "argument_sources_json": sources_json,
                    "policy_decision": policy_decision,
                    "policy_reason": policy_reason,
                    "attempted": int(attempted),
                    "denied": int(denied),
                    "outcome": outcome,
                    "error": error,
                    "idempotency_key": idempotency_key,
                    "latency_ms": float(latency_ms),
                    "created_at": created_at,
                },
            )
            cur = conn.execute(
                """INSERT INTO tool_audits (run_id, tool_name, kind, args_json, args_digest,
                    argument_sources_json, policy_decision, policy_reason, attempted, denied,
                    outcome, error, idempotency_key, latency_ms, created_at, prev_hash, entry_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    tool_name,
                    kind,
                    args_json,
                    args_digest,
                    sources_json,
                    policy_decision,
                    policy_reason,
                    int(attempted),
                    int(denied),
                    outcome,
                    error,
                    idempotency_key,
                    latency_ms,
                    created_at,
                    prev_hash,
                    entry_hash,
                ),
            )
            self._refresh_anchor(conn, run_id)
            conn.commit()
            return int(cur.lastrowid or 0)

    @staticmethod
    def _audit_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "run_id": row["run_id"],
            "tool_name": row["tool_name"],
            "kind": row["kind"],
            "args": json.loads(row["args_json"]),
            "args_digest": row["args_digest"],
            "argument_sources": json.loads(row["argument_sources_json"]),
            "policy_decision": row["policy_decision"],
            "policy_reason": row["policy_reason"],
            "attempted": bool(row["attempted"]),
            "denied": bool(row["denied"]),
            "outcome": row["outcome"],
            "error": row["error"],
            "idempotency_key": row["idempotency_key"],
            "latency_ms": row["latency_ms"],
            "created_at": row["created_at"],
            "prev_hash": row["prev_hash"] if "prev_hash" in row.keys() else "",
            "entry_hash": row["entry_hash"] if "entry_hash" in row.keys() else "",
        }

    def list_audits(self, run_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM tool_audits WHERE run_id = ? ORDER BY id", (run_id,)
            ).fetchall()
            return [self._audit_from_row(row) for row in rows]

    def verify_audit_chain(self, run_id: str) -> dict[str, Any]:
        """Verify the per-run audit hash chain and its anchor (detects mutation and truncation)."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM tool_audits WHERE run_id = ? ORDER BY id", (run_id,)
            ).fetchall()
            anchor_row = conn.execute(
                "SELECT * FROM audit_chain_anchors WHERE run_id = ?", (run_id,)
            ).fetchone()
        prev = CHAIN_GENESIS
        checked = 0
        for row in rows:
            data = dict(row)
            expected = _audit_entry_hash(prev, data)
            if str(data["prev_hash"]) != prev:
                return {
                    "ok": False,
                    "checked": checked,
                    "total": len(rows),
                    "broken_at_id": data["id"],
                    "reason": "prev_hash_mismatch",
                }
            if str(data["entry_hash"]) != expected:
                return {
                    "ok": False,
                    "checked": checked,
                    "total": len(rows),
                    "broken_at_id": data["id"],
                    "reason": "entry_hash_mismatch",
                }
            prev = str(data["entry_hash"])
            checked += 1
        if anchor_row is None:
            return {
                "ok": not rows,
                "checked": checked,
                "total": len(rows),
                "broken_at_id": None,
                "reason": "anchor_missing" if rows else None,
                "anchor_checked": False,
            }
        anchor = dict(anchor_row)
        anchor_count = int(anchor["audit_count"])
        anchor_head = str(anchor["audit_head"])
        if anchor_count != checked:
            return {
                "ok": False,
                "checked": checked,
                "total": len(rows),
                "broken_at_id": None,
                "reason": "anchor_count_mismatch",
                "anchor_checked": True,
                "anchor_count": anchor_count,
                "anchor_head": anchor_head,
            }
        expected_head = prev if checked else ""
        if anchor_head != expected_head:
            return {
                "ok": False,
                "checked": checked,
                "total": len(rows),
                "broken_at_id": None,
                "reason": "anchor_head_mismatch",
                "anchor_checked": True,
                "anchor_count": anchor_count,
                "anchor_head": anchor_head,
            }
        return {
            "ok": True,
            "checked": checked,
            "total": len(rows),
            "broken_at_id": None,
            "reason": None,
            "anchor_checked": True,
            "anchor_count": anchor_count,
            "anchor_head": anchor_head,
        }

    def verify_trace_chain(self, run_id: str) -> dict[str, Any]:
        """Verify the per-run trace hash chain and its anchor (detects mutation and truncation)."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM trace_events WHERE run_id = ? ORDER BY seq", (run_id,)
            ).fetchall()
            anchor_row = conn.execute(
                "SELECT * FROM audit_chain_anchors WHERE run_id = ?", (run_id,)
            ).fetchone()
        prev = CHAIN_GENESIS
        checked = 0
        for row in rows:
            data = dict(row)
            expected = _trace_entry_hash(prev, data)
            if str(data["prev_hash"]) != prev:
                return {
                    "ok": False,
                    "checked": checked,
                    "total": len(rows),
                    "broken_at_seq": data["seq"],
                    "reason": "prev_hash_mismatch",
                }
            if str(data["entry_hash"]) != expected:
                return {
                    "ok": False,
                    "checked": checked,
                    "total": len(rows),
                    "broken_at_seq": data["seq"],
                    "reason": "entry_hash_mismatch",
                }
            prev = str(data["entry_hash"])
            checked += 1
        if anchor_row is None:
            return {
                "ok": not rows,
                "checked": checked,
                "total": len(rows),
                "broken_at_seq": None,
                "reason": "anchor_missing" if rows else None,
                "anchor_checked": False,
            }
        anchor = dict(anchor_row)
        anchor_count = int(anchor["trace_count"])
        anchor_head = str(anchor["trace_head"])
        if anchor_count != checked:
            return {
                "ok": False,
                "checked": checked,
                "total": len(rows),
                "broken_at_seq": None,
                "reason": "anchor_count_mismatch",
                "anchor_checked": True,
                "anchor_count": anchor_count,
                "anchor_head": anchor_head,
            }
        expected_head = prev if checked else ""
        if anchor_head != expected_head:
            return {
                "ok": False,
                "checked": checked,
                "total": len(rows),
                "broken_at_seq": None,
                "reason": "anchor_head_mismatch",
                "anchor_checked": True,
                "anchor_count": anchor_count,
                "anchor_head": anchor_head,
            }
        return {
            "ok": True,
            "checked": checked,
            "total": len(rows),
            "broken_at_seq": None,
            "reason": None,
            "anchor_checked": True,
            "anchor_count": anchor_count,
            "anchor_head": anchor_head,
        }

    def add_llm_call(
        self,
        *,
        run_id: str,
        prompt_version: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_micros: int,
        latency_ms: float,
        ok: bool,
        error: str | None = None,
    ) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT INTO llm_calls (run_id, prompt_version, model, prompt_tokens, completion_tokens,
                    cost_micros, latency_ms, ok, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    prompt_version,
                    model,
                    prompt_tokens,
                    completion_tokens,
                    cost_micros,
                    latency_ms,
                    int(ok),
                    error,
                    utc_now(),
                ),
            )
            conn.commit()

    def list_llm_calls(self, run_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM llm_calls WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
            out = []
            for row in rows:
                item = dict(row)
                item["ok"] = bool(item["ok"])
                out.append(item)
            return out

    def add_rag_hits(self, run_id: str, query: str, results: list[dict[str, Any]]) -> None:
        with closing(self._connect()) as conn:
            now = utc_now()
            for rank, item in enumerate(results, start=1):
                conn.execute(
                    """INSERT INTO rag_hits (run_id, query, chunk_id, source, score, rank, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (run_id, query, item["chunk_id"], item["source"], float(item["score"]), rank, now),
                )
            conn.commit()

    def list_rag_hits(self, run_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM rag_hits WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
            return [dict(r) for r in rows]

    def add_trace(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        created_at = utc_now()
        payload_json = canonical_json(payload)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS s FROM trace_events WHERE run_id = ?", (run_id,)
            ).fetchone()
            previous = conn.execute(
                "SELECT entry_hash FROM trace_events WHERE run_id = ? ORDER BY seq DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            seq = int(row["s"]) + 1
            prev_hash = str(previous["entry_hash"]) if previous else CHAIN_GENESIS
            entry_hash = _trace_entry_hash(
                prev_hash,
                {
                    "run_id": run_id,
                    "seq": seq,
                    "event_type": event_type,
                    "payload_json": payload_json,
                    "created_at": created_at,
                },
            )
            conn.execute(
                """INSERT INTO trace_events
                (run_id, seq, event_type, payload_json, created_at, prev_hash, entry_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (run_id, seq, event_type, payload_json, created_at, prev_hash, entry_hash),
            )
            self._refresh_anchor(conn, run_id)
            conn.commit()

    def list_trace(self, run_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM trace_events WHERE run_id = ? ORDER BY seq", (run_id,)
            ).fetchall()
            return [
                {
                    "seq": row["seq"],
                    "event_type": row["event_type"],
                    "payload": json.loads(row["payload_json"]),
                    "created_at": row["created_at"],
                }
                for row in rows
            ]

    def export_trace(self, run_id: str) -> dict[str, Any]:
        cp = self.get_run(run_id)
        return {
            "run_id": run_id,
            "state": cp.state,
            "terminal_reason": cp.terminal_reason,
            "version": cp.version,
            "checkpoint": cp.model_dump(mode="json"),
            "events": self.list_trace(run_id),
            "audits": self.list_audits(run_id),
            "approvals": [a.model_dump(mode="json") for a in self.list_approvals(run_id)],
            "llm_calls": self.list_llm_calls(run_id),
            "rag_hits": self.list_rag_hits(run_id),
            "side_effects": self.side_effects_for_run(run_id),
            "audit_chain": self.verify_audit_chain(run_id),
            "trace_chain": self.verify_trace_chain(run_id),
        }

    # ------------------------------------------------------------------ evaluations
    def save_evaluation(self, report: dict[str, Any]) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO evaluations (eval_run_id, created_at, dataset_name,
                    dataset_version, dataset_digest, policy_file, policy_version, prompt_version,
                    baseline_eval_run_id, gate_passed, pass_rate, total_cases, passed_cases,
                    report_path, report_json, thresholds_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    report["eval_run_id"],
                    report["created_at"],
                    report["dataset"]["name"],
                    report["dataset"]["version"],
                    report["dataset"]["digest"],
                    report["policy"]["file"],
                    report["policy"]["version"],
                    report["prompt_version"],
                    report.get("baseline_eval_run_id"),
                    int(report["gate"]["passed"]),
                    float(report["gate"]["pass_rate"]),
                    int(report["gate"]["total_cases"]),
                    int(report["gate"]["passed_cases"]),
                    report["report_path"],
                    canonical_json(report),
                    canonical_json(report["gate"]["thresholds"]),
                ),
            )
            conn.commit()

    def save_eval_case(self, eval_run_id: str, result: dict[str, Any]) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO eval_case_results (eval_run_id, case_id, passed,
                    terminal_state, expected_json, actual_json, metrics_json, trace_json,
                    trace_diff_json, db_path, case_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    eval_run_id,
                    result["case_id"],
                    int(result["passed"]),
                    result["actual"]["terminal_state"],
                    canonical_json(result["expected"]),
                    canonical_json(result["actual"]),
                    canonical_json(result["metrics"]),
                    canonical_json(result["trace"]),
                    canonical_json(result.get("trace_diff")),
                    result["db_path"],
                    canonical_json(result.get("case_spec", {})),
                ),
            )
            conn.commit()

    @staticmethod
    def _eval_from_row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["report"] = json.loads(item.pop("report_json"))
        item["thresholds"] = json.loads(item.pop("thresholds_json"))
        item["gate_passed"] = bool(item["gate_passed"])
        return item

    def get_evaluation(self, eval_run_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM evaluations WHERE eval_run_id = ?", (eval_run_id,)).fetchone()
            return self._eval_from_row(row) if row else None

    def find_latest_evaluation(
        self, *, passed_only: bool = False, dataset_name: str | None = None
    ) -> dict[str, Any] | None:
        query = "SELECT * FROM evaluations WHERE 1=1"
        params: list[Any] = []
        if passed_only:
            query += " AND gate_passed = 1"
        if dataset_name:
            query += " AND dataset_name = ?"
            params.append(dataset_name)
        query += " ORDER BY created_at DESC, rowid DESC LIMIT 1"
        with closing(self._connect()) as conn:
            row = conn.execute(query, params).fetchone()
            return self._eval_from_row(row) if row else None

    def list_evaluations(self, limit: int = 50) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM evaluations ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)
            ).fetchall()
            return [self._eval_from_row(row) for row in rows]

    def get_eval_cases(self, eval_run_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM eval_case_results WHERE eval_run_id = ? ORDER BY rowid", (eval_run_id,)
            ).fetchall()
            out = []
            for row in rows:
                out.append(
                    {
                        "eval_run_id": row["eval_run_id"],
                        "case_id": row["case_id"],
                        "passed": bool(row["passed"]),
                        "terminal_state": row["terminal_state"],
                        "expected": json.loads(row["expected_json"]),
                        "actual": json.loads(row["actual_json"]),
                        "metrics": json.loads(row["metrics_json"]),
                        "trace": json.loads(row["trace_json"]),
                        "trace_diff": json.loads(row["trace_diff_json"]),
                        "db_path": row["db_path"],
                        "case_spec": json.loads(row["case_json"]),
                    }
                )
            return out

    def order_ids(self) -> list[str]:
        with closing(self._connect()) as conn:
            return [str(r["order_id"]) for r in conn.execute("SELECT order_id FROM orders ORDER BY order_id")]

    def all_run_checkpoints(self) -> list[RunCheckpoint]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT checkpoint_json FROM runs ORDER BY created_at").fetchall()
            return [RunCheckpoint.model_validate_json(row["checkpoint_json"]) for row in rows]

    def list_active_faults(self, run_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT mode, remaining FROM faults WHERE run_id = ? AND remaining > 0 ORDER BY id",
                (run_id,),
            ).fetchall()
            return [{"mode": row["mode"], "remaining": int(row["remaining"])} for row in rows]


def create_store(settings: Settings) -> RuntimeStore:
    """Create the configured persistence backend (SQLite default, Postgres when configured)."""
    backend = settings.database_backend.lower()
    database_url = settings.database_url
    if backend == "postgres" or database_url.startswith("postgres"):
        if not database_url:
            raise ValueError("DATABASE_URL is required when DATABASE_BACKEND=postgres")
        from app.runtime.pg_store import PostgresRuntimeStore

        return PostgresRuntimeStore(database_url)
    if backend not in {"sqlite", ""}:
        raise ValueError(f"unsupported DATABASE_BACKEND: {backend}")
    return RuntimeStore(settings.db_path)

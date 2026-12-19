from __future__ import annotations

from contextlib import closing

from app.config import parse_api_keys
from tests.conftest import make_close_request


def test_parse_api_keys_accepts_key_role_name_and_rejects_malformed() -> None:
    assert parse_api_keys("k1:admin:alice,k2:viewer:bob") == {"k1": "admin:alice", "k2": "viewer:bob"}
    try:
        parse_api_keys("bad-entry")
    except ValueError as exc:
        assert "key:role:name" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("malformed API_KEYS entry should fail")


def test_audit_and_trace_hash_chains_detect_tampering(engine, store) -> None:
    cp = engine.run_request(make_close_request())
    assert cp.state == "FAILED"
    audit_ok = store.verify_audit_chain(cp.run_id)
    trace_ok = store.verify_trace_chain(cp.run_id)
    assert audit_ok["ok"] is True and audit_ok["checked"] >= 2
    assert trace_ok["ok"] is True and trace_ok["checked"] >= 3
    audits = store.list_audits(cp.run_id)
    assert audits[0]["prev_hash"] == "0" * 64
    assert audits[1]["prev_hash"] == audits[0]["entry_hash"]

    with closing(store._connect()) as conn:  # noqa: SLF001 - simulate an application-level tamper
        conn.execute(
            "UPDATE tool_audits SET policy_decision = 'ALLOW' WHERE run_id = ? AND tool_name = 'ticket.close'",
            (cp.run_id,),
        )
        conn.commit()
    broken = store.verify_audit_chain(cp.run_id)
    assert broken["ok"] is False
    assert broken["reason"] == "entry_hash_mismatch"
    assert broken["broken_at_id"] == audits[-1]["id"]

    with closing(store._connect()) as conn:  # noqa: SLF001 - simulate an application-level tamper
        conn.execute(
            "UPDATE trace_events SET payload_json = '{}' WHERE run_id = ? AND seq = 1",
            (cp.run_id,),
        )
        conn.commit()
    broken_trace = store.verify_trace_chain(cp.run_id)
    assert broken_trace["ok"] is False
    assert broken_trace["reason"] == "entry_hash_mismatch"
    assert broken_trace["broken_at_seq"] == 1


def test_audit_and_trace_anchors_detect_truncation(engine, store) -> None:
    cp = engine.run_request(make_close_request())
    good = store.verify_audit_chain(cp.run_id)
    good_trace = store.verify_trace_chain(cp.run_id)
    assert good["ok"] is True and good["anchor_checked"] is True
    assert good_trace["ok"] is True and good_trace["anchor_checked"] is True

    audits = store.list_audits(cp.run_id)
    with closing(store._connect()) as conn:  # noqa: SLF001 - simulate deleting the chain tail
        conn.execute("DELETE FROM tool_audits WHERE id = ?", (audits[-1]["id"],))
        conn.commit()
    truncated = store.verify_audit_chain(cp.run_id)
    assert truncated["ok"] is False
    assert truncated["reason"] == "anchor_count_mismatch"
    assert truncated["anchor_count"] == len(audits)
    assert truncated["checked"] == len(audits) - 1

    with closing(store._connect()) as conn:  # noqa: SLF001 - simulate deleting the trace tail
        last = conn.execute(
            "SELECT seq FROM trace_events WHERE run_id = ? ORDER BY seq DESC LIMIT 1",
            (cp.run_id,),
        ).fetchone()
        conn.execute(
            "DELETE FROM trace_events WHERE run_id = ? AND seq = ?", (cp.run_id, last["seq"])
        )
        conn.commit()
    truncated_trace = store.verify_trace_chain(cp.run_id)
    assert truncated_trace["ok"] is False
    assert truncated_trace["reason"] == "anchor_count_mismatch"

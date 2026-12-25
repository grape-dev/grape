import re
import sqlite3
import threading

import src.domains.mgmt.schema_ddl as mgmt_ddl
from src.domains.mgmt.auth import audit as audit_mod

EVENTS = ("knowledge_entry_create", "knowledge_entry_delete")


def test_event_types_registered():
    for ev in EVENTS:
        assert ev in audit_mod.EVENT_TYPES, (
            f"{ev} 未登记进 audit.py EVENT_TYPES：log_audit 会 warning 后 return，审计行不落库")


def test_call_sites_use_registered_events():
    src = open("src/domains/mgmt/routes/knowledge.py", encoding="utf-8").read()
    for ev in EVENTS:
        assert f'log_audit("{ev}"' in src, f"knowledge.py 缺少 {ev} 审计调用"


def _sqlite_audit_db(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "audit.db"))
    conn.executescript(mgmt_ddl._AUDIT_LOGS_DDL)
    return conn


def test_audit_rows_are_written(tmp_path, monkeypatch):
    conn = _sqlite_audit_db(tmp_path)
    monkeypatch.setattr(audit_mod, "db", conn, raising=False)
    monkeypatch.setattr(audit_mod, "db_lock", threading.RLock(), raising=False)

    audit_mod.log_audit("knowledge_entry_create", user_id="u1", operator_id="u1",
                        detail={"knowledge_id": 11, "repo_key": "gitcode:a/b",
                                "source": "agent", "session_key": "tk_x"})
    audit_mod.log_audit("knowledge_entry_delete", user_id="u1", operator_id="u1",
                        detail={"knowledge_id": 11, "repo_key": "gitcode:a/b",
                                "source": "agent"})

    rows = conn.execute(
        "SELECT event_type, detail FROM audit_logs ORDER BY seq").fetchall()
    types = [r[0] for r in rows]
    assert types == list(EVENTS), f"审计行未按预期落库: {types}"
    assert "knowledge_id" in rows[0][1] and "repo_key" in rows[0][1]
    chained = conn.execute(
        "SELECT prev_hash FROM audit_logs WHERE seq=(SELECT MAX(seq) FROM audit_logs)").fetchone()
    assert chained and chained[0], "审计哈希链断开（prev_hash 为空）"

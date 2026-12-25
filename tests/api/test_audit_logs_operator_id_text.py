import re
import sqlite3

import src.api.db_setup as db_setup
import src.domains.mgmt.schema_ddl as mgmt_ddl
from src.domains.mgmt.auth import audit as audit_mod


def test_ddl_operator_id_is_text():
    ddl = mgmt_ddl._AUDIT_LOGS_DDL
    m = re.search(r"operator_id\s+(\w+)", ddl)
    assert m, "operator_id column missing from _AUDIT_LOGS_DDL"
    assert m.group(1).upper() == "TEXT", (
        f"audit_logs.operator_id must be TEXT (uuid operator ids), got {m.group(1)}")


def test_migration_registered():
    versions = {getattr(e, "version", None) or e.get("version")
                for e in getattr(db_setup, "MIGRATIONS", [])
                } if hasattr(db_setup, "MIGRATIONS") else None
    if versions is None:
        src = open(db_setup.__file__, encoding="utf-8").read()
        assert '"202611170042"' in src, "migration 202611170042 not registered"
        assert 'name="audit-logs-operator-id-text"' in src
        assert "refuse to stamp" in src, "G-01 幂等自检（不盖章 raise）不得删"
        return
    assert "202611170042" in versions


def test_log_audit_uuid_operator_id_end_to_end(tmp_path, monkeypatch):
    conn = sqlite3.connect(str(tmp_path / "audit.db"))
    conn.executescript(mgmt_ddl._AUDIT_LOGS_DDL)
    monkeypatch.setattr(audit_mod, "db", conn, raising=False)
    import threading
    monkeypatch.setattr(audit_mod, "db_lock", threading.RLock(), raising=False)

    audit_mod.log_audit(
        "scene_pin", operator_id="89f6c325-ca67-4490-ab6e-06754f66e6c7",
        detail={"scene_id": "s1", "pinned": True})

    rows = conn.execute(
        "SELECT event_type, operator_id, detail FROM audit_logs "
        "WHERE event_type='scene_pin'").fetchall()
    assert len(rows) == 1, "scene_pin audit row silently dropped (log_audit except swallow)"
    assert rows[0][1] == "89f6c325-ca67-4490-ab6e-06754f66e6c7"

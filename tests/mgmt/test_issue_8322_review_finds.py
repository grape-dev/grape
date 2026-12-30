
from src.domains.mgmt.user import hosting_repair as HR
import sqlite3
import uuid

import pytest

from src.domains.mgmt.audit.store import AuditStore, ensure_schema
from src.kernel.audit.model import AuditEvent


def _store(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "audit.db"), check_same_thread=False)
    ensure_schema(conn, "sqlite")
    return conn, AuditStore(conn, dialect="sqlite")


def test_write_batch_empty_pending_ends_sqlite_transaction(tmp_path):
    conn, store = _store(tmp_path)
    event = AuditEvent(event_type="http_write", route="/api/dup",
                       method="POST", domain="mgmt", event_uid=uuid.uuid4().hex)
    assert store.write_batch([event]) == (1, 0)
    assert store.write_batch([event]) == (0, 1)
    assert conn.in_transaction is False


def test_replay_spool_all_duplicates_ends_sqlite_transaction(tmp_path):
    conn, store = _store(tmp_path)
    event = AuditEvent(event_type="http_write", route="/api/replay-dup",
                       method="POST", domain="mgmt", event_uid=uuid.uuid4().hex)
    assert store.write_batch([event]) == (1, 0)
    store._spool_dir = str(tmp_path / "spool")
    store._spool(store._prepare_event(event))
    assert store.replay_spool() == 1
    assert conn.in_transaction is False


def test_backfill_apply_keeps_committed_batch_rollback_on_failure(tmp_path):
    from scripts.issue_8322_host_backfill_apply import apply_plan

    db_path = str(tmp_path / "mr.db")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE managed_repos (repo_key TEXT PRIMARY KEY, "
                 "host_user_id TEXT DEFAULT '')")
    conn.execute("INSERT INTO managed_repos (repo_key, host_user_id) "
                 "VALUES ('gitcode:o/a','')")
    conn.execute("INSERT INTO managed_repos (repo_key, host_user_id) "
                 "VALUES ('gitcode:o/b','')")
    conn.execute("CREATE TRIGGER fail_b BEFORE UPDATE ON managed_repos "
                 "WHEN NEW.repo_key='gitcode:o/b' "
                 "BEGIN SELECT RAISE(ABORT,'boom'); END")
    conn.commit()
    report = {"items": [
        {"repo_key": "gitcode:o/a", "proposed_update": {"host_user_id": "u1"}},
        {"repo_key": "gitcode:o/b", "proposed_update": {"host_user_id": "u2"}},
    ]}
    rollback_path = tmp_path / "rollback.sql"
    with pytest.raises(sqlite3.IntegrityError):
        apply_plan(conn, report, batch_size=1, apply=True,
                   rollback_path=str(rollback_path))
    rows = dict(conn.execute("SELECT repo_key, host_user_id FROM managed_repos"))
    assert rows == {"gitcode:o/a": "u1", "gitcode:o/b": ""}
    rollback = rollback_path.read_text(encoding="utf-8")
    assert "SET host_user_id='' WHERE repo_key='gitcode:o/a'" in rollback
    assert "gitcode:o/b" not in rollback
    conn.close()


def test_user_repos_schema_probe_error_raises(monkeypatch):
    from src.kernel import ddl_safety
    from src.domains.mgmt.user import db as udb

    monkeypatch.setattr(ddl_safety, "table_columns_probe",
                        lambda _c, _t: (set(), "db down"))
    with pytest.raises(RuntimeError, match="schema probe failed"):
        udb._user_repos_has_snapshot_columns(object())


def test_require_repair_hosting_allows_orphan_claim_without_repo_access(monkeypatch):
    from fastapi import HTTPException
    from src.api import deps
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user import db as mgmt_db

    monkeypatch.setattr(deps, "check_repo_access",
                        lambda *a, **k: (_ for _ in ()).throw(
                            HTTPException(status_code=403, detail="no repo access")))
    monkeypatch.setattr(deps, "check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(mgmt_db, "managed_repo_exists", lambda rk: True)
    monkeypatch.setattr(HR, "can_repair_hosting",
                        lambda *a, **k: {"allowed": False,
                                         "reason_code": "REPO_UNOWNED_REQUIRES_CLAIM",
                                         "host_user_id": ""})
    monkeypatch.setattr(HR, "can_claim_orphan_hosting",
                        lambda *a, **k: {"allowed": True,
                                         "allowed_actions": ["claim", "rehost"],
                                         "reason_code": "ORPHAN_UPSTREAM_ADMIN"})
    out = R._require_repair_hosting({"id": "u1"}, "gitcode:o/r",
                                    "重新托管", allow_claim=True, api_token="tok")
    assert out["allowed"] is True
    assert out["reason_code"] == "ORPHAN_UPSTREAM_ADMIN"


def test_repair_host_unowned_without_repo_access_returns_specific_claim_error(monkeypatch):
    import pytest
    from fastapi import HTTPException
    from src.api import deps
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user import db as mgmt_db

    monkeypatch.setattr(deps, "check_repo_access",
                        lambda *a, **k: (_ for _ in ()).throw(
                            HTTPException(status_code=403, detail="no repo access")))
    monkeypatch.setattr(deps, "check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(mgmt_db, "managed_repo_exists", lambda rk: False)
    monkeypatch.setattr(HR, "can_repair_hosting",
                        lambda *a, **k: {"allowed": False,
                                         "reason_code": "REPO_UNOWNED_REQUIRES_CLAIM",
                                         "host_user_id": ""})
    with pytest.raises(HTTPException) as ei:
        R._require_repair_hosting({"id": "u1"}, "gitcode:o/r",
                                  "修复托管", allow_claim=False, api_token="tok")
    assert ei.value.status_code == 403
    assert ei.value.detail.get("error_code") == "REPO_UNOWNED_REQUIRES_CLAIM"
    assert ei.value.detail.get("required_action") == "claim"


def test_owner_facts_reject_org_repo_mismatch_and_non_member(monkeypatch):
    from src.domains.mgmt.user import org_db, webhook_alignment as align

    facts = align._owner_facts_from_maps(
        "gitcode:o/r", "u1", "org1",
        owner_info={"org_repo_owner": "other", "org_repo_name": "repo"},
        mapped_ids=["org1"])
    assert facts["cross_org"] is True
    monkeypatch.setattr(org_db, "get_member_role", lambda uid, oid: "")
    monkeypatch.setattr(org_db, "get_org_owner_info", lambda oid: {})
    monkeypatch.setattr(org_db, "get_org_ids_by_repo_key", lambda rk, **_k: ["org1"])
    facts2 = align._row_owner_facts({
        "repo_key": "gitcode:o/r", "host_user_id": "u1", "org_id": "org1"})
    assert facts2["owner_known"] is True
    assert facts2["cross_org"] is True

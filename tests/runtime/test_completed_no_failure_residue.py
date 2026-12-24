"""completed 行读侧口径：completed 优先，失败归因只对 failed/terminated 有效。

devbox 全链实测：任务晚到 complete 后事件 status=completed，但行上仍挂着
failure_info(EngineStartFailure)/error_kind/exit_code=1；UI 事件详情、Issue 列表、
统计 finish_reason 与 QA 闸门都会把已完成任务显示成失败态。这里覆盖读侧口径：

- event detail（UI）completed 行不再回显失败归因，只保留完成证据类字段；
- failed 行仍必须回显完整失败归因（零回归）；
- QA 闸门的读路径（find_latest_qa_event_by_pr）同样不拿 completed 行的残留下判断；
- 统计侧 finish_reason 不再被历史失败痕迹改写成 timeout/stalled。
"""
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.auth.grape_account_db import create_grape_account

OWNER, REPO = "completedresidue", "eventtest"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "completed_residue_t"
PR = "51"

client = TestClient(app)

RESIDUAL = {
    "error_type": "EngineStartFailure",
    "error_kind": "process_exit",
    "phase": "workspace",
    "message": "engine failed to start",
    "stderr": "spawn ENOENT",
    "exit_code": 1,
    "retryable": False,
    "completion_evidence": "verified",
}

_uid = None
_headers = {}


def _jwt_access_token(user_id, username):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    with db_lock:
        row = db.cursor().execute(
            "SELECT token_version FROM grape_accounts WHERE id=?", (user_id,)).fetchone()
    return create_access_token(user_id, username, row[0] if row else 0)


def setup_module():
    global _uid
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT id, username FROM grape_accounts WHERE username=?",
                        (USERNAME,)).fetchone()
        if row:
            _uid = {"id": row[0], "username": row[1]}
        else:
            acct = create_grape_account(USERNAME, email="", password="pw123",
                                        nickname=USERNAME, email_verified=True)
            assert acct, "create test user failed"
            _uid = {"id": acct["id"], "username": acct["username"]}
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join, is_admin) "
            "VALUES (?,?,1,1)", (_uid["id"], REPO_KEY))
        db.commit()
    _headers["Authorization"] = f"Bearer {_jwt_access_token(_uid['id'], _uid['username'])}"


def teardown_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO_KEY,))
        if _uid:
            c.execute("DELETE FROM user_repos WHERE user_id=?", (_uid["id"],))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid["id"],))
        db.commit()


@pytest.fixture(autouse=True)
def _clear():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _event(status, failure_info, agent_type="qa", payload=None):
    payload = payload or {"pr_number": PR, "issue_number": "9",
                          "context": "seed"}
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "summary, status, payload, result, failure_info, pr_number) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (REPO_KEY, "#9", "a2a_event", agent_type, "evt", "s", status,
             json.dumps(payload), "seed result",
             json.dumps(failure_info) if failure_info is not None else "", PR))
        seq = c.lastrowid
        db.commit()
    return seq


class TestEventReadRule:
    def test_completed_detail_hides_failure_attribution(self):
        seq = _event("completed", RESIDUAL)
        r = client.get(f"/api/events/detail/{seq}", headers=_headers)
        assert r.status_code == 200, r.text
        data = r.json()
        fi = data.get("failure_info")
        assert fi == {"completion_evidence": "verified"}, fi
        assert data.get("completion_reason") == ""

    def test_failed_detail_keeps_failure_attribution(self):
        seq = _event("failed", RESIDUAL)
        r = client.get(f"/api/events/detail/{seq}", headers=_headers)
        assert r.status_code == 200, r.text
        fi = r.json().get("failure_info") or {}
        assert fi.get("error_type") == "EngineStartFailure", fi
        assert fi.get("error_kind") == "process_exit", fi
        assert fi.get("phase") == "workspace", fi

    def test_gate_read_hides_failure_on_completed_event(self):
        from src.domains.runtime.event_store import find_latest_qa_event_by_pr
        seq = _event("completed", RESIDUAL)
        evt = find_latest_qa_event_by_pr(REPO_KEY, PR)
        assert evt.get("seq") == seq, evt
        assert evt.get("failure_info") == {"completion_evidence": "verified"}, evt

    def test_gate_read_keeps_failure_on_failed_event(self):
        from src.domains.runtime.event_store import find_latest_qa_event_by_pr
        _event("failed", RESIDUAL)
        evt = find_latest_qa_event_by_pr(REPO_KEY, PR)
        assert evt.get("failure_info", {}).get("error_kind") == "process_exit", evt


class TestStatsReadRule:
    def test_completed_finish_reason_ignores_residual_failure(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_status
        from src.domains.runtime.engine.finish_reason import terminal_fields

        stale = failure_info_for_status("completed", RESIDUAL)
        fields = terminal_fields(status="completed", exit_code=0,
                                 result="交付完成", failure_info=stale)
        assert fields["finish_reason"] == "completed", fields
        assert fields["stalled"] is False, fields

    def test_failed_finish_reason_keeps_failure(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_status
        from src.domains.runtime.engine.finish_reason import terminal_fields

        info = failure_info_for_status("failed", RESIDUAL)
        fields = terminal_fields(status="failed", exit_code=1, result="engine failed",
                                 failure_info=info)
        assert fields["finish_reason"] == "failed", fields

def test_pending_recheck_survives_parse_and_completed_filter():
    """completed 行保留 pending_recheck 完成证据标记（不能读侧丢弃）。"""
    from src.domains.runtime.agents.failure_info import (
        failure_info_for_status, parse_failure_info)

    raw = {"pending_recheck": True, "message": "old failure",
           "completion_evidence": "verified"}
    assert parse_failure_info(raw).get("pending_recheck") is True
    info = failure_info_for_status("completed", raw)
    assert info.get("pending_recheck") is True, info
    assert "message" not in info, info


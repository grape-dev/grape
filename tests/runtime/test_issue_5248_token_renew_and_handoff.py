"""Issue #5248：执行期会话 token 自愈 + 已完成节点轻量交棒回归。

覆盖验收标准：
- 快照 tk_ 即将过期时执行前同步主动轮换并回写 env_extra（不短路）；
- 已过期 token 可通过续签端点拿到新 token（无需人工从 /proc 重读）；
- 引擎重启续跑（recover-orphans 回炉）强制重铸 token；
- 级联取消后已完成节点可 next_hop / a2a-redo 轻量交棒，且不重跑本节点、不重复落产物。
"""
import asyncio
import json
import os
import time
import uuid
from unittest.mock import patch

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_5248.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.db_setup import init_database
from src.kernel.auth_sdk.auth_token import verify_session_token
from src.kernel.session_manager import db, db_lock

init_database()

REPO = "gitcode:issue5248/r"
_client = TestClient(app)


def _seed_runtime_session(agent="coding"):
    with db_lock:
        c = db.cursor()
        sid = f"i5248sess-{agent}-{uuid.uuid4().hex[:6]}"
        c.execute(
            "INSERT OR REPLACE INTO devops_agent_session (id, repo_key, agent_type, status) "
            "VALUES (?,?,?,'idle')", (sid, REPO, agent))
        name = "i5248rt-" + uuid.uuid4().hex[:6]
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, installed, "
            "healthy, status, scope, owner_id) "
            "VALUES (?,?,'0',1,1,'online','global','')", (name, name))
        rid = c.lastrowid
        db.commit()
    return sid, rid


def _enqueue(agent="coding", issue_id="#5248"):
    from src.domains.runtime.engine.service import enqueue_task
    sid, rid = _seed_runtime_session(agent)
    tid = enqueue_task(agent_session_id=sid, runtime_id=rid, prompt="p", cwd=".",
                       repo_key=REPO, agent_type=agent, env_extra={},
                       issue_id=issue_id)
    with db_lock:
        row = db.cursor().execute(
            "SELECT env_extra FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
    return tid, rid, decrypt_env_extra(row[0])["GRAPE_SESSION_TOKEN"]


def _snapshot_token(tid):
    with db_lock:
        row = db.cursor().execute(
            "SELECT env_extra FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
    return decrypt_env_extra(row[0])["GRAPE_SESSION_TOKEN"]


def _status(tid):
    with db_lock:
        row = db.cursor().execute("SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    return row[0] if row else ""


def _set_status(tid, status, **fields):
    cols = ["status=?"]
    vals = [status]
    for k, v in fields.items():
        cols.append(f"{k}=?")
        vals.append(v)
    vals.append(tid)
    with db_lock:
        db.cursor().execute(
            f"UPDATE agent_tasks SET {', '.join(cols)} WHERE id=?", tuple(vals))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM session_api_tokens WHERE repo_key=?", (REPO,))
        db.commit()
    yield


def test_sync_rotates_token_expiring_within_window():
    from src.domains.runtime.engine import service as svc
    from src.domains.mgmt.public import session_token_set_expiry

    tid, _rid, old_tok = _enqueue()
    assert session_token_set_expiry(tid, int(time.time()) + 5) >= 1
    new_tok = svc.sync_task_session_token(tid, renew_window=900)
    assert new_tok and new_tok != old_tok
    assert verify_session_token(new_tok) is not None
    assert verify_session_token(old_tok) is None, "即将过期 token 应被主动轮换作废"
    assert _snapshot_token(tid) == new_tok, "新 token 必须回写 env_extra 快照"


def test_sync_keeps_valid_token_outside_window():
    from src.domains.runtime.engine import service as svc

    tid, _rid, old_tok = _enqueue()
    same = svc.sync_task_session_token(tid, renew_window=60)
    assert same == old_tok, "有效期充足的快照 token 不得无谓轮换"


def test_renew_endpoint_recovers_expired_token():
    from src.domains.mgmt.public import session_token_set_expiry

    tid, _rid, old_tok = _enqueue()
    assert session_token_set_expiry(tid, int(time.time()) - 1) >= 1
    assert verify_session_token(old_tok) is None

    r = _client.post(f"/api/tasks/{tid}/token/renew",
                     headers={"Authorization": f"Bearer {old_tok}"})
    assert r.status_code == 200, r.text
    body = r.json()
    new_tok = body.get("token") or ""
    assert body.get("ok") is True and new_tok and new_tok != old_tok
    assert verify_session_token(new_tok) is not None
    assert verify_session_token(old_tok) is None
    assert _snapshot_token(tid) == new_tok


def test_renew_endpoint_rejects_other_task_session():
    tid, _rid, tok = _enqueue()
    other, _rid2, _other_tok = _enqueue()
    r = _client.post(f"/api/tasks/{other}/token/renew",
                     headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 403


def test_renew_endpoint_writes_audit_event():
    """MR !3138 R7 C3：token 轮换成功后必须落审计事件 task_token_renewed（detail 不含 token 值）。"""
    tid, _rid, old_tok = _enqueue()
    assert verify_session_token(old_tok) is not None
    r = _client.post(f"/api/tasks/{tid}/token/renew",
                     headers={"Authorization": f"Bearer {old_tok}"})
    assert r.status_code == 200, r.text

    from src.kernel.session_manager import db, db_lock
    with db_lock:
        row = db.cursor().execute(
            "SELECT detail FROM audit_logs WHERE event_type='task_token_renewed' "
            "AND detail LIKE ?", (f'%{tid}%',)).fetchone()
    assert row is not None, "token renew 成功后应落 task_token_renewed 审计事件"
    detail = json.loads(row[0])
    assert detail.get("task_id") == tid
    assert "token" not in detail or not detail.get("token"), "detail 不得落 token 值"
    assert detail.get("agent_type") == "coding"
    assert detail.get("expires_at")


def test_recover_orphans_reissues_token_on_engine_restart():
    from src.domains.runtime.routes.runtime import (
        runtime_recover_orphans, RecoverOrphansBody,
    )

    tid, rid, old_tok = _enqueue()
    _set_status(tid, "running", runtime_id=rid,
                started_at="2020-01-01T00:00:00+00:00",
                runtime_session_id="sess-old")
    res = runtime_recover_orphans(rid, RecoverOrphansBody(), credential_id="0")
    assert tid in res.get("recovered", [])
    assert _status(tid) == "queued"
    new_tok = _snapshot_token(tid)
    assert new_tok and new_tok != old_tok
    assert verify_session_token(new_tok) is not None
    assert verify_session_token(old_tok) is None, "重启续跑必须强制重铸，不沿用旧 token"


def test_cancelled_completed_node_next_hop_lightweight_handoff():
    tid, _rid, tok = _enqueue()
    _set_status(tid, "cancelled")
    calls = []

    def _fake_dispatch(task, hop, scene_id, transition, **kwargs):
        calls.append((task, hop, scene_id, transition, kwargs))
        return 5248

    with patch("src.domains.runtime.engine.service._create_auto_advance_a2a",
               _fake_dispatch):
        r = _client.post("/api/tasks/complete",
                         json={"result_text": "本节点已完成", "next_hop": "qa"},
                         headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("lightweight_handoff", {}).get("ok") is True
    assert body["lightweight_handoff"]["seq"] == 5248
    assert calls and calls[0][1] == "qa"
    assert calls[0][4]["payload_extra"]["lightweight_handoff"] is True
    assert _status(tid) == "cancelled", "轻量交棒不得复活/重跑本节点"


def test_next_hop_dispatch_is_idempotent_no_duplicate_event():
    from src.domains.runtime.routes.tasks import _dispatch_next_hop
    from src.domains.runtime.event_store import append_event

    tid, _rid, _tok = _enqueue()
    task = {"id": tid, "repo_key": REPO, "issue_id": "#5248",
            "agent_type": "coding", "event_seq": 0}
    _idem = f"auto:{tid}:qa"
    existing = append_event(
        repo_key=REPO, event_type="a2a_event", title="dup", issue_id="#5248",
        agent_type="qa", source="a2a", status="queued",
        payload={"issue_number": "5248"}, idempotency_key=_idem)
    assert existing > 0
    res = _dispatch_next_hop(task, "qa", source="test")
    assert res.get("ok") is True and res.get("deduplicated") is True
    assert res.get("seq") == existing, "幂等命中应返回既有事件 seq"
    with db_lock:
        n = db.cursor().execute(
            "SELECT COUNT(*) FROM events WHERE repo_key=? AND idempotency_key=?",
            (REPO, _idem)).fetchone()[0]
    assert n == 1, "轻量交棒不得重复落事件/产物"


def test_a2a_redo_allows_cancelled_source():
    from src.domains.runtime.routes.events import a2a_redo_event, A2ARedoBody
    from src.domains.runtime.event_store import append_event

    seq = append_event(repo_key=REPO, event_type="issue_comment", title="t",
                       issue_id="#5248", source="gitcode", agent_type="coding",
                       actor="u1", summary="s", payload={}, status="cancelled")
    captured = {}

    async def _fake_a2a(request, body, user):
        captured["body"] = body
        return {"status": "ok", "seq": 4242}

    with patch("src.api.deps.check_repo_access", lambda user, repo: None), \
            patch("src.domains.runtime.routes.webhook.a2a_endpoint", _fake_a2a):
        res = asyncio.run(a2a_redo_event(
            seq, A2ARedoBody(agent="qa"),
            {"id": 1, "username": "tester", "auth_type": "jwt"}))
    assert res.get("status") == "ok"
    assert captured["body"].agent == "qa"
    assert captured["body"].payload.get("issue_number") == "5248"


def test_node_work_completed_distinguishes_synthesized():
    from src.domains.runtime.engine import cascade_resume as cr
    from src.domains.runtime.event_store import append_event

    done = append_event(repo_key=REPO, event_type="a2a_event", title="t",
                        issue_id="#5248", agent_type="coding", status="completed",
                        result="real")
    synth = append_event(repo_key=REPO, event_type="a2a_event", title="t2",
                         issue_id="#5249", agent_type="coding", status="cancelled",
                         result="补偿文案")
    with db_lock:
        db.cursor().execute(
            "UPDATE events SET cascade_reason='report_missing_synthesized' WHERE seq=?",
            (synth,))
        db.commit()
    assert cr.node_work_completed(done) is True
    assert cr.node_work_completed(synth) is False, "补偿文案不算真实完成"
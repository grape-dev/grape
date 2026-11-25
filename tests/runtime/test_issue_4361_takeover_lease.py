"""Issue #4361 接管租约 + 运行代际围栏回归（被测代码：

- `src/domains/runtime/engine/takeover.py`：租约三字段、续租四路径、代际围栏；
- `src/domains/runtime/engine/sweep_takeover_lease.py`：过期回收 → 事件回落 queued →
  复用内部重派通道 → 审计落盘；
- 经 `/api/takeover/*` 驱动的是 mgmt 侧
  `src/domains/mgmt/routes/takeover.py` 的 generation 透传契约（路由只薄封装）。

覆盖验收：续租刷新（不被误杀）/ 旧代 409 stale_run 不覆盖事件 / sweeper 回收回落 /
审计落盘；并覆盖兼容（未携带 generation 不围栏）与重派失败收敛。
"""

import json
import time

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.runtime.engine import takeover as svc
from src.domains.runtime.engine import cleanup as _cleanup_mod
from src.domains.runtime.engine import sweep_takeover_lease as sweep_mod
from src.kernel.session_manager import db as _proc_db, db_lock as _proc_lock

REPO = "gitcode:lease/i4361"
USER = {"id": 1, "username": "tester", "auth_type": "api_key", "token": "x",
        "token_type": "api_key"}
ISSUE = 4361
SEQ = 9436101
TASK = "t_lease_4361"


@pytest.fixture(autouse=True)
def _bind_db():
    """绑定被测代码实际使用的连接（全树收集时模块级 db 句柄可能过期）。"""
    svc.db, svc.db_lock = _proc_db, _proc_lock
    _cleanup_mod.db, _cleanup_mod.db_lock = _proc_db, _proc_lock
    sweep_mod.db, sweep_mod.db_lock = _proc_db, _proc_lock
    yield


def _get(sql, args=()):
    with _proc_lock:
        c = _proc_db.cursor()
        c.execute(sql, args)
        return c.fetchone()


def _exec(sql, args=()):
    with _proc_lock:
        c = _proc_db.cursor()
        c.execute(sql, args)
        _proc_db.commit()


def _cleanup():
    with _proc_lock:
        c = _proc_db.cursor()
        for sql, args in (
            ("DELETE FROM takeover_sessions WHERE repo_key=?", (REPO,)),
            ("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,)),
            ("DELETE FROM events WHERE repo_key=?", (REPO,)),
            ("DELETE FROM issue WHERE repo_key=?", (REPO,)),
            ("DELETE FROM session_api_tokens WHERE session_key LIKE 'takeover:%'", ()),
            ("DELETE FROM task_messages WHERE task_id LIKE 't_lease_%'", ()),
            ("DELETE FROM meta WHERE key LIKE 'redispatch:%'", ()),
        ):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        _proc_db.commit()


def _seed(issue_number=ISSUE, task_id=TASK, seq=SEQ):
    with _proc_lock:
        c = _proc_db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, repo_key, issue_number, title, status, stage,"
            " owner_agent, scene_id, assignee) VALUES (?,?,?,?,?,?,?,?,?)",
            (1, REPO, issue_number, "租约围栏测试", "processing", "coding", "coding",
             "default", ""),
        )
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status,"
            " source, title, payload) VALUES (?,?,?,?,?,?,?,?,?)",
            (seq, REPO, "a2a_event", f"#{issue_number}", "coding", "running", "a2a", "t", "{}"),
        )
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, status, agent_type, skill, prompt,"
            " env_extra, cwd, runtime_id, event_seq, repo_key, issue_id, user_id, account,"
            " skill_files) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, f"ses_lease_{issue_number}", "running", "coding", "implementation",
             "跑起来", "{}", f"/tmp/lease-4361/{issue_number}/coding", 0, seq, REPO,
             f"#{issue_number}", 1, "", "{}"),
        )
        _proc_db.commit()


@pytest.fixture()
def client():
    _cleanup()
    app.dependency_overrides[get_current_user_or_api_key] = lambda: USER
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        _cleanup()


def _start(client) -> dict:
    r = client.post("/api/takeover/sessions", json={
        "repo_key": REPO, "issue_number": str(ISSUE), "platform": "dsh", "host": "t",
    })
    assert r.status_code == 200, r.text
    return r.json()


def _session_row():
    with _proc_lock:
        c = _proc_db.cursor()
        c.execute("SELECT * FROM takeover_sessions WHERE repo_key=? ORDER BY created_at DESC LIMIT 1",
                  (REPO,))
        return svc._row_dict(c, c.fetchone())


# ===========================================================================
# 1) 会话创建：租约三字段 + 代际单调
# ===========================================================================

def test_start_writes_lease_and_generation(client):
    _seed()
    body = _start(client)
    sid = body["takeover_id"]
    row = _get("SELECT lease_expires_at, last_heartbeat_at, generation, token_expires_at "
               "FROM takeover_sessions WHERE id=?", (sid,))
    now = int(time.time())
    lease, heartbeat, gen, tok_exp = int(row[0]), int(row[1]), int(row[2]), int(row[3])
    assert gen == 1, "首代应为 1"
    assert heartbeat >= now - 5
    assert lease > now, "租约必须落在未来"
    assert lease <= tok_exp, "租约不得越过 token 到期"
    assert lease <= heartbeat + svc.TAKEOVER_LEASE_TTL + 1


def test_generation_increments_per_event(client):
    """同 event 已有历史会话时，下一代 = MAX+1（事件维度单调）。"""
    with _proc_lock:
        c = _proc_db.cursor()
        c.execute(
            "INSERT INTO takeover_sessions (id, active_key, task_id, event_seq, repo_key,"
            " issue_id, agent_type, user_id, username, status, created_at, updated_at,"
            " generation) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("tkos_prev", None, TASK, SEQ, REPO, f"#{ISSUE}", "coding", "1", "tester",
             "finished", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", 1),
        )
        _proc_db.commit()
    assert svc.next_takeover_generation(REPO, SEQ) == 2
    assert svc.next_takeover_generation("gitcode:no/such", 1) == 1


# ===========================================================================
# 2) 续租四路径：status / progress / attach / renew
# ===========================================================================

def _force_stale_lease(sid):
    _exec("UPDATE takeover_sessions SET lease_expires_at=?, last_heartbeat_at=? WHERE id=?",
          (int(time.time()) - 600, int(time.time()) - 600, sid))


def test_status_query_renews_lease(client):
    _seed()
    sid = _start(client)["takeover_id"]
    _force_stale_lease(sid)
    r = client.get(f"/api/takeover/sessions/{sid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert int(body["lease_expires_at"]) > int(time.time())
    assert int(body["last_heartbeat_at"]) > int(time.time()) - 60
    assert int(body["generation"]) == 1


def test_progress_renews_lease(client):
    _seed()
    sid = _start(client)["takeover_id"]
    _force_stale_lease(sid)
    r = client.post(f"/api/takeover/sessions/{sid}/progress",
                    json={"messages": [{"type": "text", "content": "hi"}], "summary": "ok"})
    assert r.status_code == 200, r.text
    lease = _get("SELECT lease_expires_at FROM takeover_sessions WHERE id=?", (sid,))[0]
    assert int(lease) > int(time.time())


def test_attach_renews_lease(client):
    _seed()
    sid = _start(client)["takeover_id"]
    _force_stale_lease(sid)
    r = client.post(f"/api/takeover/sessions/{sid}/attach",
                    json={"client_session": "cs-1", "host": "t"})
    assert r.status_code == 200, r.text
    lease = _get("SELECT lease_expires_at FROM takeover_sessions WHERE id=?", (sid,))[0]
    assert int(lease) > int(time.time())


def test_renew_query_refreshes_lease(client):
    _seed()
    sid = _start(client)["takeover_id"]
    _force_stale_lease(sid)
    r = client.get(f"/api/takeover/sessions/{sid}?renew=1")
    assert r.status_code == 200, r.text
    lease = _get("SELECT lease_expires_at FROM takeover_sessions WHERE id=?", (sid,))[0]
    assert int(lease) > int(time.time())


def test_valid_lease_not_reclaimed(client):
    _seed()
    sid = _start(client)["takeover_id"]
    assert sweep_mod.sweep_expired_takeover_leases_once() == 0
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "active"


# ===========================================================================
# 3) 代际围栏：旧代 finish / progress → 409 stale_run，不覆盖事件
# ===========================================================================

def _seed_newer_generation():
    with _proc_lock:
        c = _proc_db.cursor()
        c.execute(
            "INSERT INTO takeover_sessions (id, active_key, task_id, event_seq, repo_key,"
            " issue_id, agent_type, user_id, username, status, created_at, updated_at,"
            " generation) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("tkos_newer", None, TASK, SEQ, REPO, f"#{ISSUE}", "coding", "1", "tester",
             "finished", "2026-01-02T00:00:00+00:00", "2026-01-02T00:00:00+00:00", 2),
        )
        _proc_db.commit()


def test_old_generation_finish_returns_409_and_keeps_event(client):
    _seed()
    sid = _start(client)["takeover_id"]
    _seed_newer_generation()
    r = client.post(f"/api/takeover/sessions/{sid}/finish",
                    json={"outcome": "completed", "summary": "旧代迟到写回",
                          "handoff": "none", "generation": 1})
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "stale_run"
    ev = _get("SELECT status, COALESCE(completed_at,''), COALESCE(result,'') "
              "FROM events WHERE seq=?", (SEQ,))
    assert ev[0] == "takeover", "旧代 finish 不得改写事件终态"
    assert not ev[1], "旧代 finish 不得写 completed_at"
    sess = _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0]
    assert sess == "active", "被围栏拒绝后会话保持 active（等新代处理）"


def test_old_generation_progress_returns_409(client):
    _seed()
    sid = _start(client)["takeover_id"]
    _seed_newer_generation()
    r = client.post(f"/api/takeover/sessions/{sid}/progress",
                    json={"messages": [{"type": "text", "content": "旧代进展"}], "generation": 1})
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "stale_run"
    cnt = _get("SELECT COUNT(*) FROM task_messages WHERE task_id=?", (TASK,))[0]
    assert int(cnt) == 0, "旧代 progress 不得落 task_messages"


def test_finish_without_generation_compatible(client):
    """未携带 generation（老 kit）不围栏：正常 finish 成功。"""
    _seed()
    sid = _start(client)["takeover_id"]
    _seed_newer_generation()
    r = client.post(f"/api/takeover/sessions/{sid}/finish",
                    json={"outcome": "completed", "summary": "老 kit 完成", "handoff": "none"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert _get("SELECT status FROM events WHERE seq=?", (SEQ,))[0] == "completed"


# ===========================================================================
# 4) sweeper 回收 → expired + 代际+1 + 事件回落 queued + 审计落盘 + 重派
# ===========================================================================

def test_sweeper_reclaims_expired_lease_and_audits(client, monkeypatch):
    _seed()
    sid = _start(client)["takeover_id"]
    _force_stale_lease(sid)

    dispatched = []
    monkeypatch.setattr(sweep_mod, "_redispatch_takeover_node",
                        lambda info: dispatched.append(info) or True)

    n = sweep_mod.sweep_expired_takeover_leases_once(now=int(time.time()) + 120)
    assert n == 1

    row = _get("SELECT status, active_key, generation FROM takeover_sessions WHERE id=?", (sid,))
    assert row[0] == "expired"
    assert row[1] is None
    assert int(row[2]) == 2, "回收需代际 +1（旧代迟到写入立即 stale_run）"
    assert _get("SELECT status FROM events WHERE seq=?", (SEQ,))[0] == "queued"
    assert dispatched and dispatched[0]["event_seq"] == SEQ

    # 审计落盘：admin_action + action=takeover_lease_expired，含原因/代际
    audit = _get(
        "SELECT seq, payload FROM events WHERE repo_key=? AND event_type='admin_action' "
        "ORDER BY seq DESC LIMIT 1", (REPO,))
    assert audit, "回收必须留审计事件"
    payload = json.loads(audit[1] or "{}")
    assert payload.get("action") == "takeover_lease_expired"
    assert payload.get("target_event_seq") == SEQ
    assert payload.get("takeover_id") == sid
    assert payload.get("reason")

    # 幂等：再扫一轮不再处理
    assert sweep_mod.sweep_expired_takeover_leases_once(now=int(time.time()) + 180) == 0


def test_sweeper_preserves_terminal_event(client, monkeypatch):
    """事件在回收前已被并行写终态 → 不得降级为 queued / 不得重派。"""
    _seed()
    sid = _start(client)["takeover_id"]
    _force_stale_lease(sid)
    _exec("UPDATE events SET status='completed', completed_at='2026-01-01T00:00:00+00:00' "
          "WHERE seq=?", (SEQ,))
    dispatched = []
    monkeypatch.setattr(sweep_mod, "_redispatch_takeover_node",
                        lambda info: dispatched.append(info) or True)

    assert sweep_mod.sweep_expired_takeover_leases_once(now=int(time.time()) + 120) == 1
    # 会话仍被回收（expired），但终态事件保持原样、不重派
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "expired"
    assert _get("SELECT status FROM events WHERE seq=?", (SEQ,))[0] == "completed"
    assert not dispatched


def test_sweeper_redispatch_failure_converges_event_failed(client, monkeypatch):
    _seed()
    sid = _start(client)["takeover_id"]
    _force_stale_lease(sid)

    from src.domains.runtime.routes import events as events_mod
    monkeypatch.setattr(events_mod, "redispatch_event_internal",
                        lambda seq, user: (_ for _ in ()).throw(RuntimeError("no healthy engine")))

    n = sweep_mod.sweep_expired_takeover_leases_once(now=int(time.time()) + 120)
    assert n == 1
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "expired"
    ev = _get("SELECT status, COALESCE(result,'') FROM events WHERE seq=?", (SEQ,))
    assert ev[0] == "failed", "重派失败必须收敛 failed，不留 queued 悬挂"
    assert "no healthy engine" in ev[1]
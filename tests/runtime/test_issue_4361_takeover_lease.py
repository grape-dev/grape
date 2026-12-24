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
import os
import time

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.runtime.engine import takeover as svc
from src.domains.runtime.engine import cleanup as _cleanup_mod
from src.domains.runtime.engine import sweep_takeover_lease as sweep_mod
from src.kernel.auth_sdk.auth_token import TAKEOVER_TOKEN_MAX_TTL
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

def test_start_rejects_host_mismatch(client):
    """S-6：同一会话的 host 绑定不能被另一台 host 继承。"""
    _seed()
    body = _start(client)
    assert body.get("takeover_id")
    r = client.post("/api/takeover/sessions", json={
        "repo_key": REPO, "issue_number": str(ISSUE), "platform": "dsh", "host": "other-host",
    })
    assert r.status_code == 403, r.text
    assert "host_mismatch" in r.text or "host" in r.text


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


def test_progress_auto_renews_short_token(client):
    """P1/TTL：progress 在剩余 <15min 时自动续到 now+1h，不换 token 字符串。"""
    _seed()
    sid = _start(client)["takeover_id"]
    now = int(time.time())
    issued = now - 100
    _exec("UPDATE takeover_sessions SET token_issued_at=?, token_expires_at=?, "
          "lease_expires_at=? WHERE id=?", (issued, now + 600, now + 600, sid))
    r = client.post(f"/api/takeover/sessions/{sid}/progress",
                    json={"messages": [{"type": "text", "content": "hi"}], "summary": "heartbeat"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body.get("renew") or {}).get("renewed") is True, body
    exp = int(_get("SELECT token_expires_at FROM takeover_sessions WHERE id=?", (sid,))[0])
    assert exp >= now + 3500
    assert exp <= issued + TAKEOVER_TOKEN_MAX_TTL + 2


def test_progress_does_not_renew_long_token(client):
    """P1/TTL：剩余 >15min 不续，避免每个心跳都写库。"""
    _seed()
    sid = _start(client)["takeover_id"]
    now = int(time.time())
    _exec("UPDATE takeover_sessions SET token_issued_at=?, token_expires_at=? WHERE id=?",
          (now, now + 3000, sid))
    r = client.post(f"/api/takeover/sessions/{sid}/progress",
                    json={"messages": [{"type": "text", "content": "hi"}], "summary": "ok"})
    assert r.status_code == 200, r.text
    assert (r.json().get("renew") or {}).get("renewed") is False
    exp = int(_get("SELECT token_expires_at FROM takeover_sessions WHERE id=?", (sid,))[0])
    assert exp == now + 3000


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
                        lambda seq, user, **kw: (_ for _ in ()).throw(RuntimeError("no healthy engine")))

    n = sweep_mod.sweep_expired_takeover_leases_once(now=int(time.time()) + 120)
    assert n == 1
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "expired"
    ev = _get("SELECT status, COALESCE(result,'') FROM events WHERE seq=?", (SEQ,))
    assert ev[0] == "failed", "重派失败必须收敛 failed，不留 queued 悬挂"
    assert "no healthy engine" in ev[1]

# ===========================================================================
# 5) QA 复审补强：代际围栏与写入原子（时序）/ request-finish 旧代 / 真实重派
# ===========================================================================

def _bump_generation_externally(sid, gen=2):
    """模拟 sweeper 在「入口围栏已过、收尾写入之前」把会话置 expired 且代际 +1。"""
    _exec("UPDATE takeover_sessions SET status='expired', active_key=NULL, generation=? "
          "WHERE id=?", (gen, sid))


def test_inflight_old_finish_after_sweep_does_not_overwrite_event(client):
    """时序：入口围栏已过（旧代 gen=1），sweeper 抢先置 expired+gen=2。

    `_claim_finish_slot` 在写事件前重新读会话并复核代际 → 409 stale_run，事件不被覆盖。
    这里直接驱动收尾抢占点，复现 QA 指出的「过围栏之后、写库之前」竞态。
    """
    _seed()
    sid = _start(client)["takeover_id"]
    stale_snapshot = _session_row()          # 入口围栏时读到的 gen=1 快照
    assert int(stale_snapshot["generation"]) == 1
    _bump_generation_externally(sid, gen=2)  # sweeper 抢占

    with pytest.raises(svc.TakeoverError) as _ei:
        svc._claim_finish_slot(stale_snapshot, 1)
    assert _ei.value.status == 409
    assert _ei.value.code == "stale_run"
    # 事件仍保持 takeover：收尾抢占失败时绝不写终态
    ev = _get("SELECT status, COALESCE(completed_at,'') FROM events WHERE seq=?", (SEQ,))
    assert ev[0] == "takeover"
    assert not ev[1]
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "expired"


def test_claim_finish_slot_wins_and_blocks_sweeper(client):
    """时序反向：收尾抢占成功（status=finished）后，sweeper 不得再回收该会话。"""
    _seed()
    sid = _start(client)["takeover_id"]
    _force_stale_lease(sid)
    claimed = svc._claim_finish_slot(_session_row(), 1)
    assert claimed["id"] == sid
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "finished"
    assert sweep_mod.sweep_expired_takeover_leases_once(now=int(time.time()) + 120) == 0


def test_old_generation_request_finish_returns_409(client):
    """旧代 request-finish（提交完成内容）同样被 409 stale_run 拒收，不落 summary。"""
    _seed()
    sid = _start(client)["takeover_id"]
    _seed_newer_generation()
    r = client.post(f"/api/takeover/sessions/{sid}/request-finish",
                    json={"summary": "旧代完成申请", "generation": 1})
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "stale_run"
    summary = _get("SELECT COALESCE(summary,'') FROM takeover_sessions WHERE id=?", (sid,))[0]
    assert not summary, "旧代 request-finish 不得写 summary"


def _seed_runtime():
    """种一个健康 runtime + devops_agent_session，供真实内部重派通道解析路由。"""
    with _proc_lock:
        c = _proc_db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name='lease-cred'")
        c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
                  "owner_name, status) VALUES ('hlease','lease-cred','lease-dev','global',"
                  "'tester','active')")
        cid = c.lastrowid
        c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, status, "
                  "last_seen_at, scope, owner_id, installed, healthy) VALUES "
                  "('opencode','opencode',?, 'online', datetime('now'), 'global', '', 1, 1)",
                  (cid,))
        rid = c.lastrowid
        c.execute("INSERT OR REPLACE INTO devops_agent_session "
                  "(id, repo_key, agent_type, runtime_id, status) "
                  "VALUES ('lease-sess',?, 'coding',?,'idle')", (REPO, rid))
        c.execute("INSERT OR REPLACE INTO issue_agent_session "
                  "(id, repo_key, agent_type, issue_id, runtime_session_id, status) "
                  "VALUES ('iss-lease',?, 'coding',?,'','idle')", (REPO, f"#{ISSUE}"))
        _proc_db.commit()
        return rid


def _cleanup_runtime():
    with _proc_lock:
        c = _proc_db.cursor()
        for sql in (
            "DELETE FROM devops_agent_session WHERE id='lease-sess'",
            "DELETE FROM issue_agent_session WHERE id='iss-lease'",
            "DELETE FROM agent_runtimes WHERE credential_id IN "
            "(SELECT id FROM runtime_credentials WHERE name='lease-cred')",
            "DELETE FROM runtime_credentials WHERE name='lease-cred'",
        ):
            try:
                c.execute(sql)
            except Exception:
                pass
        _proc_db.commit()


def test_sweeper_real_redispatch_creates_new_task(client):
    """不 mock 内部重派通道：真实走 redispatch_event_internal，验证「回落重派不悬挂」。

    覆盖 QA 指出的「重派核心路径未被真实执行」缺口：sweeper 回收后事件回到可执行状态，
    并落一条真实的新 agent_task（旧任务被重派取消/替换），同时回收+重派审计都在。
    """
    # Issue #4443（weekly-13 新增）派发前置空候选闸门与本用例正交：测试环境不注册
    # 引擎，结构性空候选会把重派新任务立即判 failed，掩盖「重派是否落库」这一被测
    # 断言。本用例只验证 sweeper→redispatch 通道，故显式关闭该闸（生产有引擎时
    # 闸不会命中 takeover 重派；闸与 take 交的交互由 #4443 自带用例覆盖）。
    os.environ["QUEUE_STARVED_GATE"] = "0"
    _seed()
    _seed_runtime()
    try:
        sid = _start(client)["takeover_id"]
        _force_stale_lease(sid)
        n = sweep_mod.sweep_expired_takeover_leases_once(now=int(time.time()) + 120)
        assert n == 1
        assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "expired"
        # 事件不得停留在 takeover：已被内部通道重派（running/queued）
        ev = _get("SELECT status, COALESCE(result,'') FROM events WHERE seq=?", (SEQ,))
        assert ev[0] in ("running", "queued", "dispatched"), ev
        # 真实重派创建了新任务（不是原来被接管的 TASK）
        new_cnt = _get("SELECT COUNT(*) FROM agent_tasks WHERE event_seq=? AND id<>?",
                       (SEQ, TASK))[0]
        assert int(new_cnt) >= 1, "内部重派应创建新任务"
        # 审计：回收 + 重派两条 admin_action 都可查
        acts = []
        with _proc_lock:
            c = _proc_db.cursor()
            c.execute("SELECT payload FROM events WHERE repo_key=? AND event_type='admin_action' "
                      "ORDER BY seq ASC", (REPO,))
            for (p,) in c.fetchall():
                try:
                    acts.append(json.loads(p or "{}").get("action"))
                except Exception:
                    pass
        assert "takeover_lease_expired" in acts
        assert "redispatch" in acts or "redispatch_failed" in acts
    finally:
        _cleanup_runtime()


# ===========================================================================
# 6) QA 第二轮复审修复回归（Standards#1 commit 惯用法 / Spec#2 kill 半状态收敛）
# ===========================================================================

def test_sweeper_uses_cleanup_commit_idiom():
    """Standards#1：sweeper 提交一律走 cleanup._commit()，禁用 c.connection.commit()。

    legacy 单库 MySQL 下 MySQLCompatCursor 无 .connection 属性，AttributeError 被
    except 吞掉 = 条件 UPDATE 从未显式提交（#4303 同类缺陷）。源级守卫防复发。
    """
    import inspect

    src = inspect.getsource(sweep_mod)
    assert "c.connection.commit" not in src, \
        "sweeper 禁止 c.connection.commit()（MySQLCompatCursor 无 .connection 属性）"
    assert "_commit()" in src, "提交必须走 cleanup._commit() 惯用法"
    # 引用一致性：_commit 必须来自 cleanup（own 模式短路 / legacy 模式 db_lock 重入提交）
    assert sweep_mod._commit is _cleanup_mod._commit


def test_idempotent_finish_backfills_event_terminal_after_kill_half_state(client):
    """Spec#2：kill 半状态（session=finished + event 非终态）由幂等 finish 收敛。

    进程在 _claim_finish_slot 落下 finished 之后、事件终态写入之前被 kill：
    sweeper 只扫 active 不回收 finished，重复 finish 必须先补写事件终态再补派发，
    不许只走 _retry_handoff 派发下一节点而让当前事件永久悬挂。
    """
    _seed()
    sid = _start(client)["takeover_id"]
    # 模拟 kill 半状态：收尾抢占已落（finished），事件终态未写
    svc._claim_finish_slot(_session_row(), 1)
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "finished"
    ev = _get("SELECT status FROM events WHERE seq=?", (SEQ,))[0]
    assert ev in ("takeover", "running", "queued", "dispatched"), ev

    # sweeper 不回收 finished 会话（只扫 active）
    assert sweep_mod.sweep_expired_takeover_leases_once(now=int(time.time()) + 120) == 0
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "finished"

    # 幂等重复 finish（handoff=none：无补派发，验证纯补写路径）
    r = client.post(f"/api/takeover/sessions/{sid}/finish",
                    json={"outcome": "completed", "summary": "kill 后重试收尾",
                          "handoff": "none"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body.get("event_terminal_backfill") == "written", body
    assert not body.get("partial"), body
    ev = _get("SELECT status, COALESCE(result,''), COALESCE(completed_at,'') "
              "FROM events WHERE seq=?", (SEQ,))
    assert ev[0] == "completed", "半状态必须被补写事件终态"
    assert "kill 后重试收尾" in ev[1]
    assert ev[2], "终态 ⇒ completed_at 非空不变量"


def test_idempotent_finish_backfills_terminal_then_retries_handoff(client, monkeypatch):
    """Spec#2（补派发路径）：半状态 + handoff=a2a → 先补写终态、再补派发。"""
    _seed()
    sid = _start(client)["takeover_id"]
    svc._claim_finish_slot(_session_row(), 1)
    _exec("UPDATE events SET status='takeover' WHERE seq=?", (SEQ,))

    dispatched = []
    monkeypatch.setattr(svc, "_dispatch_next",
                        lambda **kw: dispatched.append(kw) or {"ok": True, "seq": 9436199})

    r = client.post(f"/api/takeover/sessions/{sid}/finish",
                    json={"outcome": "completed", "summary": "半状态补派发",
                          "handoff": "a2a"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("event_terminal_backfill") == "written", body
    assert _get("SELECT status FROM events WHERE seq=?", (SEQ,))[0] == "completed"
    assert dispatched, "补写终态后必须补派发下一节点"


def test_idempotent_finish_keeps_existing_terminal_event(client):
    """事件已终态时幂等 finish 不覆盖（补写短路，返回 terminal）。"""
    _seed()
    sid = _start(client)["takeover_id"]
    svc._claim_finish_slot(_session_row(), 1)
    _exec("UPDATE events SET status='completed', completed_at='2026-01-01T00:00:00+00:00', "
          "result='首次结论' WHERE seq=?", (SEQ,))

    r = client.post(f"/api/takeover/sessions/{sid}/finish",
                    json={"outcome": "completed", "summary": "迟到的重复 finish",
                          "handoff": "none"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("event_terminal_backfill") == "terminal", body
    assert not body.get("partial"), body
    ev = _get("SELECT status, COALESCE(result,'') FROM events WHERE seq=?", (SEQ,))
    assert ev[0] == "completed"
    assert ev[1] == "首次结论", "已终态事件不得被幂等 finish 覆盖"


# ===========================================================================
# P0/P1 lifecycle 补充：重连 TTL / 外部取消 / 确认等待
# ===========================================================================

def test_reconnect_ttl_is_capped_by_token_issued_at(client):
    """P0：重连不能按 now+1h 重签；只能签到首次签发 + 4h 为止。"""
    _seed()
    sid = _start(client)["takeover_id"]
    now = int(time.time())
    issued = now - TAKEOVER_TOKEN_MAX_TTL + 300  # 只剩约 5 分钟
    _exec("UPDATE takeover_sessions SET token_issued_at=?, token_expires_at=?, "
          "lease_expires_at=? WHERE id=?", (issued, now + 300, now + 300, sid))

    r = client.post("/api/takeover/sessions", json={
        "repo_key": REPO, "issue_number": str(ISSUE), "platform": "dsh", "host": "t",
    })
    assert r.status_code == 200, r.text
    exp = int(_get("SELECT token_expires_at FROM takeover_sessions WHERE id=?", (sid,))[0])
    assert exp <= issued + TAKEOVER_TOKEN_MAX_TTL + 2, (exp, issued)
    assert exp - now <= 305, "重连只能拿到剩余窗口，不能重新拿满 1h"


def test_reconnect_rejects_after_max_ttl(client):
    """P0：总时长已超 4h 时，重连必须拒绝，而不是再签一把新 token。"""
    _seed()
    sid = _start(client)["takeover_id"]
    now = int(time.time())
    issued = now - TAKEOVER_TOKEN_MAX_TTL - 10
    _exec("UPDATE takeover_sessions SET token_issued_at=?, token_expires_at=?, "
          "lease_expires_at=? WHERE id=?", (issued, now + 3600, now + 3600, sid))

    r = client.post("/api/takeover/sessions", json={
        "repo_key": REPO, "issue_number": str(ISSUE), "platform": "dsh", "host": "t",
    })
    assert r.status_code == 409, r.text
    body = r.json()
    assert body.get("error_code") == "max_ttl_reached" or body.get("code") == "max_ttl_reached", body


def test_cancel_task_aborts_active_takeover_and_revokes_token(client):
    """P1：外部 cancel_task 必须 abort active 接管并吊销 tko_。"""
    from src.domains.runtime.engine import service
    from src.kernel.auth_sdk.auth_token import takeover_session_key

    _seed()
    sid = _start(client)["takeover_id"]
    row = _session_row()
    assert row, "start 必须落一条 takeover session"
    task_id = row["task_id"]
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "active"

    service.cancel_task(task_id)

    row = _get("SELECT status, active_key FROM takeover_sessions WHERE id=?", (sid,))
    assert row[0] == "aborted", row
    assert row[1] in (None, "")
    key = takeover_session_key(task_id)
    assert _get("SELECT COUNT(*) FROM session_api_tokens WHERE session_key=? AND kind='session'",
                (key,))[0] == 0


def test_finish_wait_blocks_progress_and_is_not_reclaimed(client):
    """P1：request-finish 后进入确认等待；租约 sweeper 不重派，progress 被冻结，超时只提醒。"""
    _seed()
    sid = _start(client)["takeover_id"]
    r = client.post(f"/api/takeover/sessions/{sid}/request-finish", json={
        "summary": "done", "evidence": "tests pass", "files_written": [],
    })
    assert r.status_code == 200, r.text

    now = int(time.time())
    # 模拟确认等待已经超时 + 租约已过期：租约 sweeper 也必须跳过 finish_requested_at>0
    _exec("UPDATE takeover_sessions SET finish_requested_at=?, lease_expires_at=? WHERE id=?",
          (now - 2000, now - 100, sid))
    assert sweep_mod.sweep_expired_takeover_leases_once(now=now) == 0
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "active"

    r = client.post(f"/api/takeover/sessions/{sid}/progress",
                    json={"messages": [{"type": "text", "content": "late"}]})
    assert r.status_code == 409, r.text
    assert "finish_pending" in r.text

    assert sweep_mod.sweep_finish_wait_once(now=now) == 1
    warnings = _get("SELECT warnings_json FROM takeover_sessions WHERE id=?", (sid,))[0]
    assert "finish_wait_overdue" in str(warnings)
    msg = _get("SELECT content FROM task_messages WHERE task_id=? ORDER BY seq DESC LIMIT 1",
               (TASK,))[0]
    assert "等待用户确认" in str(msg)

    # 幂等：第二轮不再重复写提醒
    assert sweep_mod.sweep_finish_wait_once(now=now) == 0


# ===========================================================================
# QA round-9 F2/F3（A13/C3 回归）：finish-wait 子路径观测计数 + 外部取消回收审计
# ===========================================================================

def test_finish_wait_sweeper_counts_outcomes(client, monkeypatch):
    """F2（A13）：finish-wait sweeper 的每个结果都必须进 Metrics——超窗与空轮两个
    outcome label 都可观测，扫描异常路径计 finish_wait_scan_failed。"""
    _seed()
    sid = _start(client)["takeover_id"]
    r = client.post(f"/api/takeover/sessions/{sid}/request-finish", json={
        "summary": "done", "evidence": "tests pass", "files_written": [],
    })
    assert r.status_code == 200, r.text

    calls = []
    monkeypatch.setattr(sweep_mod, "_metrics_inc",
                        lambda outcome: calls.append(outcome))
    now = int(time.time())
    _exec("UPDATE takeover_sessions SET finish_requested_at=? WHERE id=?", (now - 2000, sid))
    assert sweep_mod.sweep_finish_wait_once(now=now) == 1
    # 幂等轮：不再触碰 → clear
    assert sweep_mod.sweep_finish_wait_once(now=now) == 0
    assert calls == ["finish_wait_overdue", "finish_wait_clear"], calls


def test_external_cancel_reclaims_active_session_and_audits(client, monkeypatch):
    """F3（C3）：任务被外部取消时回收 active 接管会话，必须与租约过期回收同口径
    落 admin_action 审计（action=takeover_external_cancel）——回收类状态迁移可查。"""
    _seed()
    sid = _start(client)["takeover_id"]
    gen_before = int(_get("SELECT generation FROM takeover_sessions WHERE id=?", (sid,))[0])

    monkeypatch.setattr("src.kernel.auth_sdk.auth_token.revoke_takeover_token",
                        lambda task_id: True)
    assert svc.abort_active_takeover_for_task(TASK, reason="task_cancelled") is True

    row = _get("SELECT status, active_key, generation FROM takeover_sessions WHERE id=?", (sid,))
    assert row[0] == "aborted", "外部取消必须收口 session，不能等 1h TTL 懒过期"
    assert row[1] is None
    assert int(row[2]) == gen_before + 1, "回收需代际 +1（旧代迟到写入立即 stale_run）"

    audit = _get(
        "SELECT seq, payload FROM events WHERE repo_key=? AND event_type='admin_action' "
        "ORDER BY seq DESC LIMIT 1", (REPO,))
    assert audit, "外部取消回收必须留审计事件"
    payload = json.loads(audit[1] or "{}")
    assert payload.get("action") == "takeover_external_cancel"
    assert payload.get("session_id") == sid
    assert payload.get("task_id") == TASK
    assert payload.get("target_event_seq") == SEQ

    _audit_row = _get(
        "SELECT detail FROM audit_logs WHERE event_type='takeover_aborted' "
        "ORDER BY seq DESC LIMIT 1")
    assert _audit_row, "外部取消还要落 audit_logs 哈希链"
    _audit_detail = json.loads(_audit_row[0] or "{}")
    assert _audit_detail.get("session_id") == sid
    assert _audit_detail.get("task_id") == TASK
    assert _audit_detail.get("actor") == "system/task_cancel"

    # 幂等：无 active 会话时是正常路径，返回 False 且不重复写审计
    n_audit = _get("SELECT COUNT(*) FROM events WHERE repo_key=? AND "
                   "event_type='admin_action'", (REPO,))[0]
    assert svc.abort_active_takeover_for_task(TASK, reason="task_cancelled") is False
    assert _get("SELECT COUNT(*) FROM events WHERE repo_key=? AND "
                "event_type='admin_action'", (REPO,))[0] == n_audit

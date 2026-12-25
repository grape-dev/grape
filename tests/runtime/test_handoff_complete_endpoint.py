"""自报完成端点 × 交接校验联动测试（模拟数据 + 副作用断言）。

验的不是「接口能返回 200」，而是三件事：
1. 缺交接时响应里带 `handoff` 引导块（命令 + 引导语）；
2. **只读**——校验本身不改 issue.status / 不改任务终态 / 不新增交棒事件；
3. 补上交接后同一个人再自报 → `handoff` 消失（提示可自愈），
   以及末节点 / 等用户态不会被误提示。
"""

from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from fastapi.testclient import TestClient

from src.kernel.auth_sdk import auth_token
from src.api.db_setup import init_database
from src.api.main import app
from src.kernel.session_manager import db, db_lock

init_database()

from src.domains.runtime.event_store import append_event

REPO = "gitcode:he/repo"
TASK = "t_handoff_endpoint"
ISSUE_NUM = 7001
CLIENT = TestClient(app)

NODES = [
    {"id": "vod", "tag": "vod", "next": "issue", "handoff": "a2a"},
    {"id": "coding", "tag": "coding", "next": "qa", "handoff": "a2a"},
    {"id": "qa", "tag": "qa", "next": "done", "handoff": "complete"},
]


def _wipe():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TASK,))
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, str(ISSUE_NUM)))
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id='scene-handoff-e2e'")
        c.execute("DELETE FROM events WHERE repo_key=? AND issue_id=?", (REPO, f"#{ISSUE_NUM}"))
        db.commit()


def setup_function(_fn):
    """每个用例前清模拟数据（模块级钩子：避免 autouse fixture 被脱敏脚本误判）。"""
    _wipe()


def teardown_function(_fn):
    _wipe()


def _seed(scene_nodes=NODES, issue_status="processing", agent_type="coding"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, nodes_json, is_active, repo_key) "
            "VALUES ('scene-handoff-e2e', 'e2e', ?, 1, ?)",
            (json.dumps(scene_nodes, ensure_ascii=False), REPO),
        )
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, scene_id) "
            "VALUES (0, 'u', ?, ?, 't', ?, 'scene-handoff-e2e')",
            (REPO, str(ISSUE_NUM), issue_status),
        )
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "prompt, status, issue_id, event_seq, started_at) "
            "VALUES (?, 'sess', 1, ?, ?, 'p', 'running', ?, 0, '2026-11-30T00:00:00+00:00')",
            (TASK, REPO, agent_type, f"#{ISSUE_NUM}"),
        )
        db.commit()


def _token(agent_type="coding"):
    return auth_token.issue_session_token(session_key=TASK, repo_key=REPO,
                                          agent_type=agent_type)


def _complete(token, payload=None):
    return CLIENT.post("/api/tasks/complete",
                       json={"result_text": "本次工作已完成", **(payload or {})},
                       headers={"Authorization": f"Bearer {token}"})


def _issue_row():
    with db_lock:
        return db.cursor().execute(
            "SELECT status, scene_id FROM issue WHERE repo_key=? AND issue_number=?",
            (REPO, str(ISSUE_NUM))).fetchone()


def _a2a_event_count():
    with db_lock:
        r = db.cursor().execute(
            "SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id=? "
            "AND event_type IN ('a2a_event','cross_scene_handoff')",
            (REPO, f"#{ISSUE_NUM}")).fetchone()
        return int(r[0] if r else 0)


def test_missing_handoff_returns_guidance_and_stays_readonly():
    _seed()
    before = _issue_row()
    r = _complete(_token())
    assert r.status_code == 200
    body = r.json()
    assert body["handoff"]["status"] == "missing"
    assert body["handoff"]["target_agent"] == "qa"
    assert len(body["handoff"]["commands"]) == 3
    assert "现在不要结束本次会话" in body["handoff"]["guidance"]
    # 只读：issue 状态不变、没有替 agent 派发任何交棒事件
    assert _issue_row() == before
    assert _a2a_event_count() == 0


def test_nudge_clears_after_a2a_is_done():
    _seed()
    assert "handoff" in _complete(_token()).json()
    append_event(repo_key=REPO, event_type="a2a_event", agent_type="qa",
                 payload={"issue_number": ISSUE_NUM}, status="queued")
    body = _complete(_token()).json()
    assert "handoff" not in body


def test_terminal_node_is_not_nudged():
    _seed(agent_type="qa")
    body = _complete(_token("qa")).json()
    assert "handoff" not in body


def test_waiting_issue_is_not_nudged():
    _seed(issue_status="awaiting_input")
    body = _complete(_token()).json()
    assert "handoff" not in body


def test_pending_review_exit_is_not_nudged():
    _seed(issue_status="pending_review")
    body = _complete(_token()).json()
    assert "handoff" not in body


def test_existing_response_fields_are_preserved():
    """A14 回归：未上报版本的老客户端，自报照常落库（现有 ok/self_reported 语义不变）。"""
    _seed()
    body = _complete(_token(), {"actions": ["a"], "conclusion": "c"}).json()
    assert body["ok"] is True
    assert body["self_reported"] is True          # 老客户端：自报被接受
    assert "handoff_required" not in body         # 新契约字段只给版本门内的客户端
    assert body["handoff"]["status"] == "missing" # 引导块照旧附带
    with db_lock:
        row = db.cursor().execute(
            "SELECT self_reported, result_text FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    assert row[0] == 1 and '"conclusion"' in (row[1] or "")


def test_version_gated_client_gets_refusal_contract():
    """版本门内的客户端：首次缺交接不被接受，靠新增字段 handoff_required 表达。"""
    _seed()
    body = _complete(_token(), {"client_version": "0.3.5"}).json()
    assert body["ok"] is True                    # A14：已发布字段不翻转
    assert body["handoff_required"] is True      # 新增字段表达「先补动作」
    assert body["self_reported"] is False
    assert body["handoff"]["status"] == "missing"
    with db_lock:
        row = db.cursor().execute(
            "SELECT self_reported FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    assert row[0] == 0


def test_second_missing_report_escalates_and_is_accepted(monkeypatch):
    """第二次仍缺交接 → 告警一次，并放行自报（不再拒绝）。"""
    _seed()
    calls: list = []
    from src.domains.runtime import handoff_guard
    monkeypatch.setattr(handoff_guard, "notify_missing_handoff",
                        lambda task, rep: calls.append(task.get("id")) or True)
    first = _complete(_token(), {"client_version": "0.3.5"}).json()
    assert first["handoff_required"] is True and first["self_reported"] is False
    second = _complete(_token(), {"actions": ["a"], "conclusion": "c",
                                  "client_version": "0.3.5"}).json()
    assert second["ok"] is True
    assert second["self_reported"] is True
    assert second["handoff"]["escalated"] is True
    assert calls == [TASK]
    with db_lock:
        row = db.cursor().execute(
            "SELECT status, self_reported, result_text FROM agent_tasks WHERE id=?",
            (TASK,)).fetchone()
    assert row[0] == "running"               # 终态仍由流结束定案
    assert row[1] == 1                       # 第二次自报被接受
    assert '"conclusion"' in (row[2] or "")


def test_alert_marker_only_after_successful_notify(monkeypatch):
    """通知失败不落 HANDOFF_ALERTED：下一次还能再告警（B 类整改的钉子）。"""
    _seed()
    from src.domains.runtime import handoff_guard
    attempts: list = []

    def _fail(task, rep):
        attempts.append(task.get("id"))
        return False

    monkeypatch.setattr(handoff_guard, "notify_missing_handoff", _fail)
    _complete(_token(), {"client_version": "0.3.5"})
    _complete(_token(), {"client_version": "0.3.5"})
    with db_lock:
        errors = db.cursor().execute(
            "SELECT errors FROM agent_tasks WHERE id=?", (TASK,)).fetchone()[0] or ""
    assert "HANDOFF_ALERTED" not in errors    # 没送达 → 不落标记
    assert attempts == [TASK]                 # 第二次仍在重试告警
    assert handoff_guard.mark_alerted({"id": TASK}, 2) is True


def test_event_detail_url_rejects_loopback_and_prefers_web_base(monkeypatch):
    """深链基址：私网/回环地址不能给 IM 用户；配置了 web_base_url 优先用它。"""
    from src.domains.runtime import handoff_guard

    task = {"repo_key": REPO, "event_seq": 42, "server_url": "http://127.0.0.1:8081"}
    assert handoff_guard.event_detail_url(task) == ""
    task["server_url"] = "https://grape.example.com/"
    assert handoff_guard.event_detail_url(task).endswith("/app/he/repo/#event/42")
    monkeypatch.setattr(handoff_guard, "_public_base", lambda: "https://web.example.com")
    assert handoff_guard.event_detail_url(
        {"repo_key": REPO, "event_seq": 7, "server_url": ""}
    ) == "https://web.example.com/app/he/repo/#event/7"


def test_task_status_and_result_untouched_on_first_refusal():
    """首次缺交接被拒：任务行不落终态、不写 self_reported/result_text。"""
    _seed()
    _complete(_token(), {"actions": ["a"], "conclusion": "c", "client_version": "0.3.5"})
    with db_lock:
        row = db.cursor().execute(
            "SELECT status, self_reported, result_text FROM agent_tasks WHERE id=?",
            (TASK,)).fetchone()
    assert row[0] == "running"
    assert row[1] == 0
    assert (row[2] or "") == ""


def test_stream_end_completes_with_missing_handoff_and_alerts(monkeypatch):
    """流结束仍缺交接：立即告警，但照常收尾（不再挂在 running）。"""
    _seed()
    calls: list = []
    from src.domains.runtime import handoff_guard
    monkeypatch.setattr(handoff_guard, "notify_missing_handoff",
                        lambda task, rep: calls.append(task.get("id")) or True)
    from src.domains.runtime.engine import service as svc
    assert svc.finalize_by_stream_end(TASK, "stream ended", 0) is True
    assert calls == [TASK]
    with db_lock:
        row = db.cursor().execute(
            "SELECT status, self_reported FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    assert row[0] == "completed"


def test_agent_fixing_it_via_pending_review_clears_the_nudge():
    """闭环：agent 按提示挂待审核后，同一任务再自报 → 不再提示（且状态不被守卫改动）。"""
    _seed()
    with db_lock:
        card_id = db.cursor().execute(
            "SELECT id FROM issue WHERE repo_key=? AND issue_number=?",
            (REPO, str(ISSUE_NUM))).fetchone()[0]
    r = CLIENT.post(f"/api/issues/{card_id}/pending-review",
                    json={"review_points": "实现完成，请人确认下一步"},
                    headers={"Authorization": f"Bearer {_token()}"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending_review"
    body = _complete(_token()).json()
    assert "handoff" not in body
    assert _issue_row()[0] == "pending_review"


def test_guard_exception_does_not_break_complete(monkeypatch):
    """守卫自身异常必须 fail-open：自报完成照常 200。"""
    _seed()
    from src.domains.runtime import handoff_guard
    monkeypatch.setattr(handoff_guard, "_read_issue",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    r = _complete(_token())
    assert r.status_code == 200
    assert "handoff" not in r.json()

def test_missing_verdict_is_counted_by_metric():
    """A13 接线钉死：自报端点的判定结果真的落进指标（不是只打日志）。"""
    from prometheus_client import CollectorRegistry

    from src.kernel import handoff_metrics as hm

    reg = CollectorRegistry()
    assert hm.install(reg) is True
    try:
        _seed()
        assert "handoff" in _complete(_token()).json()
        assert reg.get_sample_value(
            hm.CHECK_TOTAL_METRIC, {"result": "missing"}) == 1.0
    finally:
        hm._INSTALLS[:] = [i for i in hm._INSTALLS if i["registry"] is not reg]


# 缺交接的处理口径：续跑一次把交棒出口回灌 agent；不可续跑才告警。


def test_second_missing_report_alerts_without_auto_dispatch(monkeypatch):
    """端点二次命中：只升级告警，不代 agent 补派下游。"""
    _seed()
    from src.domains.runtime import handoff_guard

    alerts: list = []
    monkeypatch.setattr(handoff_guard, "notify_missing_handoff",
                        lambda task, rep: alerts.append(rep) or True)

    first = _complete(_token(), {"client_version": "0.3.5"}).json()
    assert first["handoff_required"] is True
    assert alerts == []

    second = _complete(_token(), {"actions": ["a"], "conclusion": "c",
                                  "client_version": "0.3.5"}).json()
    assert second["self_reported"] is True, "A14：二次命中仍放行自报"
    assert alerts and alerts[-1].get("attempt") == 2, "升级告警要带真实次数"


def test_stream_end_does_not_dispatch_downstream(monkeypatch):
    """流结束缺交接：先续跑回灌，不替 agent 决定下一棒。"""
    _seed()
    from src.domains.runtime import handoff_guard
    from src.domains.runtime.engine import service as svc

    registered: list = []
    resumed: list = []

    monkeypatch.setattr(handoff_guard, "notify_missing_handoff",
                        lambda task, rep: True)
    monkeypatch.setattr(handoff_guard, "register_missing_handoff",
                        lambda task, alert_at=2: registered.append(alert_at) or
                        {"attempt": 1, "should_alert": True})
    monkeypatch.setattr(handoff_guard, "resume_missing_handoff",
                        lambda task, report, source="": resumed.append(report.get("attempt")) or
                        {"started": True})

    assert svc.finalize_by_stream_end(TASK, "stream ended", 0) is False
    assert registered == [1], "流结束路径首次缺交接就带 alert_at=1"
    assert resumed == [1], "先续跑一次把交棒出口回灌"


def test_finalize_claim_keeps_one_dedicated_connection(monkeypatch):
    """认领与释放落在同一池外连接上：取锁、收尾、释放、关闭全程同源。"""
    from src.kernel import db_registry
    from src.domains.runtime.engine import service as svc

    class _Cur:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, args=None):
            self._conn.calls.append((sql, args))

        def fetchone(self):
            return (1,)

    class _Conn:
        def __init__(self):
            self.calls = []
            self.closed = False

        def cursor(self):
            return _Cur(self)

        def close(self):
            self.closed = True

    conn = _Conn()
    monkeypatch.setattr(db_registry, "new_connection", lambda *a, **k: conn)
    claim = svc._FinalizeClaim("t-same-conn")
    assert claim.acquire() is True
    claim.release()
    sqls = [c[0] for c in conn.calls]
    assert "GET_LOCK" in sqls[0]
    assert any("RELEASE_LOCK" in s for s in sqls)
    assert conn.closed is True, "释放后池外连接必须真关"

    again = svc._FinalizeClaim("t-same-conn")
    assert again.name == claim.name, "同名任务认领锁名稳定"
    assert again.acquire() is True


def test_finalize_claim_null_fails_open(monkeypatch):
    """GET_LOCK 返回 NULL（执行出错）不能当成「他处持有」：放行收尾，只记 warning。"""
    from src.kernel import db_registry
    from src.domains.runtime.engine import service as svc

    class _Cur:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, args=None):
            self._conn.calls.append(sql)

        def fetchone(self):
            return (None,)

    class _Conn:
        def __init__(self):
            self.calls = []
            self.closed = False

        def cursor(self):
            return _Cur(self)

        def close(self):
            self.closed = True

    conn = _Conn()
    monkeypatch.setattr(db_registry, "new_connection", lambda *a, **k: conn)
    claim = svc._FinalizeClaim("t-null")
    assert claim.acquire() is True, "执行出错要 fail-open，不能静默丢掉唯一的一份 stream-end"
    assert conn.closed is True


def test_finalize_lock_timeout_skips_duplicate(monkeypatch):
    """同任务另一线程正持锁：等待上限到点即让出，不重复进入收尾。"""
    import threading

    _seed()
    from src.domains.runtime.engine import service as svc

    monkeypatch.setattr(svc, "_FINALIZE_LOCK_TIMEOUT_SEC", 0.05)
    held = svc._acquire_finalize_lock(TASK)
    assert held is not None
    out: list = []
    worker = threading.Thread(
        target=lambda: out.append(svc.finalize_by_stream_end(TASK, "replayed", 0)))
    worker.start()
    worker.join(3)
    svc._release_finalize_lock(TASK, held)
    assert out == [False]


def test_finalize_skips_when_another_process_claimed(monkeypatch):
    """跨进程认领被他处持有时：本次收尾让出，不跑检测、不落终态。"""
    _seed()
    from src.domains.runtime.engine import service as svc

    before = svc.get_task(TASK)
    monkeypatch.setattr(svc._FinalizeClaim, "acquire", lambda self: False)
    assert svc.finalize_by_stream_end(TASK, "stream ended", 0) is False
    after = svc.get_task(TASK)
    assert (after or {}).get("status") == (before or {}).get("status")


def test_concurrent_stream_end_finalizes_once(monkeypatch):
    """补报重放带来的同任务双收尾：串行进入，第二份按终态幂等退出。"""
    import threading
    import time

    _seed()
    from src.domains.runtime.engine import service as svc

    inside = threading.Event()
    release = threading.Event()
    completed: list = []
    real_complete = svc.complete_task

    def _slow_complete(task_id, result_text, exit_code=0, usage=None, **kw):
        completed.append(task_id)
        inside.set()
        release.wait(5)
        return real_complete(task_id, result_text, exit_code, usage=usage or {}, **kw)

    monkeypatch.setattr(svc, "complete_task", _slow_complete)
    results: list = []
    t1 = threading.Thread(target=lambda: results.append(
        svc.finalize_by_stream_end(TASK, "stream ended", 0)))
    t1.start()
    assert inside.wait(5)
    t2 = threading.Thread(target=lambda: results.append(
        svc.finalize_by_stream_end(TASK, "stream ended (replayed)", 0)))
    t2.start()
    time.sleep(0.3)
    assert completed == [TASK], "第二份收尾必须等第一份定案，不得并发进入"
    release.set()
    t1.join(10)
    t2.join(10)
    assert completed == [TASK]
    assert results.count(True) == 1


# ---------------------------------------------------------------- 自愈标记单点收口（Issue #7026）

RECOVERED = "HANDOFF_RECOVERED"


def _set_errors(errors):
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                            (json.dumps(errors, ensure_ascii=False), TASK))
        db.commit()


def _error_codes():
    with db_lock:
        raw = db.cursor().execute(
            "SELECT errors FROM agent_tasks WHERE id=?", (TASK,)).fetchone()[0] or ""
    entries = json.loads(raw) if raw else []
    return [e.get("error_code") for e in entries if isinstance(e, dict)]


def test_completed_after_a2a_writes_recovered_once(monkeypatch):
    """缺交接 → 补 a2a → 流收尾完成：RECOVERED 只落一条，原始 MISSING 保留。"""
    from src.domains.runtime.engine import service as svc

    _seed()
    _set_errors([{"error_code": "HANDOFF_MISSING", "attempt": 1},
                 {"error_code": "HANDOFF_RESUME_SKIPPED", "reason": "session_busy"}])
    append_event(repo_key=REPO, event_type="a2a_event", agent_type="qa",
                 payload={"issue_number": ISSUE_NUM}, status="queued")
    assert svc.finalize_by_stream_end(TASK, "stream ended", 0) is True
    codes = _error_codes()
    assert codes.count(RECOVERED) == 1
    assert "HANDOFF_MISSING" in codes
    assert "HANDOFF_RESUME_SKIPPED" not in codes
    with db_lock:
        entries = json.loads(db.cursor().execute(
            "SELECT errors FROM agent_tasks WHERE id=?", (TASK,)).fetchone()[0] or "[]")
    recovered = next(e for e in entries if e.get("error_code") == RECOVERED)
    assert recovered["from"] in ("a2a_event", "a2a_event_since_start")
    assert recovered.get("at")
    # 重放收尾幂等：不重复追加
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET status='completed' WHERE id=?", (TASK,))
        db.commit()
    svc.complete_task(TASK, "replayed completion", 0)
    assert _error_codes().count(RECOVERED) == 1


def test_premature_end_keeps_missing_and_recovered(monkeypatch):
    """疑似提前结束也写 errors：原始 MISSING 与自愈标记必须同时可见。

    errors 是整列写入，收尾时的结构化错误项不得把先写的标记挤掉。
    """
    from src.domains.runtime.engine import service as svc

    _seed()
    _set_errors([{"error_code": "HANDOFF_MISSING", "attempt": 1}])
    append_event(repo_key=REPO, event_type="a2a_event", agent_type="qa",
                 payload={"issue_number": ISSUE_NUM}, status="queued")
    assert svc.complete_task(
        TASK, f"{svc.premature_end_marker()} 未走到收尾", 0) is None
    codes = _error_codes()
    assert "HANDOFF_MISSING" in codes
    assert codes.count(RECOVERED) == 1


def test_endpoint_path_writes_recovered_only_via_complete(monkeypatch):
    """自报端点路径：终态仍由流结束定案 → RECOVERED 只在 complete_task 落一次。"""
    from src.domains.runtime.engine import service as svc

    _seed()
    _set_errors([{"error_code": "HANDOFF_MISSING", "attempt": 1}])
    append_event(repo_key=REPO, event_type="a2a_event", agent_type="qa",
                 payload={"issue_number": ISSUE_NUM}, status="queued")
    # 端点纯记录器：不改终态、不写恢复标记
    body = _complete(_token(), {"actions": ["a"], "conclusion": "c"}).json()
    assert "handoff" not in body
    assert RECOVERED not in _error_codes()
    assert svc.finalize_by_stream_end(TASK, "stream ended", 0) is True
    assert _error_codes().count(RECOVERED) == 1


def test_failed_completion_writes_no_recovered():
    """失败收尾（信号终止、无结构化产出）不写自愈标记。

    非零正向退出在有完成证据时会按 completed 收口，故用信号终止取真失败终态。
    """
    from src.domains.runtime.engine import service as svc

    _seed()
    _set_errors([{"error_code": "HANDOFF_MISSING", "attempt": 1}])
    append_event(repo_key=REPO, event_type="a2a_event", agent_type="qa",
                 payload={"issue_number": ISSUE_NUM}, status="queued")
    assert svc.complete_task(TASK, "boom: agent crashed", -15) is None
    assert RECOVERED not in _error_codes()
    with db_lock:
        status = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (TASK,)).fetchone()[0]
    assert status == "failed"


def test_not_required_verdict_writes_no_recovered(monkeypatch):
    """check 返回 not_required（非 ok）→ 不判自愈（端到端口径）。"""
    from src.domains.runtime.engine import service as svc

    _seed()
    _set_errors([{"error_code": "HANDOFF_MISSING", "attempt": 1}])
    monkeypatch.setattr("src.domains.runtime.handoff_guard.check_task_handoff",
                        lambda task: {"status": "not_required", "reason": "error"})
    assert svc.complete_task(TASK, "done", 0) is None
    assert RECOVERED not in _error_codes()

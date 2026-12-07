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

from src.api import auth_token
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


# ---------------------------------------------------------------- Issue #5484
# 完成时点缺交接 → 自动补派（默认开、可关）。接线行为级断言：两条收尾路径
# （端点二次命中 / 引擎流结束）在告警升级后都必须发起一次自动补派。


def _record_compensation(monkeypatch):
    calls: list = []
    from src.domains.runtime import handoff_autocompensate as hac

    def _fake(task, report):
        calls.append({"task_id": (task or {}).get("id"),
                      "target": (report or {}).get("target_agent"),
                      "status": (report or {}).get("status")})
        return True

    monkeypatch.setattr(hac, "start_auto_compensation", _fake)
    return calls


def test_second_missing_report_starts_auto_compensation(monkeypatch):
    """端点二次命中（告警升级）→ 发起一次自动补派，既有自报语义不变。"""
    _seed()
    from src.domains.runtime import handoff_guard
    monkeypatch.setattr(handoff_guard, "notify_missing_handoff",
                        lambda task, rep: True)
    calls = _record_compensation(monkeypatch)

    first = _complete(_token(), {"client_version": "0.3.5"}).json()
    assert first["handoff_required"] is True
    assert calls == [], "第一次缺交接只给引导，不补派"

    second = _complete(_token(), {"actions": ["a"], "conclusion": "c",
                                  "client_version": "0.3.5"}).json()
    assert second["self_reported"] is True, "A14：二次命中仍放行自报"
    assert calls == [{"task_id": TASK, "target": "qa", "status": "missing"}]


def test_first_refusal_does_not_start_auto_compensation(monkeypatch):
    """首次缺交接被拒（handoff_required）不能触发补派——agent 还有机会自己交棒。"""
    _seed()
    calls = _record_compensation(monkeypatch)
    _complete(_token(), {"client_version": "0.3.5"})
    assert calls == []


def test_stream_end_starts_auto_compensation(monkeypatch):
    """流结束仍缺交接 → 告警 + 自动交办下游（#6092 起由 auto_handoff 承担补派）。"""
    _seed()
    from src.domains.runtime import handoff_guard
    monkeypatch.setattr(handoff_guard, "notify_missing_handoff",
                        lambda task, rep: True)
    calls: list = []
    from src.domains.runtime import auto_handoff as ah

    def _fake_dispatch(task, source=""):
        # #6092：dispatch_next_node 成功（dispatched）→ 不走续跑/告警分支
        calls.append({"task_id": (task or {}).get("id"), "source": source})
        return {"status": ah.STATUS_DISPATCHED, "target_agent": "qa", "seq": 1}

    monkeypatch.setattr(ah, "dispatch_next_node", _fake_dispatch)
    from src.domains.runtime.engine import service as svc
    assert svc.finalize_by_stream_end(TASK, "stream ended", 0) is True
    assert calls == [{"task_id": TASK, "source": "stream_end"}]

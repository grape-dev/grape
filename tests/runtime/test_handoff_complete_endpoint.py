# -*- coding: utf-8 -*-
"""自报完成端点 = 纯记录器（产物而非闸门）契约测试。

架构口径（#5425 收敛后）：交接判定/续跑/升级的唯一入口是引擎流收尾
（service.finalize_by_stream_end，行为测试见 test_issue_5425_handoff_resume.py）。
本文件钉死：
1. 端点对缺交接任务照常接受自报（记录 self_reported/result_text，不拦、不派发、
   不写 HANDOFF_* 状态、响应不再携带任何 handoff 字段）；
2. 终态仍由流收尾定案（pending_finalize 语义保持）；
3. 流收尾路径的告警/指标/fail-open 钉子（A13/A14 归位到流收尾侧）。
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


def _task_errors():
    with db_lock:
        raw = db.cursor().execute(
            "SELECT errors FROM agent_tasks WHERE id=?", (TASK,)).fetchone()[0] or ""
    return json.loads(raw) if raw else []


# ---------------------------------------------------------------- 端点 = 纯记录器

def test_self_report_is_pure_recorder():
    """缺交接义务存在时，端点照常接受自报：不拦、不派发、不写 HANDOFF 状态。

    交接的判定/续跑/升级全部由 finalize_by_stream_end 承担（见 resume 测试文件）；
    端点只记录产物（self_reported/result_text），终态仍由流收尾定案。
    """
    _seed()
    before = _issue_row()
    r = _complete(_token())
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["self_reported"] is True
    assert body["pending_finalize"] is True      # 终态由流收尾定案
    for absent in ("handoff", "handoff_required", "handoff_resume", "attempt"):
        assert absent not in body, f"pure recorder must not carry {absent}"
    # 只读：issue 状态不变、没有替 agent 派发任何交棒事件、不写 HANDOFF_* 标记
    assert _issue_row() == before
    assert _a2a_event_count() == 0
    assert not [e for e in _task_errors()
                if isinstance(e, dict) and str(e.get("error_code", "")).startswith("HANDOFF")]
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    assert row[0] == "running"                   # 未被端点定案


def test_existing_response_fields_are_preserved():
    """A14 回归：自报照常落库（ok/self_reported 语义不变，结构化产物入库）。"""
    _seed()
    body = _complete(_token(), {"actions": ["a"], "conclusion": "c"}).json()
    assert body["ok"] is True
    assert body["self_reported"] is True
    assert "handoff_required" not in body
    assert "handoff" not in body
    with db_lock:
        row = db.cursor().execute(
            "SELECT self_reported, result_text FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    assert row[0] == 1 and '"conclusion"' in (row[1] or "")


def test_agent_fixing_it_via_pending_review_then_reports():
    """闭环：agent 挂待审核后自报 → 端点照常接受（issue 停留 pending_review）。"""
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
    assert body["ok"] is True and body["self_reported"] is True
    assert _issue_row()[0] == "pending_review"


# ---------------------------------------------------------------- 流收尾侧钉子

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


def test_alert_marker_only_after_successful_notify(monkeypatch):
    """通知失败不落 HANDOFF_ALERTED：下一次还能再告警（B 类整改的钉子）。"""
    _seed()
    from src.domains.runtime import handoff_guard
    attempts: list = []

    def _fail(task, rep):
        attempts.append(task.get("id"))
        return False

    monkeypatch.setattr(handoff_guard, "notify_missing_handoff", _fail)
    from src.domains.runtime.engine import service as svc
    # 无会话指针 → 续跑跳过 → 直接走升级告警路径；通知失败仍照常收尾
    assert svc.finalize_by_stream_end(TASK, "stream ended", 0) is True
    assert "HANDOFF_ALERTED" not in json.dumps(_task_errors())  # 没送达 → 不落标记
    assert attempts == [TASK]
    assert handoff_guard.mark_alerted({"id": TASK}, 2) is True


def test_guard_exception_does_not_break_finalize(monkeypatch):
    """守卫自身异常必须 fail-open：流收尾照常完成（不把任务挂在 running）。"""
    _seed()
    from src.domains.runtime import handoff_guard
    monkeypatch.setattr(handoff_guard, "_read_issue",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    from src.domains.runtime.engine import service as svc
    assert svc.finalize_by_stream_end(TASK, "stream ended", 0) is True
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    assert row[0] == "completed"


def test_missing_verdict_is_counted_by_metric(monkeypatch):
    """A13 接线钉死：流收尾的判定结果真的落进指标（不是只打日志）。"""
    from prometheus_client import CollectorRegistry

    from src.kernel import handoff_metrics as hm

    reg = CollectorRegistry()
    assert hm.install(reg) is True
    try:
        _seed()
        from src.domains.runtime import handoff_guard
        monkeypatch.setattr(handoff_guard, "notify_missing_handoff",
                            lambda task, rep: True)
        from src.domains.runtime.engine import service as svc
        # 无会话指针 → 升级路径 → observe_check(MISSING) 计数
        assert svc.finalize_by_stream_end(TASK, "stream ended", 0) is True
        assert reg.get_sample_value(
            hm.CHECK_TOTAL_METRIC, {"result": "missing"}) == 1.0
    finally:
        hm._INSTALLS[:] = [i for i in hm._INSTALLS if i["registry"] is not reg]


# ---------------------------------------------------------------- 深链单测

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

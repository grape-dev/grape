# -*- coding: utf-8 -*-
"""Issue #6092 A：编排收尾自动交办下游节点。

覆盖验收：
- 解析 node.next 自动交办（coding 完成交 qa）；
- 幂等键 issue+target_agent 拦截重复交办；
- 无引擎/场景全离线时显式失败并回落续跑/告警（不建死事件）；
- 末节点不要求自动交办；
- finalize_by_stream_end 自动交办成功后不再走续跑/告警。
"""

from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

from src.domains.runtime import auto_handoff as ah
from src.domains.runtime import handoff_guard as hg
from src.domains.runtime.engine import service as svc
from src.domains.runtime.pipeline import event_pipeline as ep

REPO = "gitcode:6092a/repo"
ISSUE_NUM = 96092

NODES = [
    {"id": "coding", "tag": "coding", "next": "qa", "handoff": "a2a"},
    {"id": "qa", "tag": "qa", "next": "done", "handoff": "complete"},
]


def _wipe():
    with db_lock:
        c = db.cursor()
        for tid in ("t-6092a", "t-6092a-idem", "t-6092a-offline",
                    "t-6092a-term", "t-6092a-final"):
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, str(ISSUE_NUM)))
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id='scene-6092a'")
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        db.commit()


def setup_function(_fn):
    _wipe()


def teardown_function(_fn):
    _wipe()


def _seed_scene(agent_type="coding", nodes=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR IGNORE INTO devops_pipeline_scene "
            "(scene_id, name, nodes_json, is_active, repo_key) VALUES ('scene-6092a', 's', ?, 1, ?)",
            (json.dumps(nodes or NODES, ensure_ascii=False), REPO),
        )
        c.execute(
            "INSERT OR REPLACE INTO issue "
            "(user_id, assignee, repo_key, issue_number, title, status, scene_id) "
            "VALUES (0, 'u', ?, ?, 't', 'processing', 'scene-6092a')",
            (REPO, str(ISSUE_NUM)),
        )
        db.commit()


def _seed_task(task_id="t-6092a", agent_type="coding", status="running"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "prompt, status, issue_id, event_seq, started_at, runtime_session_id, "
            "issue_session_id, errors) "
            "VALUES (?, 'sess', 0, ?, ?, 'p', ?, ?, 0, "
            "'2026-12-01T00:00:00+00:00', 'oc', 'isess', '')",
            (task_id, REPO, agent_type, status, f"#{ISSUE_NUM}"),
        )
        db.commit()
    return {"id": task_id, "repo_key": REPO, "agent_type": agent_type,
            "issue_id": f"#{ISSUE_NUM}", "event_seq": 0, "runtime_id": 0,
            "started_at": "2026-12-01T00:00:00+00:00"}


def _patch_success(monkeypatch):
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.pick_engine",
                        lambda *a, **k: 7)
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.engine_name",
                        lambda rid: "opencode")
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)
    monkeypatch.setattr(ep, "resolve_skill_from_pipeline",
                        lambda *a, **k: "qa")
    monkeypatch.setattr(ep, "_enqueue_pipeline_task",
                        lambda *a, **k: "t-auto-child")


def _events():
    with db_lock:
        return db.cursor().execute(
            "SELECT seq, agent_type, status, idempotency_key FROM events "
            "WHERE repo_key=? ORDER BY seq", (REPO,)).fetchall()


def test_coding_completed_auto_hands_off_to_qa(monkeypatch):
    _seed_scene()
    task = _seed_task()
    _patch_success(monkeypatch)
    res = ah.dispatch_next_node(task, source="stream_end")
    assert res["status"] == ah.STATUS_DISPATCHED, res
    assert res["target_agent"] == "qa"
    rows = _events()
    assert len(rows) == 1
    assert rows[0][1] == "qa"
    assert rows[0][3] == ah.idempotency_key(str(ISSUE_NUM), "qa")
    # 同 issue+target 再调用 → 幂等命中，不落第二条事件
    again = ah.dispatch_next_node(task, source="stream_end")
    assert again["status"] == ah.STATUS_IDEMPOTENT
    assert len(_events()) == 1


def test_no_engine_returns_failed_without_dead_event(monkeypatch):
    _seed_scene()
    task = _seed_task("t-6092a-idem")
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.pick_engine",
                        lambda *a, **k: None)
    monkeypatch.setattr(ep, "resolve_skill_from_pipeline", lambda *a, **k: "qa")
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)
    res = ah.dispatch_next_node(task)
    assert res["status"] == ah.STATUS_FAILED
    assert res["reason"] == "engine_unavailable"
    assert _events() == []


def test_scene_all_offline_returns_failed(monkeypatch):
    _seed_scene()
    task = _seed_task("t-6092a-offline")
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.pick_engine",
                        lambda *a, **k: 0)
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.engine_name",
                        lambda rid: "")
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: True)
    monkeypatch.setattr(ep, "resolve_skill_from_pipeline", lambda *a, **k: "qa")
    monkeypatch.setattr(ep, "_scene_pool_gate",
                        lambda *a, **k: ("pool", {"pool_engine_ids": None}, None))
    res = ah.dispatch_next_node(task)
    assert res["status"] == ah.STATUS_FAILED
    assert res["reason"] == "scene_all_offline"
    assert _events() == []


def test_terminal_node_is_skipped(monkeypatch):
    _seed_scene()
    task = _seed_task("t-6092a-term", agent_type="qa")
    res = ah.dispatch_next_node(task)
    assert res["status"] == ah.STATUS_SKIPPED
    assert res["reason"] == "node_handoff_complete"


def test_finalize_auto_handoff_success_skips_resume(monkeypatch):
    _seed_scene()
    _seed_task("t-6092a-final")
    monkeypatch.setattr(ah, "dispatch_next_node",
                        lambda task, source="stream_end": {
                            "status": "dispatched", "target_agent": "qa",
                            "seq": 4242, "reason": "", "source": source})
    monkeypatch.setattr(hg, "register_missing_handoff",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("auto handoff succeeded; must not register missing")))
    assert svc.finalize_by_stream_end("t-6092a-final", "stream ended", 0) is True
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id='t-6092a-final'").fetchone()
    assert row[0] == "completed"
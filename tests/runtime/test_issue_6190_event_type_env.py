"""Issue #6190：DEVOPS_EVENT_TYPE 在 a2a 复派发路径不得为空。

覆盖：
- event_type_from_evt 同时识别 webhook 的 ``type`` 与重派/DB 重建 evt 的 ``event_type``；
- build_task_env（正常入队 / 复派发 / 失败快照共用）把真实事件类型写入快照，
  空事件类型不写空串；
- 复派发入队字段组装在旧任务行 event_type 为空时按事件行补真值。
"""
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "../..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.pipeline.event_pipeline import (  # noqa: E402
    build_task_env,
    event_type_from_evt,
)
from src.domains.runtime.routes.events import _build_enqueue_kwargs  # noqa: E402

REPO = "gitcode:owner/test-6190-envtype"


@pytest.mark.parametrize("evt", [
    {"type": "issue_opened"},
    {"type": "issue_comment"},
    {"event_type": "a2a_event"},
    {"type": "a2a_event", "event_type": "a2a_event"},
])
def test_event_type_from_evt_reads_both_keys(evt):
    assert event_type_from_evt(evt) == (evt.get("type") or evt.get("event_type"))


def test_event_type_from_evt_ignores_invalid():
    assert event_type_from_evt(None) == ""
    assert event_type_from_evt({}) == ""


@pytest.mark.parametrize("event_type", ["issue_opened", "issue_comment", "a2a_event"])
def test_build_task_env_snapshot_carries_event_type(event_type):
    env = build_task_env(REPO, "coding", "#1", account="alice",
                        issue_number="1", event_type=event_type)
    assert env.get("DEVOPS_EVENT_TYPE") == event_type


def test_build_task_env_does_not_write_empty_event_type():
    env = build_task_env(REPO, "coding", "#1", account="alice", issue_number="1")
    assert "DEVOPS_EVENT_TYPE" not in env


def test_redispatch_kwargs_uses_event_row_type_when_task_row_empty():
    old = {"agent_type": "coding", "event_type": ""}
    kw = _build_enqueue_kwargs(old, runtime_id=1, cwd="", env_extra={},
                               issue_session_id="", plugin=False,
                               event_type="a2a_event")
    assert kw["event_type"] == "a2a_event"


def test_redispatch_kwargs_keeps_task_row_type_when_present():
    old = {"agent_type": "coding", "event_type": "issue_comment"}
    kw = _build_enqueue_kwargs(old, runtime_id=1, cwd="", env_extra={},
                               issue_session_id="", plugin=False)
    assert kw["event_type"] == "issue_comment"

def test_local_direct_redispatch_backfills_event_row_type(redispatch_mem_db, monkeypatch):
    """端到端：旧任务行 event_type 为空 + 事件行 a2a_event → 直连 evt/快照带真值。

    覆盖 ``_redispatch_event`` local_only 分支真正修复的接线：直连执行器收到的 evt
    与重建任务快照的 env 都必须携带事件行的 a2a_event，而非旧任务行的空串。
    """
    from unittest.mock import MagicMock
    from src.domains.runtime.routes import events as ev
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.pipeline import event_pipeline as epl
    from src.domains.runtime import event_store as est
    from src.api import deps as _deps
    from src.domains.mgmt.user import db as udb
    import src.api.session_store as sst

    conn = redispatch_mem_db
    seq = 6190
    conn.execute("ALTER TABLE agent_runtimes ADD COLUMN provider TEXT DEFAULT ''")
    conn.execute("ALTER TABLE agent_runtimes ADD COLUMN runtime_type TEXT DEFAULT ''")
    conn.execute("ALTER TABLE agent_runtimes ADD COLUMN runtime_info TEXT DEFAULT ''")
    conn.execute(
        "INSERT INTO agent_runtimes (id, name, status, healthy, installed, credential_id) "
        "VALUES (77, 'local-6190', 'online', 1, 1, 0)")
    conn.execute(
        "INSERT INTO agent_tasks (id, status, runtime_id, agent_session_id, issue_session_id, "
        "created_at, agent_type, event_seq, repo_key, issue_id, prompt, skill, event_type, account) "
        "VALUES ('t_old_6190', 'failed', 77, 's1', 'is', datetime('now'), 'coding', ?, ?, '#7', "
        "'do work', 'skillx', '', 'tester')", (seq, REPO))
    conn.execute(
        "INSERT INTO events (seq, repo_key, event_type, source, issue_id, status, payload, actor, "
        "agent_type, created_at) VALUES (?,?, 'a2a_event','webhook','#7','failed','{}','tester',"
        "'coding', datetime('now'))", (seq, REPO))
    conn.commit()

    monkeypatch.setattr(ev, "_load_event", lambda s: {
        "seq": s, "repo_key": REPO, "issue_id": "#7", "event_type": "a2a_event",
        "status": "failed", "payload": "{}", "source": "gitcode", "actor": "tester",
        "agent_type": "coding", "scene_id": ""})
    monkeypatch.setattr(_deps, "check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(_deps, "check_repo_write_access", lambda *a, **k: None)
    _meta = {}
    monkeypatch.setattr(udb, "get_meta_value", lambda k: _meta.get(k, ""))
    monkeypatch.setattr(udb, "set_meta_value", lambda k, v: _meta.__setitem__(k, v))
    monkeypatch.setattr(epl, "is_plugin_mode", lambda: False)
    monkeypatch.setattr(est, "reset_event_terminal", MagicMock())
    monkeypatch.setattr(epl, "get_agent_workdir", lambda *a, **k: "/tmp/w")
    monkeypatch.setattr(svc, "_remote_runtime_ready", lambda rid: True)
    monkeypatch.setattr(sst, "get_issue_scene", lambda *a, **k: ("", 0))

    captured = {}

    def _enqueue(**kwargs):
        captured["enqueue"] = kwargs
        conn.execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, event_seq, repo_key, event_type) "
            "VALUES ('t_new_6190','queued',77,?,?,?)",
            (seq, REPO, kwargs.get("event_type", "")))
        conn.commit()
        return "t_new_6190"

    monkeypatch.setattr(svc, "enqueue_task", _enqueue)

    from src.domains.runtime.engine import direct_executor as dx
    monkeypatch.setattr(dx, "start_direct_agent",
                        lambda fn, args, name="": captured.setdefault("evt", args[5]))

    res = ev._redispatch_event(seq=seq, local_only=True, user={"username": "admin"})

    assert res["status"] == "redispatched"
    evt = captured["evt"]
    assert evt["event_type"] == "a2a_event", evt
    assert evt["type"] == "a2a_event", evt
    env = captured["enqueue"]["env_extra"]
    assert env.get("DEVOPS_EVENT_TYPE") == "a2a_event", env
    assert captured["enqueue"]["event_type"] == "a2a_event"

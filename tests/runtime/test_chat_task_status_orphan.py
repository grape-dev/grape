import datetime as _dt

import pytest

from src.domains.runtime.routes import chat as chat_routes


def _ts(minutes_ago: float) -> str:
    t = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(minutes=minutes_ago)
    return t.strftime("%Y-%m-%d %H:%M:%S")


def _patch_rows(monkeypatch, rows):
    monkeypatch.setattr(chat_routes._rt, "read_all_any",
                        lambda name, params: rows if name == "messages_by_task" else [])
    monkeypatch.setattr("src.api.chat_task_manager.ChatTaskManager.get_status",
                        staticmethod(lambda task_id: None), raising=False)
    chat_routes._chat_tasks.clear()


def test_fresh_orphan_turn_still_reports_running(monkeypatch):
    rows = [(11, "user", 1, "帮我看看这个仓库", "conv-abc", _ts(2))]
    _patch_rows(monkeypatch, rows)
    res = chat_routes.chat_task_status("chat_orphan_fresh", user={"id": 1})
    assert res["status"] == "running"
    assert res["conversation_id"] == "conv-abc"


def test_stale_orphan_turn_reports_interrupted(monkeypatch):
    rows = [(12, "user", 1, "帮我看看这个仓库", "conv-abc", _ts(45))]
    _patch_rows(monkeypatch, rows)
    res = chat_routes.chat_task_status("chat_orphan_stale", user={"id": 1})
    assert res["status"] == "error"
    assert "任务已中断" in res["error"]
    assert res["conversation_id"] == "conv-abc"
    assert res["source"] == "db"


def test_agent_reply_wins_over_age(monkeypatch):
    old = _ts(120)
    rows = [(13, "user", 1, "hi", "conv-x", old),
            (14, "agent", 2, "done", "conv-x", old)]
    _patch_rows(monkeypatch, rows)
    res = chat_routes.chat_task_status("chat_with_reply", user={"id": 1})
    assert res["status"] == "done"
    assert res["text"] == "done"


def test_unparsable_timestamp_keeps_running(monkeypatch):
    rows = [(15, "user", 1, "hi", "conv-y", "")]
    _patch_rows(monkeypatch, rows)
    res = chat_routes.chat_task_status("chat_no_ts", user={"id": 1})
    assert res["status"] == "running"

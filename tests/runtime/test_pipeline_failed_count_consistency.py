import os
import sqlite3
import sys
import threading
from contextlib import contextmanager
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.pipeline_status import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    compute_node_statuses,
)
from src.domains.runtime.routes import pipeline as pipeline_route
from src.domains.runtime.routes.pipeline import (
    _get_issue_pipeline,
    _pipeline_window,
    _resolve_scene_failed_ids,
)


def _ev(seq, agent, status, issue_id="#6539"):
    return {"seq": seq, "issue_id": issue_id, "event_type": "a2a_event",
            "agent_type": agent, "title": agent, "status": status,
            "created_at": "2026-12-10 10:00:00", "actor": "grape_bot",
            "payload": ""}


@contextmanager
def _silence_owner_lookup():
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]), \
         patch("src.domains.runtime.pipeline.event_pipeline.get_agent_display_name",
               side_effect=lambda at: at):
        yield


def _pipeline(events, agents=("vod", "issue", "coding", "qa", "sre")):
    with _silence_owner_lookup():
        return _get_issue_pipeline("gitcode:org/issue6539", "#6539", events)


def test_prior_failure_with_later_progress_stays_failed():
    events = [_ev(1, "vod", "completed"), _ev(2, "issue", "completed"),
              _ev(3, "coding", "failed"), _ev(4, "sre", "running")]
    p = _pipeline(events)
    assert p["statuses"][2] == STATUS_FAILED, "前置失败节点不得被改写成「已越过」"
    assert p["result"] == "Failed"
    assert p["failed_node"] == "coding"


def _scene_db(rows):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE issue (repo_key TEXT, issue_number INTEGER, scene_id TEXT)")
    conn.executemany("INSERT INTO issue VALUES (?,?,?)", rows)
    conn.commit()
    return conn


def test_failed_node_outside_scene_is_not_counted(monkeypatch):
    events = [_ev(1, "coding", "failed"), _ev(2, "qa", "completed")]
    _nodes, statuses = compute_node_statuses([{"id": "qa", "tag": "qa"}], events, "qa")
    assert STATUS_FAILED not in statuses, "coding 不在场景节点集内，行结论不应出现 failed"
    monkeypatch.setattr(pipeline_route, "_rt_db",
                        _scene_db([("gitcode:org/issue6539", 6539, "scene-qa-only")]))
    monkeypatch.setattr("src.kernel.session_manager.db_lock", threading.RLock())
    failed_ids = _resolve_scene_failed_ids(
        {("#6539", "coding")}, ["gitcode:org/issue6539"],
        repo_key="gitcode:org/issue6539",
        cfg_cache={"scene-qa-only": {"nodes": [{"id": "qa", "tag": "qa"}]}})
    assert failed_ids == set(), "菜单 failed_count 必须与行结论同口径"


def test_failed_node_inside_scene_is_counted(monkeypatch):
    monkeypatch.setattr(pipeline_route, "_rt_db",
                        _scene_db([("gitcode:org/issue6539", 6539, "scene-full")]))
    monkeypatch.setattr("src.kernel.session_manager.db_lock", threading.RLock())
    failed_ids = _resolve_scene_failed_ids(
        {("#6539", "coding")}, ["gitcode:org/issue6539"],
        repo_key="gitcode:org/issue6539",
        cfg_cache={"scene-full": {"nodes": [{"id": "coding", "tag": "coding"},
                                            {"id": "qa", "tag": "qa"}]}})
    assert failed_ids == {"#6539"}


def test_node_id_and_tag_both_match(monkeypatch):
    monkeypatch.setattr(pipeline_route, "_rt_db",
                        _scene_db([("gitcode:org/issue6539", 6539, "scene-org")]))
    monkeypatch.setattr("src.kernel.session_manager.db_lock", threading.RLock())
    cfg_cache = {"scene-org": {"nodes": [{"id": "org_coding", "tag": "coding"}]}}
    by_tag = _resolve_scene_failed_ids(
        {("#6539", "coding")}, ["gitcode:org/issue6539"],
        repo_key="gitcode:org/issue6539", cfg_cache=cfg_cache)
    by_id = _resolve_scene_failed_ids(
        {("#6539", "org_coding")}, ["gitcode:org/issue6539"],
        repo_key="gitcode:org/issue6539", cfg_cache=cfg_cache)
    assert by_tag == {"#6539"}, "以 tag 记的 agent_type 必须命中"
    assert by_id == {"#6539"}, "以节点 id 记的 agent_type 也必须命中"


def test_unknown_scene_falls_back_to_agent_order(monkeypatch):
    monkeypatch.setattr(pipeline_route, "_rt_db",
                        _scene_db([("gitcode:org/issue6539", 6539, "scene-missing")]))
    monkeypatch.setattr("src.kernel.session_manager.db_lock", threading.RLock())
    failed_ids = _resolve_scene_failed_ids(
        {("#6539", "coding")}, ["gitcode:org/issue6539"],
        repo_key="gitcode:org/issue6539", cfg_cache={"scene-missing": None})
    assert failed_ids == {"#6539"}


def test_scene_lookup_batches_large_failed_sets(monkeypatch):
    rows = [("gitcode:org/r", n, "scene-qa-only") for n in range(1, 601)]
    monkeypatch.setattr(pipeline_route, "_rt_db", _scene_db(rows))
    monkeypatch.setattr("src.kernel.session_manager.db_lock", threading.RLock())
    pairs = {("#%d" % n, "coding") for n in range(1, 601)}
    failed_ids = _resolve_scene_failed_ids(
        pairs, ["gitcode:org/r"], repo_key="gitcode:org/r",
        cfg_cache={"scene-qa-only": {"nodes": [{"id": "qa", "tag": "qa"}]}})
    assert failed_ids == set(), "600 个失败对分批查询后应全部被场景节点集剔除"


def test_scene_node_statuses_ignore_failed_node_not_in_nodes():
    nodes, statuses = compute_node_statuses(
        [{"id": "qa", "tag": "qa"}],
        [_ev(1, "coding", "failed"), _ev(2, "qa", "completed")],
        current_stage="qa")
    assert statuses == [STATUS_COMPLETED]
    assert nodes[0].get("failed_node") in ("", None)


def _sqlite_db():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE events (seq INTEGER PRIMARY KEY, repo_key TEXT, issue_id TEXT,"
        " event_type TEXT, scene_id TEXT, agent_type TEXT, status TEXT)")
    conn.execute(
        "CREATE TABLE issue (repo_key TEXT, issue_number INTEGER, scene_id TEXT)")
    conn.execute("INSERT INTO issue VALUES ('gitcode:org/r', 1, '')")
    conn.execute("INSERT INTO issue VALUES ('gitcode:org/r', 2, '')")
    conn.execute("INSERT INTO issue VALUES ('gitcode:org/r', 3, '')")
    rows = [
        (1, "#1", "a2a_event", "coding", "failed"),
        (2, "#1", "a2a_event", "coding", "cancelled"),
        (3, "#2", "a2a_event", "coding", "failed"),
        (4, "#2", "a2a_event", "qa", "completed"),
        (5, "#3", "a2a_event", "coding", "failed"),
        (6, "#3", "a2a_event", "coding", "skipped_takeover"),
    ]
    for seq, iid, etype, agent, status in rows:
        conn.execute("INSERT INTO events VALUES (?, 'gitcode:org/r', ?, ?, '', ?, ?)",
                     (seq, iid, etype, agent, status))
    conn.commit()
    return conn


def test_window_failed_pairs_follow_latest_event_semantics(monkeypatch):
    db = _sqlite_db()
    monkeypatch.setattr(pipeline_route, "_rt_db", db)
    monkeypatch.setattr("src.kernel.session_manager.db_lock", threading.RLock())
    _ordered, _total, failed_pairs = _pipeline_window(["gitcode:org/r"], "", 10)
    assert failed_pairs == {("#2", "coding"), ("#3", "coding")}, (
        "#1 的失败被同阶段 cancelled 覆盖后不算；#2 的失败后面还有 qa 推进，仍是该阶段"
        "最新一条；#3 的 skipped_takeover 不参与聚合，洗不掉真实失败；实际=%r" % (failed_pairs,))


def test_window_failed_pairs_keep_agent_for_scene_scoping(monkeypatch):
    db = _sqlite_db()
    monkeypatch.setattr(pipeline_route, "_rt_db", db)
    monkeypatch.setattr("src.kernel.session_manager.db_lock", threading.RLock())
    _ordered, _total, failed_pairs = _pipeline_window(["gitcode:org/r"], "", 10)
    assert all(isinstance(p, tuple) and len(p) == 2 for p in failed_pairs)

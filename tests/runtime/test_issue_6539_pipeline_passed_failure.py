"""Issue #6539：进入部署阶段后仍显示前置 coding 失败（阶段状态展示不一致）。

以 pipeline segments/events 为唯一事实来源，验证：
- 正常完成 → Released，所有节点 completed；
- 正常失败（后续阶段未推进）→ Failed，失败节点即该阶段；
- 前置失败但后续阶段已进入/进行中 → 该失败显示为「已越过（曾失败）」，
  整条流水线结论不再判 Failed；
- 同一阶段重跑产生的新失败（seq 晚于更早一轮后续阶段记录）不被误判为已越过。
"""
import contextlib
import os
import sqlite3
import sys
from contextlib import contextmanager
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.api.pipeline_status import (  # noqa: E402
    STATUS_COMPLETED, STATUS_FAILED, STATUS_FAILED_PASSED, STATUS_RUNNING,
    compute_node_statuses,
)
from src.domains.runtime.routes import pipeline as pipeline_route  # noqa: E402
from src.domains.runtime.routes.pipeline import _get_issue_pipeline  # noqa: E402
import src.kernel.session_manager as sm  # noqa: E402

REPO = "gitcode:org/issue6539-window"


def _ev(seq, agent, status, issue_id="#6539"):
    return {"seq": seq, "issue_id": issue_id, "event_type": "a2a_event",
            "agent_type": agent, "title": agent, "status": status,
            "created_at": "2026-12-10 10:00:00", "actor": "grape_bot",
            "payload": ""}


def _nodes(agents=("vod", "issue", "coding", "qa", "sre")):
    return [{"id": a, "tag": a} for a in agents]


@contextmanager
def _silence_owner_lookup():
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]), \
         patch("src.domains.runtime.pipeline.event_pipeline.get_agent_display_name",
               side_effect=lambda at: at):
        yield


def _pipeline(events):
    with _silence_owner_lookup():
        return _get_issue_pipeline("gitcode:org/issue6539", "#6539", events)


def test_normal_completion_is_released():
    events = [_ev(i + 1, a, "completed")
              for i, a in enumerate(("vod", "issue", "coding", "qa", "sre"))]
    p = _pipeline(events)
    assert p["result"] == "Released"
    assert p["statuses"] == [STATUS_COMPLETED] * 5
    assert p["failed_node"] == ""


def test_failure_without_later_progress_stays_failed():
    events = [_ev(1, "vod", "completed"), _ev(2, "issue", "completed"),
              _ev(3, "coding", "failed")]
    p = _pipeline(events)
    assert p["result"] == "Failed"
    assert p["statuses"][2] == STATUS_FAILED
    assert p["failed_node"] == "coding"


def test_prior_failure_passed_when_deploy_in_progress():
    events = [_ev(1, "vod", "completed"), _ev(2, "issue", "completed"),
              _ev(3, "coding", "failed"), _ev(4, "sre", "running")]
    nodes, statuses = compute_node_statuses(_nodes(), events, current_stage="sre")
    assert statuses[2] == STATUS_FAILED_PASSED
    assert nodes[2]["passed_failure"] is True
    # 曾失败事实保留，供「（曾失败）」展示/追溯，但不再作为整条流水线失败节点。
    assert nodes[2]["failed_node"] == "coding"

    p = _pipeline(events)
    assert p["result"] == "Processing"
    assert p["failed_node"] == ""
    assert p["statuses"][4] == STATUS_RUNNING


def test_prior_failure_passed_then_later_stage_completed():
    events = [_ev(1, "vod", "completed"), _ev(2, "issue", "completed"),
              _ev(3, "coding", "failed"), _ev(4, "qa", "completed"),
              _ev(5, "sre", "completed")]
    p = _pipeline(events)
    assert p["statuses"][2] == STATUS_FAILED_PASSED
    assert p["result"] == "Released"
    assert p["failed_node"] == ""


def test_later_stage_failure_is_the_pipeline_failure():
    events = [_ev(1, "coding", "failed"), _ev(2, "sre", "failed")]
    p = _pipeline(events)
    assert p["statuses"][2] == STATUS_FAILED_PASSED
    assert p["statuses"][4] == STATUS_FAILED
    assert p["result"] == "Failed"
    assert p["failed_node"] == "sre"


def test_rerun_failure_after_earlier_deploy_not_treated_as_passed():
    # 上一轮 sre 已完成（seq=2），本轮回到 coding 整改又失败（seq=3）：
    # 后续阶段的旧记录早于本次失败，不能把当前失败标为已越过。
    events = [_ev(1, "vod", "completed"), _ev(2, "sre", "completed"),
              _ev(3, "coding", "failed")]
    p = _pipeline(events)
    assert p["statuses"][2] == STATUS_FAILED
    assert p["result"] == "Failed"
    assert p["failed_node"] == "coding"

def _window_db(rows):
    """构造 events 表（_pipeline_window 全仓路径只需 events）。rows=(seq, issue, type, agent, status)。"""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE events (seq INTEGER PRIMARY KEY, issue_id TEXT, event_type TEXT, "
        "agent_type TEXT, title TEXT, summary TEXT, status TEXT, created_at TEXT, "
        "actor TEXT, duration INTEGER, repo_key TEXT, scene_id TEXT, completed_at TEXT)")
    for seq, issue_id, event_type, agent, status in rows:
        conn.execute(
            "INSERT INTO events (seq, issue_id, event_type, agent_type, title, summary, "
            "status, created_at, actor, duration, repo_key, scene_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (seq, issue_id, event_type, agent, agent, "", status,
             "2026-12-10 10:00:00", "grape_bot", 1, REPO, ""))
    conn.commit()
    return conn


def _failed_ids(monkeypatch, rows):
    monkeypatch.setattr(sm, "db", _window_db(rows))
    monkeypatch.setattr(sm, "db_lock", contextlib.nullcontext())
    _ordered, _total, failed = pipeline_route._pipeline_window([REPO], "", 10)
    return failed


def test_menu_failed_count_ignores_trailing_non_segment_event(monkeypatch):
    """coding failed@10 后落一条 assignee_changed completed@11（跨流水线移交写入，
    agent_type=vod）不得把真实失败从失败集合清零。"""
    failed = _failed_ids(monkeypatch, [
        (10, "#6539", "a2a_event", "coding", "failed"),
        (11, "#6539", "assignee_changed", "vod", "completed"),
    ])
    assert failed == {"#6539"}


def test_menu_failed_count_ignores_system_trace_and_dedup(monkeypatch):
    """系统留痕与去重留痕不是推进证据，失败后追加它们也不清零失败。"""
    failed = _failed_ids(monkeypatch, [
        (10, "#6539", "a2a_event", "coding", "failed"),
        (11, "#6539", "runtime_retry", "coding", "completed"),
        (12, "#6539", "a2a_event", "coding", "skipped"),
    ])
    assert failed == {"#6539"}


def test_menu_failed_count_cleared_by_later_real_stage_event(monkeypatch):
    """sre 真实进入部署（更晚的段事件）后，coding 的前置失败不再计入整条失败。"""
    failed = _failed_ids(monkeypatch, [
        (10, "#6539", "a2a_event", "coding", "failed"),
        (11, "#6539", "a2a_event", "sre", "running"),
    ])
    assert failed == set()


def test_menu_failed_count_kept_when_later_stage_cancelled_after_running(monkeypatch):
    """coding failed@10 后 sre running@11 又被 cancelled@12 覆盖：sre 的最新事件是
    cancelled，不是进入态，coding 的失败仍代表整条流水线失败。窗口 failed 集合必须
    与 compute_node_statuses 同口径，不能因历史 running 而清零（同一响应内
    pipelines Failed 而 failed_count=0 的分叉）。"""
    events = [
        _ev(10, "coding", "failed"),
        _ev(11, "sre", "running"),
        _ev(12, "sre", "cancelled"),
    ]
    failed = _failed_ids(monkeypatch, [
        (10, "#6539", "a2a_event", "coding", "failed"),
        (11, "#6539", "a2a_event", "sre", "running"),
        (12, "#6539", "a2a_event", "sre", "cancelled"),
    ])
    assert failed == {"#6539"}
    p = _pipeline(events)
    assert p["result"] == "Failed"
    assert p["failed_node"] == "coding"


def test_menu_failed_count_ignores_skipped_takeover_after_later_stage_running(monkeypatch):
    """coding failed@10 + sre running@11 后追加 sre skipped_takeover@12（接管守门忽略）：
    skipped_takeover 不是 sre 的最新执行事件，sre 仍处 running，coding 的前置失败已越过，
    失败集合必须为空，与 compute_node_statuses 的 Processing 结论一致。"""
    events = [
        _ev(10, "coding", "failed"),
        _ev(11, "sre", "running"),
        _ev(12, "sre", "skipped_takeover"),
    ]
    failed = _failed_ids(monkeypatch, [
        (10, "#6539", "a2a_event", "coding", "failed"),
        (11, "#6539", "a2a_event", "sre", "running"),
        (12, "#6539", "a2a_event", "sre", "skipped_takeover"),
    ])
    assert failed == set()
    assert _pipeline(events)["result"] == "Processing"


def test_menu_failed_count_kept_when_same_stage_skipped_takeover(monkeypatch):
    """coding failed@10 后同阶段追加 skipped_takeover@11（接管守门忽略）：
    它不是 coding 的最新执行事件，coding 仍为 failed，失败集合保留 #6539，
    与 compute_node_statuses 的 Failed 结论一致。"""
    events = [
        _ev(10, "coding", "failed"),
        _ev(11, "coding", "skipped_takeover"),
    ]
    failed = _failed_ids(monkeypatch, [
        (10, "#6539", "a2a_event", "coding", "failed"),
        (11, "#6539", "a2a_event", "coding", "skipped_takeover"),
    ])
    assert failed == {"#6539"}
    assert _pipeline(events)["result"] == "Failed"


def test_menu_failed_count_kept_when_later_failure_falls_back_to_earlier_stage(monkeypatch):
    """qa 失败@10 后回退 coding 重跑（running@11）是同一轮回退，不是越过失败：
    coding 阶段位置更靠前，其新事件不能把 qa 的真实失败清零。"""
    failed = _failed_ids(monkeypatch, [
        (10, "#6539", "a2a_event", "qa", "failed"),
        (11, "#6539", "a2a_event", "coding", "running"),
    ])
    assert failed == {"#6539"}


def test_menu_failed_count_cleared_by_same_stage_rerun(monkeypatch):
    """同一阶段重跑产生更新的 running 事件后，旧 failed 已被覆盖，不计入整条失败。"""
    failed = _failed_ids(monkeypatch, [
        (10, "#6539", "a2a_event", "coding", "failed"),
        (11, "#6539", "a2a_event", "coding", "running"),
    ])
    assert failed == set()

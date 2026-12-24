"""Issue #6024：clarify 续跑必须真正派发新任务（#846 实证回归）。

覆盖：
- `dispatch_issue_continuation` 落 a2a_event 并复用 `run_a2a_dispatch`；
- 派发失败显式返回 failed（不再 ok:true 静默卡住）；
- clarify 端点把派发结果（status/event_seq/task_id）回传，失败返回 502；
- #846 链路：awaiting_input → clarify → 新事件、events_count 递增、指向新任务。
"""

import asyncio
import json
import sqlite3
import sys
import threading
from unittest.mock import patch

import pytest

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
    "src.domains.runtime.issues_center",
)


@pytest.fixture()
def _mock_db(monkeypatch):
    import src.kernel.session_manager as _sm
    import src.api.db_setup as _dbs
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    from contextlib import contextmanager
    from src.domains.runtime import db_read as _db_read

    @contextmanager
    def _mock_runtime_read(_proxy):
        yield _conn.cursor()

    monkeypatch.setattr(_db_read, "runtime_read", _mock_runtime_read)
    _dbs.init_database()
    # 本用例只关心事件/任务落库，org 归属读取走仓库表；测试库未建 managed_repos
    # 时注入 0，避免 append_event 的 org_id 补充查询把主链路挡掉。
    monkeypatch.setattr("src.domains.mgmt.public.get_org_id_by_repo_key",
                        lambda *_a, **_k: 0, raising=False)
    _cols = [r[1] for r in _conn.execute("PRAGMA table_info(events)").fetchall()]
    if "org_id" not in _cols:
        _conn.execute("ALTER TABLE events ADD COLUMN org_id INTEGER DEFAULT 0")
        _conn.commit()
    yield _conn
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    _conn.close()


RK = "gitcode:test/clarify6024"


def _seed_issue(conn, status="awaiting_input", stage="vod", owner="vod", num=6024):
    with conn:
        conn.execute(
            "DELETE FROM issue WHERE repo_key=? AND issue_number=?", (RK, num))
        conn.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) VALUES (?,?,?,?,?,?,?,?,?)",
            (1, "u", RK, num, "clarify 派发回归", "desc", status, stage, owner))


def _issue_status(conn, num=6024):
    row = conn.execute(
        "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
        (RK, num)).fetchone()
    return row[0] if row else None


def _event_count(conn, num=6024):
    row = conn.execute(
        "SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id=?",
        (RK, f"#{num}")).fetchone()
    return int(row[0] if row else 0)


def _latest_event(conn, num=6024):
    row = conn.execute(
        "SELECT seq, event_type, agent_type, status FROM events "
        "WHERE repo_key=? AND issue_id=? ORDER BY seq DESC LIMIT 1",
        (RK, f"#{num}")).fetchone()
    return row


def test_continuation_dispatches_via_run_a2a_dispatch(_mock_db):
    from src.domains.runtime import a2a_dispatch as ad

    _seed_issue(_mock_db)
    with patch.object(ad, "_resolve_continuation_target",
                      return_value={"agent": "vod", "scene_id": "dzg",
                                    "scene_uid": 0, "node_id": "vod",
                                    "skill_name": "requirements-clarification",
                                    "skill_id": 0,
                                    "skill_path": "requirements-clarification",
                                    "context": "选择方案 A"}), \
         patch.object(ad, "run_a2a_dispatch",
                      return_value={"status": "ok", "seq": 171562}) as _run:
        out = ad.dispatch_issue_continuation(
            RK, 6024, context="选择方案 A", actor="realuser")

    assert out["status"] == "dispatched", out
    assert out["dispatched"] is True
    assert out["event_seq"] > 0
    _run.assert_called_once()
    assert _event_count(_mock_db) == 1
    assert _latest_event(_mock_db)[1] == "a2a_event"
    assert _latest_event(_mock_db)[2] == "vod"


def test_continuation_failure_is_explicit(_mock_db):
    from src.domains.runtime import a2a_dispatch as ad

    _seed_issue(_mock_db)
    with patch.object(ad, "_resolve_continuation_target",
                      return_value={"agent": "vod", "scene_id": "dzg",
                                    "scene_uid": 0, "node_id": "vod",
                                    "skill_name": "", "skill_id": 0,
                                    "skill_path": "", "context": "x"}), \
         patch.object(ad, "run_a2a_dispatch",
                      return_value={"status": "failed", "error": "no engine"}):
        out = ad.dispatch_issue_continuation(RK, 6024, context="x")

    assert out["status"] == "failed", out
    assert out["failed"] is True
    assert out["error"]


def test_continuation_ok_status_without_seq_is_failed(_mock_db):
    """run_a2a_dispatch 的 ok/seq=0 = 已 _fail_event 且无任务，不得当 dispatched。"""
    from src.domains.runtime import a2a_dispatch as ad

    _seed_issue(_mock_db)
    with patch.object(ad, "_resolve_continuation_target",
                      return_value={"agent": "vod", "scene_id": "dzg",
                                    "scene_uid": 0, "node_id": "vod",
                                    "skill_name": "", "skill_id": 0,
                                    "skill_path": "", "context": "x"}), \
         patch.object(ad, "run_a2a_dispatch",
                      return_value={"status": "ok", "seq": 0}):
        out = ad.dispatch_issue_continuation(RK, 6024, context="x")

    assert out["status"] == "failed", out
    assert out["failed"] is True and out["dispatched"] is False
    assert out["error"]
    _seq, _etype, _agent, status = _latest_event(_mock_db)
    assert status == "failed", status


def test_clarify_task_lookup_reads_runtime_domain(_mock_db):
    """task_id 反查走 runtime 域 owner 读口（三库下 mgmt 主库无 agent_tasks）。"""
    from src.domains.runtime import a2a_dispatch as ad

    seq = 424242
    with _mock_db:
        _mock_db.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "prompt, created_at) VALUES (?,?,?,?,?,datetime('now'))",
            ("t_rt", "s1", 1, seq, "p"))

    assert ad._clarify_task_id_for_event(seq) == "t_rt"


def test_continuation_skips_non_resumable_status(_mock_db):
    from src.domains.runtime import a2a_dispatch as ad

    _seed_issue(_mock_db, status="completed")
    with patch.object(ad, "run_a2a_dispatch") as _run:
        out = ad.dispatch_issue_continuation(RK, 6024, context="x")
    assert out["status"] == "skipped"
    _run.assert_not_called()
    assert _event_count(_mock_db) == 0


def _clarify(repo_key=RK, num=6024, message="选择方案 A，请继续"):
    from src.domains.runtime.routes.issues import clarify_issue
    return asyncio.run(clarify_issue(
        1, type("B", (), {"message": message})(),
        user={"id": 1, "username": "realuser"}))


def test_clarify_endpoint_returns_dispatch_result(_mock_db):
    _seed_issue(_mock_db)
    from src.domains.runtime.vcs.api_client import VcsApiClient
    with patch("src.domains.runtime.issues_center._get_task_issue_info",
               return_value=(RK, 6024, "conv1")), \
         patch("src.domains.runtime.vcs.human_token.write_tokens",
               return_value=[("bot_tok", "bot")]), \
         patch.object(VcsApiClient, "post_issue_comment",
                      return_value={"id": 1}), \
         patch("src.kernel.session_manager.add_message"), \
         patch("src.domains.runtime.issues_center._resume_issue_waiting", return_value=True), \
         patch("src.domains.runtime.a2a_dispatch.dispatch_issue_continuation",
               return_value={"status": "dispatched", "dispatched": True,
                             "queued": False, "failed": False,
                             "event_seq": 171562, "task_id": "t_new",
                             "reason": "", "error": ""}):
        out = _clarify()

    assert out["ok"] is True
    assert out["dispatch"]["status"] == "dispatched"
    assert out["event_seq"] == 171562
    assert out["task_id"] == "t_new"
    assert out["dispatched"] is True


def test_clarify_endpoint_dispatch_failure_non_success(_mock_db):
    from fastapi import HTTPException
    _seed_issue(_mock_db)
    from src.domains.runtime.vcs.api_client import VcsApiClient
    with patch("src.domains.runtime.issues_center._get_task_issue_info",
               return_value=(RK, 6024, "conv1")), \
         patch("src.domains.runtime.vcs.human_token.write_tokens",
               return_value=[("bot_tok", "bot")]), \
         patch.object(VcsApiClient, "post_issue_comment",
                      return_value={"id": 1}), \
         patch("src.kernel.session_manager.add_message"), \
         patch("src.domains.runtime.issues_center._resume_issue_waiting", return_value=True), \
         patch("src.domains.runtime.a2a_dispatch.dispatch_issue_continuation",
               return_value={"status": "failed", "dispatched": False,
                             "queued": False, "failed": True,
                             "event_seq": 0, "task_id": "",
                             "reason": "no engine", "error": "no engine"}):
        with pytest.raises(HTTPException) as ei:
            _clarify()
    assert ei.value.status_code == 502
    assert ei.value.detail["dispatch"]["status"] == "failed"


def test_846_regression_awaiting_clarify_creates_new_dispatch(_mock_db):
    """#846：round2 completed → awaiting_input → clarify → 秒级新事件与新任务。"""
    from src.domains.runtime import a2a_dispatch as ad

    _seed_issue(_mock_db)
    before = _event_count(_mock_db)
    with patch.object(ad, "_resolve_continuation_target",
                      return_value={"agent": "vod", "scene_id": "dzg",
                                    "scene_uid": 0, "node_id": "vod",
                                    "skill_name": "requirements-clarification",
                                    "skill_id": 0,
                                    "skill_path": "requirements-clarification",
                                    "context": "round2 答复"}), \
         patch.object(ad, "run_a2a_dispatch",
                      return_value={"status": "ok", "seq": 171563}):
        out = ad.dispatch_issue_continuation(
            RK, 6024, context="round2 答复", actor="realuser")

    assert out["status"] == "dispatched", out
    assert _event_count(_mock_db) == before + 1
    _seq, _etype, _agent, _status = _latest_event(_mock_db)
    assert _seq == out["event_seq"]
    assert _etype == "a2a_event" and _agent == "vod"


def test_continuation_quick_reply_after_completed_is_not_window_deduped(_mock_db):
    """#846 快答：上一轮 completed 仍在 120s 窗口内也必须建新事件（window_seconds=0）。"""
    from src.domains.runtime import a2a_dispatch as ad
    from src.domains.runtime.event_store import append_event

    _seed_issue(_mock_db)
    old_seq = append_event(
        repo_key=RK, event_type="a2a_event", title="round2 done", issue_id="#6024",
        source="a2a", agent_type="vod", actor="realuser", summary="round2",
        payload={"context": "round2 答复"}, status="completed", scene_id="dzg")
    assert old_seq > 0
    with patch.object(ad, "_resolve_continuation_target",
                      return_value={"agent": "vod", "scene_id": "dzg",
                                    "scene_uid": 0, "node_id": "vod",
                                    "skill_name": "", "skill_id": 0,
                                    "skill_path": "", "context": "秒回答复"}), \
         patch.object(ad, "run_a2a_dispatch",
                      return_value={"status": "ok", "seq": 171563}):
        out = ad.dispatch_issue_continuation(
            RK, 6024, context="秒回答复", actor="realuser")

    assert out["status"] == "dispatched", out
    assert out["event_seq"] > 0 and out["event_seq"] != old_seq
    assert _event_count(_mock_db) == 2


def test_continuation_busy_when_stage_guard_held(_mock_db):
    """同阶段 active 持有阶段守卫 → 未入队显式 busy（不伪报 queued/resumed）。"""
    from src.domains.runtime import a2a_dispatch as ad
    from src.domains.runtime.event_store import append_event
    from src.domains.runtime.event_store import (
        claim_event_guard, update_event_guard_seq, release_event_guard)

    _seed_issue(_mock_db)
    holder_seq = append_event(
        repo_key=RK, event_type="a2a_event", title="holder", issue_id="#6024",
        source="a2a", agent_type="vod", actor="realuser", summary="holder",
        payload={"context": "holder"}, status="running", scene_id="dzg")
    assert claim_event_guard(RK, "#6024", "vod") is True
    update_event_guard_seq(RK, "#6024", "vod", holder_seq)
    try:
        with patch.object(ad, "_resolve_continuation_target",
                          return_value={"agent": "vod", "scene_id": "dzg",
                                        "scene_uid": 0, "node_id": "vod",
                                        "skill_name": "", "skill_id": 0,
                                        "skill_path": "", "context": "x"}), \
             patch.object(ad, "run_a2a_dispatch") as _run:
            out = ad.dispatch_issue_continuation(RK, 6024, context="x")

        assert out["status"] == "busy", out
        assert out["busy"] is True and out["queued"] is False
        assert out["dispatched"] is False
        assert out["event_seq"] == holder_seq
        _run.assert_not_called()
        assert _event_count(_mock_db) == 1
    finally:
        release_event_guard(RK, "#6024", "vod", holder_seq)


def test_continuation_dispatch_exception_finalizes_event_and_releases_guard(_mock_db):
    """派发抛异常：已落 running 事件必须 failed 且释放阶段守卫（QA Standards）。"""
    from src.domains.runtime import a2a_dispatch as ad
    from src.domains.runtime.event_store import (
        claim_stage_guard, release_event_guard, get_event_guard_holder)

    _seed_issue(_mock_db)
    with patch.object(ad, "_resolve_continuation_target",
                      return_value={"agent": "vod", "scene_id": "dzg",
                                    "scene_uid": 0, "node_id": "vod",
                                    "skill_name": "", "skill_id": 0,
                                    "skill_path": "", "context": "x"}), \
         patch.object(ad, "run_a2a_dispatch",
                      side_effect=RuntimeError("engine boom")):
        out = ad.dispatch_issue_continuation(RK, 6024, context="x")

    assert out["status"] == "failed", out
    assert out["failed"] is True
    assert "engine boom" in out["error"]
    seq, _etype, _agent, status = _latest_event(_mock_db)
    assert status == "failed", status
    assert get_event_guard_holder(RK, "#6024", "vod") == {}
    ok, _holder = claim_stage_guard(RK, "#6024", "vod")
    assert ok is True
    release_event_guard(RK, "#6024", "vod", 0)


def test_clarify_endpoint_busy_non_success(_mock_db):
    from fastapi import HTTPException
    _seed_issue(_mock_db)
    from src.domains.runtime.vcs.api_client import VcsApiClient
    with patch("src.domains.runtime.issues_center._get_task_issue_info",
               return_value=(RK, 6024, "conv1")), \
         patch("src.domains.runtime.vcs.human_token.write_tokens",
               return_value=[("bot_tok", "bot")]), \
         patch.object(VcsApiClient, "post_issue_comment",
                      return_value={"id": 1}), \
         patch("src.kernel.session_manager.add_message"), \
         patch("src.domains.runtime.issues_center._resume_issue_waiting", return_value=True), \
         patch("src.domains.runtime.a2a_dispatch.dispatch_issue_continuation",
               return_value={"status": "busy", "dispatched": False,
                             "queued": False, "busy": True, "failed": False,
                             "event_seq": 171500, "task_id": "t_holder",
                             "reason": "active dispatch reused (cross_channel_active)",
                             "error": ""}):
        with pytest.raises(HTTPException) as ei:
            _clarify()
    assert ei.value.status_code == 409
    assert ei.value.detail["dispatch"]["status"] == "busy"

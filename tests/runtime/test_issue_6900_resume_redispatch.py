"""Issue #6900：resume 续办派发复用统一 A2A 派发解析（与 events 重派同源）。

覆盖：
1. verified=False（回退公开基址）→ 短路不发 POST、不写 stage、状态回滚原终态、422 结构化 detail。
2. verified=True 且派发 ok → 状态 processing、stage 在派发成功后推进。
3. 上游 4xx → 422 + ERROR + 计数；上游 5xx / 传输异常 → 502 + 计数；失败均回滚。
4. `issue_resume_redispatch_failed_total{status,source}` 计数自增。
5. 双入口一致性：resume 与 events `_redispatch_a2a_event` 同用 resolve_a2a_dispatch_target +
   dispatch_a2a，verified=False 时两入口均不发 POST。
"""
import asyncio
import os
import sys
from unittest.mock import MagicMock, patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi import HTTPException

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

_REPO = "gitcode:i6900-owner/repo"
_NUM = 6900


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "issue", "event_active_guard"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (_REPO,))
            except Exception:  # noqa: BLE001, S110
                pass
        db.commit()


def _mk_issue(status="cancelled", completed_reason="user_cancelled"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, completed_reason, completed_at, stage, owner_agent) "
            "VALUES ('u1', 'tester', ?, ?, 'i6900-test', '', ?, ?, "
            "'2026-12-01 00:00:00', 'coding', 'coding')",
            (_REPO, _NUM, status, completed_reason))
        db.commit()


def _issue_pk():
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT id FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1",
            (_REPO, _NUM)).fetchone()
        return row[0] if row else 0


def _issue_row():
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT status, completed_reason, completed_at FROM issue "
            "WHERE repo_key=? AND issue_number=? LIMIT 1",
            (_REPO, _NUM)).fetchone()
        return row


def _mk_event_completed():
    from src.api.event_store import append_event
    return append_event(
        repo_key=_REPO, event_type="a2a_event", title="i6900-test",
        issue_id=f"#{_NUM}", source="a2a", agent_type="coding", actor="tester",
        summary="i6900 fixture", payload={}, status="completed",
        scene_id="", entity_type="")


def _target(verified=True, base="http://127.0.0.1:9100", source="runtime_server_url_fallback"):
    return {"base": base, "source": source, "verified": verified,
            "candidates": [{"base_url": base, "source": source, "ok": verified,
                            "detail": "resolved"}],
            "candidate_base_url": base,
            "reason": "trusted source" if verified else "候选基址双重校验未通过"}


def _dispatch(exc=None, result=None):
    m = MagicMock()
    if exc is not None:
        m.side_effect = exc
    else:
        m.return_value = result or {"status": "ok", "seq": 42}
    return m


def _resume(pk):
    from src.domains.runtime.routes.issues import resume_issue
    return asyncio.run(resume_issue(pk, user={"id": "u1"}))


import pytest


@pytest.fixture(autouse=True)
def _clean_between():
    _clean()
    yield
    _clean()


class TestResumeRedispatch:
    def test_fallback_short_circuits_without_post(self):
        """回退公开基址不可派发：不发 POST、不写 stage、回滚原终态、422 detail 四字段。"""
        from src.api import a2a_dispatch as a2ad
        _mk_issue("cancelled", "user_cancelled")
        before = _issue_row()
        _mk_event_completed()
        dispatch_m = _dispatch()
        stage_m = MagicMock()
        with patch.object(a2ad, "resolve_a2a_dispatch_target",
                          return_value=_target(verified=False)), \
             patch.object(a2ad, "dispatch_a2a", dispatch_m), \
             patch("src.api.session_store.set_issue_stage", stage_m):
            try:
                _resume(_issue_pk())
                raise AssertionError("resume must fail on unverified fallback base")
            except HTTPException as he:
                assert he.status_code == 422
                for f in ("candidate_base_url", "source", "reason"):
                    assert he.detail.get(f), f"detail missing {f}: {he.detail}"
                assert he.detail["source"] == "runtime_server_url_fallback"
        dispatch_m.assert_not_called()
        stage_m.assert_not_called()
        after = _issue_row()
        assert after == before, f"terminal row not rolled back: {after} != {before}"

    def test_verified_base_dispatches_and_advances_stage(self):
        """可用基址：取消 Issue 续办派发成功 → processing + stage 在派发后推进。"""
        from src.api import a2a_dispatch as a2ad
        _mk_issue("cancelled", "user_cancelled")
        _mk_event_completed()
        dispatch_m = _dispatch()
        stage_m = MagicMock()
        with patch.object(a2ad, "resolve_a2a_dispatch_target",
                          return_value=_target(verified=True)), \
             patch.object(a2ad, "dispatch_a2a", dispatch_m), \
             patch("src.api.session_store.set_issue_stage", stage_m), \
             patch("src.domains.runtime.engine.terminal_replay."
                   "replay_terminal_comments", return_value={"replayed": 0}):
            res = _resume(_issue_pk())
        assert res["status"] == "processing"
        dispatch_m.assert_called_once()
        assert dispatch_m.call_args.args[0] == "http://127.0.0.1:9100"
        stage_m.assert_called_once()
        assert _issue_row()[0] == "processing"

    def test_upstream_4xx_rolls_back_and_counts(self):
        """上游 4xx → 422、ERROR 计数、回滚。"""
        from src.api import a2a_dispatch as a2ad
        from src.domains.runtime.routes import issues as issues_rt
        _mk_issue("failed", "no_active_nodes")
        before = _issue_row()
        _mk_event_completed()
        counter = MagicMock()
        exc = a2ad.A2AUpstreamError("A2A 上游返回 HTTP 403",
                                    base_url="http://127.0.0.1:9100",
                                    upstream_status=403, reason="上游返回 HTTP 403")
        dispatch_m = _dispatch(exc=exc)
        with patch.object(a2ad, "resolve_a2a_dispatch_target",
                          return_value=_target(verified=True)), \
             patch.object(a2ad, "dispatch_a2a", dispatch_m), \
             patch.object(issues_rt, "issue_resume_redispatch_failed_total", counter), \
             patch("src.api.session_store.set_issue_stage") as stage_m:
            try:
                _resume(_issue_pk())
                raise AssertionError("resume must fail on upstream 4xx")
            except HTTPException as he:
                assert he.status_code == 422
                assert he.detail.get("upstream_status") == 403
        stage_m.assert_not_called()
        assert _issue_row() == before
        counter.labels.assert_called_once_with(status="422", source="runtime_server_url_fallback")
        counter.labels.return_value.inc.assert_called_once()

    def test_upstream_5xx_maps_502_and_counts(self):
        """上游 5xx → 502、计数、回滚。"""
        from src.api import a2a_dispatch as a2ad
        from src.domains.runtime.routes import issues as issues_rt
        _mk_issue("failed", "no_active_nodes")
        before = _issue_row()
        _mk_event_completed()
        counter = MagicMock()
        exc = a2ad.A2AUpstreamError("A2A 上游返回 HTTP 502",
                                    base_url="http://127.0.0.1:9100",
                                    upstream_status=502, reason="上游返回 HTTP 502")
        with patch.object(a2ad, "resolve_a2a_dispatch_target",
                          return_value=_target(verified=True)), \
             patch.object(a2ad, "dispatch_a2a", _dispatch(exc=exc)), \
             patch.object(issues_rt, "issue_resume_redispatch_failed_total", counter):
            try:
                _resume(_issue_pk())
                raise AssertionError("resume must fail on upstream 5xx")
            except HTTPException as he:
                assert he.status_code == 502
                assert he.detail.get("upstream_status") == 502
        assert _issue_row() == before
        counter.labels.assert_called_once_with(status="502", source="runtime_server_url_fallback")

    def test_transport_error_maps_502_and_counts(self):
        """传输异常 → 502、计数、回滚（无上游状态码）。"""
        from src.api import a2a_dispatch as a2ad
        from src.domains.runtime.routes import issues as issues_rt
        _mk_issue("cancelled", "user_cancelled")
        before = _issue_row()
        _mk_event_completed()
        counter = MagicMock()
        exc = a2ad.A2ATransportError("A2A 传输异常",
                                     base_url="http://127.0.0.1:9100",
                                     reason="传输层异常：ConnectError")
        with patch.object(a2ad, "resolve_a2a_dispatch_target",
                          return_value=_target(verified=True)), \
             patch.object(a2ad, "dispatch_a2a", _dispatch(exc=exc)), \
             patch.object(issues_rt, "issue_resume_redispatch_failed_total", counter):
            try:
                _resume(_issue_pk())
                raise AssertionError("resume must fail on transport error")
            except HTTPException as he:
                assert he.status_code == 502
                assert he.detail.get("upstream_status") == 0
        assert _issue_row() == before
        counter.labels.assert_called_once_with(status="502", source="runtime_server_url_fallback")


class TestDualEntryConsistency:
    def test_both_entries_share_resolver_and_short_circuit(self):
        """双入口一致性：resume 与 events 重派同用 resolve_a2a_dispatch_target，
        verified=False 时均不调 dispatch_a2a、均 422。"""
        from src.api import a2a_dispatch as a2ad
        from src.domains.runtime.routes.events import _redispatch_a2a_event
        _mk_issue("cancelled", "user_cancelled")
        _mk_event_completed()
        dispatch_m = _dispatch()

        evt = {"repo_key": _REPO, "agent_type": "coding",
               "payload": {"repository": "i6900-owner/repo", "issue_number": _NUM}}
        with patch.object(a2ad, "resolve_a2a_dispatch_target",
                          return_value=_target(verified=False)), \
             patch.object(a2ad, "dispatch_a2a", dispatch_m):
            try:
                _redispatch_a2a_event(1, evt)
                raise AssertionError("events redispatch must fail on unverified base")
            except HTTPException as he:
                assert he.status_code == 422
            try:
                _resume(_issue_pk())
                raise AssertionError("resume must fail on unverified base")
            except HTTPException as he:
                assert he.status_code == 422
        dispatch_m.assert_not_called()

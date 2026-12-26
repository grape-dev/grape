import os
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:issue418-owner/repo"
_REPO_FULL = "issue418-owner/repo"


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "devops_agent_session", "managed_repos",
                  "agent_runtimes", "runtime_credentials", "issue",
                  "event_active_guard"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (_REPO,))
            except Exception:
                pass
        try:
            c.execute("DELETE FROM agent_runtimes WHERE credential_id IN "
                      "(SELECT id FROM runtime_credentials WHERE name LIKE 'issue418-cred-%')")
        except Exception:
            pass
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'issue418-cred-%'")
        try:
            c.execute("DELETE FROM meta WHERE key IN ('pipeline_mode', 'execution_mode')")
        except Exception:
            pass
        db.commit()


def _seed_managed_repo():
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                "VALUES (?, 'issue418-owner', 'repo', ?)",
                (_REPO, _REPO_FULL))
            db.commit()
        except Exception:
            pass


def _a2a_body(agent="coding", issue_number="7"):
    return {
        "agent": agent,
        "payload": {
            "repository": _REPO_FULL,
            "account": _REPO_FULL,
            "issue_number": issue_number,
            "pr_number": "",
            "context": "issue418 测试 A2A 早退回写",
            "queue": False,
        },
    }


def _latest_a2a_event():
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT seq, status, exit_code, completed_at, result FROM events "
            "WHERE repo_key=? AND event_type='a2a_event' ORDER BY seq DESC LIMIT 1",
            (_REPO,))
        return c.fetchone()


def _mk_event(status="running") -> int:
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=_REPO, event_type="a2a_event",
        title="issue418-test", issue_id="#0", source="a2a",
        agent_type="coding", actor="tester",
        summary="issue418 fixture", payload={}, status=status,
        scene_id="", entity_type="",
    )


def _post(client, body):
    return client.post("/api/a2a", json=body)


class _BoomCursor:

    def __init__(self, inner):
        self._inner = inner

    def execute(self, sql, *a, **k):
        if "CASE name WHEN 'opencode'" in (sql or ""):
            raise RuntimeError("模拟 auto-select 查询异常")
        return self._inner.execute(sql, *a, **k)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _BoomDb:
    def __init__(self, inner):
        self._inner = inner

    def cursor(self):
        return _BoomCursor(self._inner.cursor())

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _force_engines_offline():
    with db_lock:
        c = db.cursor()
        rows = c.execute("SELECT id, status, healthy FROM agent_runtimes").fetchall()
        c.execute("UPDATE agent_runtimes SET status='offline' WHERE status<>'offline'")
        db.commit()
    return rows


def _restore_engines(rows):
    with db_lock:
        c = db.cursor()
        for rid, status, healthy in rows or []:
            c.execute("UPDATE agent_runtimes SET status=?, healthy=? WHERE id=?",
                      (status, healthy, rid))
        db.commit()


class TestA2AEarlyExitFailEvent:

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        _clean()
        _seed_managed_repo()
        monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
        monkeypatch.delenv("DEVOPS_EXECUTION_MODE", raising=False)
        _prev_engines = _force_engines_offline()
        yield
        _restore_engines(_prev_engines)
        _clean()

    def test_pick_engine_none_writes_reason(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        with patch("src.domains.runtime.engine.engine_select.pick_engine", return_value=None):
            client = TestClient(app)
            r = _post(client, _a2a_body())
        assert r.status_code == 200, r.text
        assert r.json().get("status") == "failed", r.text
        row = _latest_a2a_event()
        assert row is not None, "未生成 a2a_event 行"
        _seq, status, exit_code, completed_at, result = row
        assert status == "failed", f"status 应 failed，实际 {status}"
        assert exit_code == 1, f"exit_code 应 1，实际 {exit_code}"
        assert completed_at, f"completed_at 应非空，实际 {completed_at!r}"
        assert result and ("无可用引擎" in result or "原因码：scene_missing" in result), \
            f"result 应含具体失败原因（无可用引擎 / scene_missing），实际 {result!r}"

    def test_auto_select_empty_writes_reason(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        with patch("src.domains.runtime.engine.engine_select.pick_engine", return_value=0):
            client = TestClient(app)
            r = _post(client, _a2a_body())
        assert r.status_code == 200, r.text
        row = _latest_a2a_event()
        assert row is not None, "未生成 a2a_event 行"
        _seq, status, exit_code, completed_at, result = row
        assert status == "failed", f"status 应 failed，实际 {status}"
        assert exit_code == 1, f"exit_code 应 1，实际 {exit_code}"
        assert completed_at, f"completed_at 应非空，实际 {completed_at!r}"
        assert result and "auto-select 空集" in result, f"result 应含空集原因，实际 {result!r}"

    def test_auto_select_exception_writes_reason(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        with patch("src.domains.runtime.engine.engine_select.pick_engine", return_value=0), \
             patch("src.kernel.session_manager.db", _BoomDb(db)):
            client = TestClient(app)
            r = _post(client, _a2a_body())
        assert r.status_code == 200, r.text
        row = _latest_a2a_event()
        assert row is not None, "未生成 a2a_event 行"
        _seq, status, exit_code, completed_at, result = row
        assert status == "failed", f"status 应 failed，实际 {status}"
        assert exit_code == 1, f"exit_code 应 1，实际 {exit_code}"
        assert completed_at, f"completed_at 应非空，实际 {completed_at!r}"
        assert result and "auto-select 异常" in result, f"result 应含异常原因，实际 {result!r}"

    def test_dispatch_fallback_exception_writes_reason(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        with patch("src.domains.runtime.engine.engine_select.pick_engine",
                   side_effect=RuntimeError("模拟派发启动异常")):
            client = TestClient(app)
            r = _post(client, _a2a_body())
        assert r.status_code == 200, r.text
        _resp = r.json()
        assert _resp.get("seq") and _resp.get("event_seq") == _resp.get("seq"), r.text
        assert _resp.get("dispatch_outcome") == "dispatched_failed", r.text
        assert _resp.get("failure_info", {}).get("error_code") == "a2a_dispatch_exception", r.text
        row = _latest_a2a_event()
        assert row is not None, "未生成 a2a_event 行"
        _seq, status, exit_code, completed_at, result = row
        assert status == "failed", f"status 应 failed，实际 {status}"
        assert exit_code == 1, f"exit_code 应 1，实际 {exit_code}"
        assert completed_at, f"completed_at 应非空，实际 {completed_at!r}"
        assert result and "A2A 派发启动异常" in result, f"result 应含启动异常原因，实际 {result!r}"


class TestFailEventIdempotent:

    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        yield
        _clean()

    def test_terminal_not_overwritten(self):
        from src.domains.runtime.pipeline.event_pipeline import _fail_event
        seq = _mk_event(status="running")
        _fail_event(seq, "第一次原因：无可用引擎")
        with db_lock:
            c = db.cursor()
            first = c.execute(
                "SELECT status, exit_code, completed_at, result FROM events WHERE seq=?",
                (seq,)).fetchone()
        _fail_event(seq, "第二次原因：不应覆盖")
        with db_lock:
            c = db.cursor()
            second = c.execute(
                "SELECT status, exit_code, completed_at, result FROM events WHERE seq=?",
                (seq,)).fetchone()
        assert first[0] == "failed" and first[1] == 1 and first[2] and "第一次原因" in first[3]
        assert second[3] == first[3], f"终态 result 不应被覆盖：{first[3]!r} → {second[3]!r}"
        assert second[2] == first[2], "终态 completed_at 不应被覆盖"


class TestTaskSideFailWriteback369:

    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        yield
        _clean()

    def test_pool_unreachable_syncs_event(self):
        from src.domains.runtime.engine import service
        seq = _mk_event(status="running")
        tid = f"t-issue418-{uuid.uuid4().hex[:8]}"
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, prompt, repo_key, agent_type, skill, "
                "status, runtime_id, started_at, created_at, event_seq, errors) "
                "VALUES (?, 'sess-issue418-x', 'p', ?, 'coding', 's', 'queued', 0, NULL, ?, ?, NULL)",
                (tid, _REPO, datetime.now(timezone.utc).isoformat(), seq))
            db.commit()
            service._fail_task_pool_unreachable(c, tid, [123], pool_tag="coding")
        with db_lock:
            c = db.cursor()
            trow = c.execute(
                "SELECT status, exit_code, errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()
            erow = c.execute(
                "SELECT status, exit_code, completed_at, result FROM events WHERE seq=?",
                (seq,)).fetchone()
        assert trow[0] == "failed", f"任务应 failed，实际 {trow[0]}"
        assert trow[1] == 1, f"任务 exit_code 应 1，实际 {trow[1]}"
        assert erow[0] == "failed", f"事件应 failed，实际 {erow[0]}"
        assert erow[1] == 1, f"事件 exit_code 应 1，实际 {erow[1]}"
        assert erow[2], f"事件 completed_at 应非空，实际 {erow[2]!r}"
        assert erow[3] and "不可达" in erow[3], f"事件 result 应含判死原因，实际 {erow[3]!r}"

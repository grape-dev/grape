"""Issue #7975 — insight 域读写通道迁移测试。"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

REPO = "gitcode:org/repo"
BOT = "grape_bot"


def _reset_cleanup():
    from src.domains.insight.routes import latency
    latency._last_cleanup = 0


def _clear_latency_rows():
    from src.kernel.owner_db import db_pair
    db, _lock = db_pair("insight")
    with _lock:
        c = db.cursor()
        c.execute("DELETE FROM api_latency_log")
        db.commit()


def _count_latency_rows(path=None):
    from src.kernel.bulk_read import reader
    with reader("insight") as c:
        if path is None:
            return c.execute("SELECT COUNT(*) FROM api_latency_log").fetchone()[0]
        return c.execute(
            "SELECT COUNT(*) FROM api_latency_log WHERE path=?", (path,)).fetchone()[0]


def _exec(sql, params=()):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(sql, tuple(params))
        db.commit()
        return c


def _clean_board_tables():
    _exec("DELETE FROM issue WHERE repo_key=?", (REPO,))
    _exec("DELETE FROM obs_llm_usage WHERE repo_key=?", (REPO,))
    _exec("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))


def _grant_repo_access(user_id=797501):
    from src.domains.mgmt.user import db as user_db
    _exec("DELETE FROM managed_repos WHERE repo_key=?", (REPO,))
    user_db.add_managed_repo(REPO, "org", "repo")
    _exec("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", (user_id, REPO))
    user_db.mark_user_repo_join(user_id, REPO)


def _seed_board_data():
    from src.domains.insight.observability.llm_usage import record_usage
    _exec(
        "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title,"
        " status, is_subtask_mode, created_by) VALUES (0,?,?,?,'t',?,?,?)",
        ("", REPO, 901, "active", 0, "alice"))
    _exec(
        "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt,"
        " repo_key, agent_type, issue_id, status) VALUES"
        " ('t_7975','sess',7,'p',?,'coding','#901','completed')", (REPO,))
    record_usage("t_7975", [{"model": "glm-5.3", "input": 60, "output": 10, "turn": 0}],
                 source="hermes")


def test_report_latency_writes_through_insight_db_pair(monkeypatch):
    from fastapi.testclient import TestClient
    from src.kernel import owner_db
    from src.domains.insight.routes import latency
    from src.api.main import app

    _clear_latency_rows()
    calls = []
    real = owner_db.db_pair

    def spy(domain):
        calls.append(domain)
        return real(domain)

    monkeypatch.setattr(latency, "db_pair", spy)
    monkeypatch.setattr(latency, "_last_cleanup", time.time())
    cli = TestClient(app)
    r = cli.post("/api/latency/report", json={"entries": [
        {"url": "/x", "method": "GET", "status": 200, "durationMs": 12}]})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "count": 1}
    assert calls == ["insight"]
    assert _count_latency_rows("/x") == 1


def test_maybe_cleanup_uses_insight_db_pair_and_keeps_throttle(monkeypatch):
    from src.kernel import owner_db
    from src.domains.insight.routes import latency

    _clear_latency_rows()
    _reset_cleanup()
    calls = []
    real = owner_db.db_pair

    def spy(domain):
        calls.append(domain)
        return real(domain)

    monkeypatch.setattr(latency, "db_pair", spy)
    db, _lock = real("insight")
    with _lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO api_latency_log (method, path, status, duration_ms, source, created_at) "
            "VALUES ('GET', '/old', 200, 1, 'frontend', '2020-01-01 00:00:00')")
        db.commit()

    latency._maybe_cleanup()
    assert calls == ["insight"]
    assert _count_latency_rows("/old") == 0

    calls.clear()
    latency._maybe_cleanup()
    assert calls == []


def test_efficiency_board_reads_obs_llm_usage_via_insight_reader(monkeypatch):
    from contextlib import contextmanager
    from fastapi.testclient import TestClient
    from src.kernel import bulk_read
    from src.api.deps import require_org_member
    from src.api.main import app

    _clean_board_tables()
    _grant_repo_access()
    _seed_board_data()

    calls = []
    real = bulk_read.reader

    @contextmanager
    def spy(domain=""):
        calls.append(domain)
        with real(domain) as c:
            yield c

    monkeypatch.setattr(bulk_read, "reader", spy)
    user = {"id": 797501, "username": "board-user", "org_id": 0, "org_role": "owner"}
    app.dependency_overrides[require_org_member] = lambda: user
    try:
        body = TestClient(app).get(
            "/api/dashboard/efficiency", params={"repo": "org/repo"}).json()
    finally:
        app.dependency_overrides.pop(require_org_member, None)
        _clean_board_tables()
    assert body["total_tokens"] == 70
    assert "insight" in calls
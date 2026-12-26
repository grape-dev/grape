import logging

from fastapi import HTTPException

from src.domains.runtime.vcs import release_guard
import src.api.git_repo_api as git_repo_api
import src.kernel.release_guard_metrics as rgm


def _user(**kw):
    base = {"id": 1, "username": "bot", "auth_type": "session_token",
            "agent_type": "coding", "session_key": "t_6690", "repo_key": "gitcode:o/hello"}
    base.update(kw)
    return base


def test_invalid_form_fail_fast_with_originating_task(monkeypatch, caplog):
    for raw in ("issue 9999 任务", "task-1234", "#task_9999abc"):
        monkeypatch.setattr(release_guard, "_read_task_issue_id",
                            lambda key, _r=raw: _r)
        with caplog.at_level(logging.WARNING):
            assert release_guard.resolve_session_task_issue(_user()) is None
        msgs = [r.getMessage() for r in caplog.records
                if "invalid_task_issue" in r.getMessage()]
        assert msgs, raw
        assert "session_key=t_6690" in msgs[0] and f"target_ident={raw.strip()}" in msgs[0]
        caplog.clear()


def test_nonexistent_number_keeps_asserting(monkeypatch, caplog):
    monkeypatch.setattr(release_guard, "_read_task_issue_id", lambda key: "#999999")
    monkeypatch.setattr(release_guard, "_task_issue_card_exists",
                        lambda key, rk, n: False)
    with caplog.at_level(logging.WARNING):
        assert release_guard.resolve_session_task_issue(_user()) == 999999
    msgs = [r.getMessage() for r in caplog.records if "keep asserting" in r.getMessage()]
    assert msgs and "session_key=t_6690" in msgs[0] and "999999" in msgs[0]


def test_probe_unavailable_keeps_legacy_fail_open(monkeypatch):
    monkeypatch.setattr(release_guard, "_read_task_issue_id", lambda key: "#3800")
    monkeypatch.setattr(release_guard, "_task_issue_card_exists",
                        lambda key, rk, n: None)
    assert release_guard.resolve_session_task_issue(_user()) == 3800


def test_blocked_log_carries_originating_task_and_target(monkeypatch, caplog):
    monkeypatch.setattr(release_guard, "resolve_session_task_issue", lambda u: 3800)
    monkeypatch.setattr(release_guard, "check_issue_consistency",
                        lambda **kw: (False, "关联 Issue 未包含当前任务 Issue", "related"))
    observed = {}
    monkeypatch.setattr(rgm, "observe_blocked",
                        lambda branch, **kw: observed.update(kw) or {})
    with caplog.at_level(logging.WARNING):
        try:
            git_repo_api._release_guard_reject(
                _user(), operation="pulls update #1053", target_issue=1053,
                title="feat: x", body="b", related_issue_nums=[1018],
                operation_kind="pulls_update", target_ident="1053",
                owner="o", repo="hello", provider="gitcode")
        except HTTPException as e:
            assert e.status_code == 409
        else:
            raise AssertionError("不一致写入必须被 409 拦截")
    msgs = [r.getMessage() for r in caplog.records if "release guard blocked" in r.getMessage()]
    assert msgs and "session_key=t_6690" in msgs[0] \
        and "task_issue=3800" in msgs[0] and "target_ident=1053" in msgs[0]
    assert observed.get("operation_kind") == "pulls_update"
    assert observed.get("target_ident") == "1053"


def test_cross_issue_allow_path_not_regressed(monkeypatch):
    monkeypatch.setattr(release_guard, "resolve_session_task_issue", lambda u: 3800)
    monkeypatch.setattr(release_guard, "_read_task_issue_id", lambda key: "#3800")
    ok, msg = release_guard.check_issue_consistency(
        task_issue=3800, target_issue=3557, body="跨单协同正文", operation="issues comment",
        allow_cross_issue=True)
    assert ok, msg


def _make_probe_db(tmp_path):
    import sqlite3
    p = tmp_path / "probe_sessions.db"
    conn = sqlite3.connect(str(p))
    conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, repo_key TEXT DEFAULT '')")
    conn.execute("CREATE TABLE issue (repo_key TEXT, issue_number INTEGER)")
    conn.execute("INSERT INTO agent_tasks (id, repo_key) VALUES ('t_probe', 'gitcode/grape-dev/grape')")
    conn.execute("INSERT INTO issue (repo_key, issue_number) VALUES ('gitcode/grape-dev/grape', 6690)")
    conn.commit()
    conn.close()
    return str(p)


def test_card_probe_real_route_sqlite_fastpath(tmp_path, monkeypatch):
    import src.domains.runtime.vcs.release_guard as rg
    from src.kernel import session_manager as sm

    db_path = _make_probe_db(tmp_path)
    monkeypatch.setattr(sm, "_is_mysql_backend", lambda: False)
    monkeypatch.setattr(sm, "_db_path", db_path, raising=False)
    assert rg._task_issue_card_exists(
        "t_probe", "gitcode/grape-dev/grape", 6690) is True
    assert rg._task_issue_card_exists(
        "t_probe", "gitcode/grape-dev/grape", 999999) is False
    assert rg._task_issue_card_exists("t_probe", "", 6690) is True


def test_card_probe_real_route_domain_table_not_agent_tasks(tmp_path, monkeypatch):
    import threading
    import sqlite3
    import src.domains.runtime.vcs.release_guard as rg
    from src.kernel import session_manager as sm
    from src.kernel import db_registry

    db_path = _make_probe_db(tmp_path)
    monkeypatch.setattr(sm, "_is_mysql_backend", lambda: False)
    monkeypatch.setattr(sm, "_db_path", "", raising=False)
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda d: True)

    captured = []

    class FakeConn:
        def execute(self, sql, params=()):
            captured.append(sql)
            if not hasattr(self, "_db"):
                self._db = sqlite3.connect(db_path)
            return self._db.execute(sql, params)
        def cursor(self):
            real = sqlite3.connect(db_path).cursor()
            class Cur:
                def execute(self, sql, params=()):
                    captured.append(sql)
                    return real.execute(sql, params)
                def fetchone(self):
                    return real.fetchone()
            return Cur()
    monkeypatch.setattr(db_registry, "domain_db", lambda d: FakeConn())
    monkeypatch.setattr(db_registry, "domain_lock", lambda d: threading.Lock())

    assert rg._task_issue_card_exists(
        "t_probe", "gitcode/grape-dev/grape", 6690) is True
    card_sqls = [s for s in captured if "issue_number" in s]
    assert card_sqls, f"no card query captured: {captured}"
    for s in card_sqls:
        tbl = s.split("FROM")[1].split("WHERE")[0].strip()
        assert tbl == "issue", f"card probe queried wrong table: {s}"

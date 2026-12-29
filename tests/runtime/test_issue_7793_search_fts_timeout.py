"""Issue #7793 regression: indexed keyword search, result cap and search_timeout."""
from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import contextmanager

import pytest
from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock

_REPO = "issue7793-owner/repo"
_REPO_KEY = "gitcode:" + _REPO


def _clean(repo_key=_REPO_KEY):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (repo_key,))
        db.commit()


def _mk_issue(repo_key, number, title, created_at):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, created_at) VALUES ('u1', 'tester', ?, ?, ?, 'active', ?)",
            (repo_key, number, title, created_at))
        db.commit()


def _mk_event(repo_key, title, agent_type="note", status="completed",
              issue_id="#1", summary=None, actor=""):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=repo_key, event_type="note", title=title, issue_id=issue_id,
        source="test", agent_type=agent_type, actor=actor,
        summary=summary if summary is not None else "summary " + title,
        status=status)


def _insert_event_seq(repo_key, seq, title, agent_type="note", issue_id="#1",
                      summary="", actor=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, issue_id, "
            "title, summary, actor, status) VALUES (?,?,?,?,?,?,?,?,'completed')",
            (seq, repo_key, "note", agent_type, issue_id, title, summary, actor))
        db.commit()


def _issue_args(**overrides):
    args = dict(owner="issue7793-owner", repo="repo", status="", sort_order="desc",
                mode="time", assignees="", creators="", statuses="", scene_id="",
                page=1, per_page=20, recent_terminal=None, include_deleted=0,
                include_synthetic=0, user={"id": 1, "org_id": 0})
    args.update(overrides)
    return args


def _patch_issue_enrichment(monkeypatch, ri):
    monkeypatch.setattr(ri, "_query_pr_subscription_events", lambda *a, **k: [])
    monkeypatch.setattr(ri, "_list_events_by_issue", lambda *a, **k: {})
    monkeypatch.setattr(ri, "_issue_stage_map", lambda *a, **k: {})
    monkeypatch.setattr(ri, "_issue_attachments_batch", lambda *a, **k: {})
    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [_REPO_KEY])
    monkeypatch.setattr(ri, "guard_repo_read", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_enforce_session_repo_scope", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_repo_live_keys", lambda ks: ks)
    monkeypatch.setattr(ri, "_repo_scene_options", lambda *a, **k: [])
    monkeypatch.setattr(ri, "_count_issues", lambda where, params, label="": 0)


class TestIssueSearchFts:
    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        yield
        _clean()

    def test_issue_search_matches_via_fts_and_short_fallback(self, monkeypatch):
        import src.domains.runtime.issues_center as ic
        import src.domains.runtime.routes.issues as ri
        _mk_issue(_REPO_KEY, 1, "dsh plugin issuer timeout", "2026-12-23 10:00:03")
        _mk_issue(_REPO_KEY, 2, "unrelated issue", "2026-12-23 10:00:02")
        _mk_issue(_REPO_KEY, 3, "issuer search second", "2026-12-23 10:00:01")
        _patch_issue_enrichment(monkeypatch, ri)

        recorded = []
        real_read = ic.runtime_read

        @contextmanager
        def _recording_read(proxy):
            with real_read(proxy) as c:
                class _Cursor:
                    def execute(self, sql, params=()):
                        if "FROM issue WHERE" in sql:
                            recorded.append((sql, list(params)))
                        return c.execute(sql, params)

                    def fetchall(self):
                        return c.fetchall()

                    def fetchone(self):
                        return c.fetchone()

                    def __getattr__(self, name):
                        return getattr(c, name)

                yield _Cursor()

        monkeypatch.setattr(ic, "runtime_read", _recording_read)

        out = ri.list_repo_issues(q="issuer", **_issue_args())
        nums = {str(it.get("issue_number")) for it in out["issues"]}
        assert nums == {"1", "3"}, nums

        # The EXPLAIN target is the route's own generated SQL/params.
        assert recorded, "route did not record its issue query"
        sql, params = recorded[0]
        with db_lock:
            c = db.cursor()
            plan = c.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
        assert any("grape_t_issue_search_fts" in str(r) for r in plan), plan
        assert not any("SCAN issue" in str(r) and "grape_t_issue_search_fts" not in str(r)
                       for r in plan), plan

        # short keyword (<3 chars) keeps the LIKE fallback and still matches
        out_short = ri.list_repo_issues(q="ds", **_issue_args())
        assert {str(it.get("issue_number")) for it in out_short["issues"]} == {"1"}

    def test_result_cap_limits_issue_search(self, monkeypatch):
        import src.domains.runtime.routes.issues as ri
        _cap_repo_key = "gitcode:issue7793-owner/caprepo"
        monkeypatch.setenv("SEARCH_MAX_RESULTS", "1")
        _clean(_cap_repo_key)
        try:
            for i in range(3):
                _mk_issue(_cap_repo_key, 10 + i, f"issuer cap {i}",
                          f"2026-12-23 10:00:0{i}")
            _patch_issue_enrichment(monkeypatch, ri)
            out = ri.list_repo_issues(
                q="issuer",
                **_issue_args(owner="issue7793-owner", repo="caprepo"))
            assert len(out["issues"]) <= 1
            assert out["per_page"] == 1
        finally:
            _clean(_cap_repo_key)

    def test_issue_route_timeout_returns_search_timeout(self, monkeypatch):
        import src.domains.runtime.routes.issues as ri
        monkeypatch.setenv("SEARCH_TIMEOUT_SECONDS", "0.05")
        _patch_issue_enrichment(monkeypatch, ri)

        def _slow(*a, **k):
            time.sleep(0.25)
            return []

        monkeypatch.setattr("src.domains.runtime.issues_center._query_tasks", _slow)
        with pytest.raises(HTTPException) as exc:
            ri.list_repo_issues(q="issuer", **_issue_args(repo="repo-timeout"))
        assert exc.value.status_code == 504
        assert exc.value.detail["code"] == "search_timeout"
        assert exc.value.detail["timeout_seconds"] == pytest.approx(0.05)

    def test_issue_route_db_interrupt_and_swallow_return_504(self, monkeypatch):
        """A real SQLite interrupt passes through _query_tasks without being swallowed."""
        import src.domains.runtime.issues_center as ic
        import src.domains.runtime.routes.issues as ri
        monkeypatch.setenv("SEARCH_TIMEOUT_SECONDS", "0.05")
        _patch_issue_enrichment(monkeypatch, ri)
        real_read = ic.runtime_read

        @contextmanager
        def _slow_db(proxy):
            with real_read(proxy) as c:
                class _SlowCursor:
                    def execute(self, _sql, _params=()):
                        return c.execute(
                            "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL "
                            "SELECT x+1 FROM n WHERE x < 20000000) "
                            "SELECT COUNT(*) FROM n")

                    def fetchall(self):
                        return c.fetchall()

                    def fetchone(self):
                        return c.fetchone()

                    def __getattr__(self, name):
                        return getattr(c, name)

                yield _SlowCursor()

        monkeypatch.setattr(ic, "runtime_read", _slow_db)
        with pytest.raises(HTTPException) as exc:
            ri.list_repo_issues(q="issuer", **_issue_args(repo="repo-interrupt"))
        assert exc.value.status_code == 504
        assert exc.value.detail["code"] == "search_timeout"

    def test_count_issues_propagates_timeout(self, monkeypatch):
        import src.domains.runtime.routes.issues as ri
        from src.domains.runtime.search_policy import SearchTimeoutError

        class _TimeoutCursor:
            def execute(self, *_a, **_k):
                raise sqlite3.OperationalError("interrupted")

        @contextmanager
        def _read(_proxy):
            yield _TimeoutCursor()

        monkeypatch.setattr(ri, "runtime_read", _read)
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            ri._count_issues("1=1", [])

        monkeypatch.setattr(ri, "runtime_read", lambda _p: (_ for _ in ()).throw(
            SearchTimeoutError(0.05, "issues")))
        with pytest.raises(SearchTimeoutError):
            ri._count_issues("1=1", [])


class TestEventAndAgentSearch:
    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        yield
        _clean()

    def test_global_and_repo_event_search_use_fts(self, monkeypatch):
        from src.domains.runtime import public
        _mk_event(_REPO_KEY, "issuer global event", agent_type="coding")
        monkeypatch.setenv("SEARCH_MAX_RESULTS", "100")
        rows = public.events_search_global("issuer")
        assert any(r[1] == _REPO_KEY for r in rows), rows
        total, rows2 = public.events_search(
            [_REPO_KEY], "coding", keyword="issuer", page=1, page_size=10)
        assert total >= 1 and rows2, (total, rows2)
        rows_short = public.events_search_global("su")
        assert any(r[1] == _REPO_KEY for r in rows_short)

    def test_event_fts_triggers_write_rowid_and_survive_update_reinsert(self):
        """FTS rowid tracks events.seq through UPDATE and tail delete/reinsert."""
        from src.domains.runtime import public
        seq = _mk_event(_REPO_KEY, "issuer trigger alpha", agent_type="coding",
                        summary="opaque summary")
        with db_lock:
            c = db.cursor()
            rowid_seen = c.execute(
                "SELECT rowid FROM grape_t_events_search_fts WHERE grape_t_events_search_fts MATCH ?",
                ('{title} : "alpha"',)).fetchall()
        assert [r[0] for r in rowid_seen] == [seq]

        with db_lock:
            c = db.cursor()
            c.execute("UPDATE events SET title=? WHERE seq=?",
                      ("issuer trigger omega", seq))
            db.commit()
        with db_lock:
            c = db.cursor()
            rowid_seen = c.execute(
                "SELECT rowid FROM grape_t_events_search_fts WHERE grape_t_events_search_fts MATCH ?",
                ('{title} : "omega"',)).fetchall()
            c.execute("INSERT INTO grape_t_events_search_fts(grape_t_events_search_fts) VALUES('integrity-check')")
        assert [r[0] for r in rowid_seen] == [seq]
        total_old, _ = public.events_search(
            [_REPO_KEY], "coding", keyword="alpha", page=1, page_size=10)
        assert total_old == 0

        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM events WHERE seq=?", (seq,))
            db.commit()
        seq2 = _mk_event(_REPO_KEY, "issuer trigger reinserted", agent_type="coding",
                         summary="opaque summary")
        with db_lock:
            c = db.cursor()
            rowid_seen = c.execute(
                "SELECT rowid FROM grape_t_events_search_fts WHERE grape_t_events_search_fts MATCH ?",
                ('{title} : "reinserted"',)).fetchall()
            c.execute("INSERT INTO grape_t_events_search_fts(grape_t_events_search_fts) VALUES('integrity-check')")
        assert [r[0] for r in rowid_seen] == [seq2]

    def test_repo_event_search_keeps_original_hit_fields(self):
        from src.domains.runtime import public
        _mk_event(_REPO_KEY, "plain title", agent_type="coding",
                  issue_id="#123", summary="summary unique-word", actor="alice")
        _insert_event_seq(_REPO_KEY, 99123, "seq probe row", agent_type="coding")

        # repo_key is not an events_search hit field; global search still matches it.
        total, rows = public.events_search(
            [_REPO_KEY], "coding", keyword="issue7793-owner", page=1, page_size=10)
        assert total == 0 and rows == []
        global_rows = public.events_search_global("issue7793-owner")
        assert any(r[1] == _REPO_KEY for r in global_rows), global_rows

        # seq / issue_id / summary / actor remain hit fields.
        total_seq, _ = public.events_search(
            [_REPO_KEY], "coding", keyword="991", page=1, page_size=10)
        assert total_seq >= 1
        total_issue, _ = public.events_search(
            [_REPO_KEY], "coding", keyword="#123", page=1, page_size=10)
        assert total_issue >= 1
        total_summary, _ = public.events_search(
            [_REPO_KEY], "coding", keyword="unique-word", page=1, page_size=10)
        assert total_summary >= 1
        total_actor, _ = public.events_search(
            [_REPO_KEY], "coding", keyword="alice", page=1, page_size=10)
        assert total_actor >= 1

    def test_whitespace_keyword_does_not_break_events_sql(self):
        from src.domains.runtime import public
        seq = _mk_event(_REPO_KEY, "whitespace keyword boundary",
                        agent_type="coding")
        total, rows = public.events_search(
            [_REPO_KEY], "coding", keyword="   ", page=1, page_size=10)
        assert total >= 1
        assert any(r[0] == seq for r in rows), rows

        page = public.event_seq_page(
            [_REPO_KEY], "coding", seq, keyword="   ", page_size=10)
        assert page == 1

    def test_events_search_cap_and_timeout(self, monkeypatch):
        from src.domains.runtime import public
        monkeypatch.setenv("SEARCH_MAX_RESULTS", "2")
        for i in range(3):
            _mk_event(_REPO_KEY, f"cap issuer {i}", agent_type="coding")
        total, rows = public.events_search(
            [_REPO_KEY], "coding", keyword="issuer", page=1, page_size=10)
        assert total == 3
        assert len(rows) == 2

        @contextmanager
        def _interrupted_cursor():
            class _Cursor:
                def execute(self, *_a, **_k):
                    raise sqlite3.OperationalError("interrupted")
            yield _Cursor()

        monkeypatch.setattr(public, "_any_cursor", _interrupted_cursor)
        with pytest.raises(public.SearchTimeoutError) as exc:
            public.events_search([_REPO_KEY], "coding", keyword="issuer",
                                 timeout_s=0.05)
        assert exc.value.code == "search_timeout"

    def test_run_search_checks_deadline_after_return(self, monkeypatch):
        from src.domains.runtime import search_policy

        def _late(_deadline):
            time.sleep(0.03)
            return ["late-result"]

        with pytest.raises(search_policy.SearchTimeoutError):
            search_policy.run_search(_late, label="late", timeout_s=0.01)

    def test_global_search_result_cap_and_timeout(self, monkeypatch):
        from src.domains.insight.routes import search as search_mod
        from src.domains.runtime import public
        monkeypatch.setenv("SEARCH_MAX_RESULTS", "2")
        repos = [
            {"repo_key": _REPO_KEY, "full_name": _REPO, "is_admin": False},
            {"repo_key": "gitcode:issue7793-owner/issuer-one",
             "full_name": "issue7793-owner/issuer-one", "is_admin": False},
            {"repo_key": "gitcode:issue7793-owner/issuer-two",
             "full_name": "issue7793-owner/issuer-two", "is_admin": False},
        ]
        monkeypatch.setattr(
            search_mod._mgmt_repos, "managed_repos_for_user",
            lambda uid: repos)
        monkeypatch.setattr(
            public, "events_search_global",
            lambda q, *a, **k: [(i, _REPO_KEY, "note", f"issuer {i}", "completed")
                                for i in range(5)])
        monkeypatch.setattr(
            public, "agent_types_search_global",
            lambda q, *a, **k: [("a" + str(i), "Agent " + str(i), "") for i in range(5)])
        res = search_mod.global_search(q="issuer", type="all", user={"id": "u1"})
        assert len(res["events"]) == 2
        assert len(res["agents"]) == 2
        assert len(res["repos"]) == 2

        def _timeout(*a, **k):
            raise public.SearchTimeoutError(0.2, "events_search_global")

        monkeypatch.setattr(public, "events_search_global", _timeout)
        with pytest.raises(HTTPException) as exc:
            search_mod.global_search(q="issuer", type="event", user={"id": "u1"})
        assert exc.value.status_code == 504
        assert exc.value.detail["code"] == "search_timeout"
        assert exc.value.detail["scope"] == "events"

    def test_search_timeout_detail_forwards_remote_504(self):
        from src.domains.runtime import search_policy

        class _Response:
            status_code = 504

            def json(self):
                return {"detail": {
                    "code": "search_timeout", "message": "超时",
                    "timeout_seconds": 0.5,
                }}

        class _RemoteError(Exception):
            response = _Response()

        detail = search_policy.search_timeout_detail(_RemoteError(), "events")
        assert detail == {
            "code": "search_timeout", "message": "超时",
            "timeout_seconds": 0.5, "scope": "events",
        }

    def test_internal_events_routes_map_timeout_to_504(self, monkeypatch):
        from src.domains.runtime import public
        from src.domains.runtime.routes import internal

        class _Service:
            def search_events(self, *a, **k):
                raise public.SearchTimeoutError(0.5, "events_search")

            def event_seq_page(self, *a, **k):
                raise public.SearchTimeoutError(0.5, "event_seq_page")

        monkeypatch.setattr(internal, "_get_local", lambda _name: _Service())
        for call in (
            internal.search_events({"repo_keys": [_REPO_KEY], "agent_type": "coding",
                                    "keyword": "issuer"}),
            internal.event_seq_page({"repo_keys": [_REPO_KEY], "agent_type": "coding",
                                     "seq": 1, "keyword": "issuer"}),
        ):
            with pytest.raises(HTTPException) as exc:
                asyncio.run(call)
            assert exc.value.status_code == 504
            assert exc.value.detail["code"] == "search_timeout"
            assert exc.value.detail["scope"] == "events"

    def test_mysql_clause_and_index_alignment(self):
        from src.domains.runtime import search_sql
        from src.domains.runtime.migrations import search_fts_indexes as mig

        indexes = {idx: (cols, parser)
                   for _tbl, idx, cols, parser in mig.MYSQL_FULLTEXT_INDEXES}
        assert indexes["ft_events_search"][0] == search_sql.EVENTS_TEXT_COLUMNS
        assert "repo_key" not in indexes["ft_events_search"][0]
        assert "seq" not in indexes["ft_events_search"][0]
        assert indexes["ft_events_global"][0] == search_sql.GLOBAL_EVENT_COLUMNS
        assert all(parser == "ngram" for _cols, parser in indexes.values())

        clauses: list = []
        params: list = []
        search_sql.issue_search_clause("issuer", clauses, params, mysql=True)
        assert "BOOLEAN MODE" in clauses[0]
        assert "MATCH(title, issue_number)" in clauses[0]
        assert "NATURAL" not in clauses[0]
        assert params[0] == '"issuer"' and len(params) == 3

        ev_params: list = []
        ev_clause = search_sql.events_search_clause("issuer", ev_params, mysql=True)
        assert ev_clause.startswith("(MATCH(issue_id, event_type, title, summary, actor)")
        assert "repo_key" not in ev_clause
        assert ev_params[0] == '"issuer"' and len(ev_params) == 6

        num_params: list = []
        num_clause = search_sql.events_search_clause("123", num_params, mysql=True)
        assert "CAST(seq AS CHAR) LIKE ?" in num_clause
        assert "MATCH(" not in num_clause

        name, global_params = search_sql.global_event_query("issuer", 10, mysql=True)
        assert name == "events_search_global"
        assert global_params[0] == '"issuer"' and len(global_params) == 5
        punct_name, _ = search_sql.global_event_query("is-suer", 10, mysql=True)
        assert punct_name == "events_search_global_like"

    def test_mysql_parser_failure_is_not_silently_downgraded(self):
        from src.domains.runtime.migrations import search_fts_indexes as mig
        calls: list = []

        class _Cursor:
            def execute(self, sql):
                calls.append(sql)
                raise RuntimeError("Unknown parser 'ngram'")

        with pytest.raises(RuntimeError, match="ngram"):
            mig._create_mysql_fulltext(
                _Cursor(), "events", "ft_events_search", ("title",), "ngram")
        assert len(calls) == 1
        assert "WITH PARSER ngram" in calls[0]

class TestSearchTimeoutClassification:
    def test_non_timeout_operational_error_not_classified_as_timeout(self):
        from src.domains.runtime.search_policy import is_search_timeout_error

        class _FakeOperationalError(Exception):
            pass

        err = _FakeOperationalError(1045, "Access denied for user")
        assert not is_search_timeout_error(err)

        err2 = _FakeOperationalError(1054, "Unknown column 'foo' in 'field list'")
        assert not is_search_timeout_error(err2)

        err3 = _FakeOperationalError(1213, "Deadlock found when trying to get lock")
        assert not is_search_timeout_error(err3)

    def test_timeout_errno_classified_as_timeout(self):
        from src.domains.runtime.search_policy import is_search_timeout_error

        class _FakeOperationalError(Exception):
            pass

        for errno in (1205, 1317, 3024):
            err = _FakeOperationalError(errno, "timeout-like")
            assert is_search_timeout_error(err), f"errno {errno} should be timeout"

    def test_timeout_text_markers_classified_as_timeout(self):
        from src.domains.runtime.search_policy import is_search_timeout_error

        class _FakeError(Exception):
            pass

        err = _FakeError("Lock wait timeout exceeded; try restarting transaction")
        assert is_search_timeout_error(err)

    def test_sqlite_interrupted_still_classified(self):
        import sqlite3

        from src.domains.runtime.search_policy import is_search_timeout_error

        err = sqlite3.OperationalError("interrupted")
        assert is_search_timeout_error(err)


class TestProgressStepsEnv:
    def test_default_is_1000(self, monkeypatch):
        import importlib

        from src.domains.runtime import search_policy

        monkeypatch.delenv("GRAPE_SEARCH_SQLITE_PROGRESS_STEPS", raising=False)
        importlib.reload(search_policy)
        try:
            assert search_policy._SQLITE_PROGRESS_STEPS == 1000
        finally:
            importlib.reload(search_policy)

    def test_env_override(self, monkeypatch):
        import importlib

        from src.domains.runtime import search_policy

        monkeypatch.setenv("GRAPE_SEARCH_SQLITE_PROGRESS_STEPS", "500")
        importlib.reload(search_policy)
        try:
            assert search_policy._SQLITE_PROGRESS_STEPS == 500
        finally:
            monkeypatch.delenv("GRAPE_SEARCH_SQLITE_PROGRESS_STEPS", raising=False)
            importlib.reload(search_policy)

    def test_garbage_falls_back_to_default(self, monkeypatch):
        import importlib

        from src.domains.runtime import search_policy

        monkeypatch.setenv("GRAPE_SEARCH_SQLITE_PROGRESS_STEPS", "abc")
        importlib.reload(search_policy)
        try:
            assert search_policy._SQLITE_PROGRESS_STEPS == 1000
        finally:
            monkeypatch.delenv("GRAPE_SEARCH_SQLITE_PROGRESS_STEPS", raising=False)
            importlib.reload(search_policy)

    def test_inf_falls_back_to_default(self, monkeypatch):
        import importlib

        from src.domains.runtime import search_policy

        monkeypatch.setenv("GRAPE_SEARCH_SQLITE_PROGRESS_STEPS", "inf")
        importlib.reload(search_policy)
        try:
            assert search_policy._SQLITE_PROGRESS_STEPS == 1000
        finally:
            monkeypatch.delenv("GRAPE_SEARCH_SQLITE_PROGRESS_STEPS", raising=False)
            importlib.reload(search_policy)

    def test_below_one_clamps_to_one(self, monkeypatch):
        import importlib

        from src.domains.runtime import search_policy

        monkeypatch.setenv("GRAPE_SEARCH_SQLITE_PROGRESS_STEPS", "0")
        importlib.reload(search_policy)
        try:
            assert search_policy._SQLITE_PROGRESS_STEPS == 1
        finally:
            monkeypatch.delenv("GRAPE_SEARCH_SQLITE_PROGRESS_STEPS", raising=False)
            importlib.reload(search_policy)


class TestEnvNumberFinite:
    def test_inf_falls_back_to_default(self, monkeypatch):
        from src.domains.runtime.search_policy import (
            DEFAULT_SEARCH_TIMEOUT_SECONDS,
            _env_number,
        )
        monkeypatch.setenv("SEARCH_TIMEOUT_SECONDS", "inf")
        assert _env_number("SEARCH_TIMEOUT_SECONDS", DEFAULT_SEARCH_TIMEOUT_SECONDS) == DEFAULT_SEARCH_TIMEOUT_SECONDS

    def test_nan_falls_back_to_default(self, monkeypatch):
        from src.domains.runtime.search_policy import (
            DEFAULT_SEARCH_TIMEOUT_SECONDS,
            _env_number,
        )
        monkeypatch.setenv("SEARCH_TIMEOUT_SECONDS", "nan")
        assert _env_number("SEARCH_TIMEOUT_SECONDS", DEFAULT_SEARCH_TIMEOUT_SECONDS) == DEFAULT_SEARCH_TIMEOUT_SECONDS

    def test_overflow_falls_back_to_default(self, monkeypatch):
        from src.domains.runtime.search_policy import (
            DEFAULT_SEARCH_TIMEOUT_SECONDS,
            _env_number,
        )
        monkeypatch.setenv("SEARCH_TIMEOUT_SECONDS", "1e400")
        assert _env_number("SEARCH_TIMEOUT_SECONDS", DEFAULT_SEARCH_TIMEOUT_SECONDS) == DEFAULT_SEARCH_TIMEOUT_SECONDS

    def test_negative_returns_negative(self, monkeypatch):
        from src.domains.runtime.search_policy import _env_number
        monkeypatch.setenv("SEARCH_TIMEOUT_SECONDS", "-5")
        assert _env_number("SEARCH_TIMEOUT_SECONDS", 5.0) == -5.0

    def test_search_timeout_ms_overflow_falls_back(self, monkeypatch):
        import importlib

        from src.domains.runtime import search_policy
        monkeypatch.setenv("SEARCH_TIMEOUT_SECONDS", "1e400")
        importlib.reload(search_policy)
        try:
            ms = search_policy.search_timeout_ms()
            assert 1 <= ms <= 10000
        finally:
            monkeypatch.delenv("SEARCH_TIMEOUT_SECONDS", raising=False)
            importlib.reload(search_policy)

    def test_search_max_results_overflow_falls_back(self, monkeypatch):
        import importlib

        from src.domains.runtime import search_policy
        monkeypatch.setenv("SEARCH_MAX_RESULTS", "1e400")
        importlib.reload(search_policy)
        try:
            assert search_policy.search_max_results() == search_policy.DEFAULT_SEARCH_MAX_RESULTS
        finally:
            monkeypatch.delenv("SEARCH_MAX_RESULTS", raising=False)
            importlib.reload(search_policy)


class TestSearchTruncationMetrics:
    def test_observe_is_noop_before_install(self):
        from src.domains.runtime.search_policy import observe_search_truncation
        sp = __import__("src.domains.runtime.search_policy", fromlist=["_truncation_installs"])
        saved = list(sp._truncation_installs)
        try:
            sp._truncation_installs.clear()
            assert observe_search_truncation("timeout") == "timeout"
        finally:
            sp._truncation_installs[:] = saved

    def test_truncation_counter_increments(self):
        from prometheus_client import CollectorRegistry

        from src.domains.runtime import search_policy

        reg = CollectorRegistry()
        assert search_policy.install_metrics(reg) is True
        try:
            search_policy.observe_search_truncation("timeout")
            search_policy.observe_search_truncation("timeout")
            search_policy.observe_search_truncation("result_cap")
            search_policy.observe_search_truncation("bogus")

            assert reg.get_sample_value(search_policy.SEARCH_TRUNCATION_METRIC,
                                        {"kind": "timeout"}) == 2.0
            assert reg.get_sample_value(search_policy.SEARCH_TRUNCATION_METRIC,
                                        {"kind": "result_cap"}) == 2.0
        finally:
            search_policy._truncation_installs[:] = [
                i for i in search_policy._truncation_installs if i["registry"] is not reg
            ]

    def test_install_metrics_is_idempotent(self):
        from prometheus_client import CollectorRegistry

        from src.domains.runtime import search_policy

        reg = CollectorRegistry()
        try:
            assert search_policy.install_metrics(reg) is True
            assert search_policy.install_metrics(reg) is False
        finally:
            search_policy._truncation_installs[:] = [
                i for i in search_policy._truncation_installs if i["registry"] is not reg
            ]

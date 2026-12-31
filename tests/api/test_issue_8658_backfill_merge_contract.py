import os

import pytest
from fastapi import HTTPException

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_8658_backfill_merge.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import src.api.git_repo_api as gra
from src.api.git_repo_api import PRCreateBody, PRMergeBody, create_pull, merge_pull

_SESSION_KEY = "task:t-8658"
_E2E_SESSION_KEY = "task:t-8658-e2e"
_USER = {
    "id": "u-8658",
    "username": "worker",
    "auth_type": "session_token",
    "session_key": _SESSION_KEY,
    "repo_key": "gitcode:example-user/demo",
    "agent_type": "coding",
}
_OWNER = "example-user"
_REPO = "demo"
_PR = 210
_REPO_KEY = "gitcode:example-user/demo"


def _detail(base_ref="weekly-mys", number=_PR):
    return {"number": number, "issues": [{"number": 202}],
            "head": {"sha": "reviewed-head"}, "base": {"ref": base_ref}}


def _calls():
    return {"files": 0, "audit": [], "gate_logs": []}


def _run_merge(monkeypatch, calls, *, pr_detail=None, files=None, complete=True,
               gate="passed", user=None, origin=_SESSION_KEY, pr=_PR,
               patch_origin=True, patch_ledger=True):
    monkeypatch.setattr(gra, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_release_guard_reject", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "BOT")
    monkeypatch.setattr(gra, "_fetch_pull_detail",
                        lambda *a, **k: pr_detail if pr_detail is not None
                        else _detail(number=pr))
    if patch_origin:
        monkeypatch.setattr(gra, "_pr_origin_task", lambda *a, **k: origin)
    monkeypatch.setattr(gra, "_dispatch_base_snapshot", lambda *a, **k: "")
    monkeypatch.setattr(gra, "_pre_merge_qa_gate", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_post_merge_verdict_comment", lambda *a, **k: {"ok": True})
    monkeypatch.setattr("src.api.merge_readiness.evaluate_merge_readiness",
                        lambda *a, **k: {"verdict": "ready", "missing": [],
                                         "warnings": [], "summary": "ready"})

    def _fake_files(owner, repo, number, p, token):
        calls["files"] += 1
        return (files if files is not None else [{"filename": "qa/delivery.json"}],
                len(files or []), complete)

    monkeypatch.setattr(gra, "_pull_files_fetch_all", _fake_files)
    monkeypatch.setattr(gra, "_vcs_req",
                        lambda *a, **k: {"merged": True, "sha": "merge-sha"})
    monkeypatch.setattr("src.api.merge_gate.run_merge_gate",
                        lambda *a, **k: {"decision": gate,
                                         "hard_hits": {"src/app.py": 1} if gate == "blocked" else {}})
    monkeypatch.setattr("src.api.merge_gate.run_post_merge_gate",
                        lambda *a, **k: {"decision": "passed"})
    monkeypatch.setattr("src.api.merge_gate.record_gate_log",
                        lambda *a, **k: calls["gate_logs"].append(a))
    if patch_ledger:
        monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound",
                            lambda provider, repo_key, content_type, content_id, **kw:
                            calls["audit"].append({"content_type": content_type,
                                                   "content_id": content_id, **kw}) or True)
    return merge_pull(_OWNER, _REPO, pr, PRMergeBody(),
                      user=dict(user or _USER), p="gitcode")


def _seed_task(session_key, *, skill, agent_type="sre"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (session_key,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "prompt, agent_type, skill, repo_key) VALUES (?,?,?,?,?,?,?,?)",
            (session_key, "", 0, 0, "", agent_type, skill, _REPO_KEY))
        db.commit()


def _clean_ledger(*, content_ids=(), sessions=()):
    from src.kernel.outbound_ledger import _ensure_table
    from src.kernel.session_manager import db, db_lock
    _ensure_table()
    with db_lock:
        c = db.cursor()
        for cid in content_ids:
            c.execute("DELETE FROM outbound_content_ledger WHERE repo_key=? AND content_id=?",
                      (_REPO_KEY, str(cid)))
        for sk in sessions:
            c.execute("DELETE FROM outbound_content_ledger WHERE origin_task=?", (sk,))
        c.execute("DELETE FROM agent_tasks WHERE id=?", (_E2E_SESSION_KEY,))
        db.commit()


def _create_pull_for_e2e(monkeypatch, *, number, base="weekly-mys", user):
    monkeypatch.setattr(gra, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_release_guard_reject", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "BOT")
    monkeypatch.setattr("src.domains.runtime.vcs.pr_base_guard.check_pr_base",
                        lambda *a, **k: {"ok": True})
    monkeypatch.setattr(
        gra, "translate_inbound",
        lambda p, resource, op, neutral, ctx=None: dict(neutral or {}))
    monkeypatch.setattr(gra, "_vcs_req",
                        lambda *a, **k: {"number": number, "title": "t"})
    body = PRCreateBody(title="feat: #8658 backfill",
                        head=f"feat/archive-{number}", base=base)
    return create_pull(_OWNER, _REPO, body, user=dict(user), p="gitcode")


def test_normal_code_pr_still_denied_with_structured_403(monkeypatch):
    monkeypatch.delenv("GRAPE_BACKFILL_MERGE_WHITELIST", raising=False)
    monkeypatch.setattr(gra, "_pr_kind_of", lambda *a, **k: "normal")
    calls = _calls()
    with pytest.raises(HTTPException) as ei:
        _run_merge(monkeypatch, calls, files=[{"filename": "src/app.py"}])
    detail = ei.value.detail
    assert ei.value.status_code == 403
    assert detail["error_code"] == "agent_self_merge_denied"
    assert detail["pr_kind"] == "normal"
    assert detail["reason"]
    assert detail["allowed_fallback"] == "independent_slot"
    assert detail["fallback_flow"]


def test_normal_pr_denied_even_when_whitelist_matches(monkeypatch):
    monkeypatch.setenv("GRAPE_BACKFILL_MERGE_WHITELIST",
                       "weekly-mys: qa/delivery.json")
    monkeypatch.setattr(gra, "_pr_kind_of", lambda *a, **k: "normal")
    calls = _calls()
    with pytest.raises(HTTPException) as ei:
        _run_merge(monkeypatch, calls, files=[{"filename": "qa/delivery.json"}])
    detail = ei.value.detail
    assert ei.value.status_code == 403
    assert detail["pr_kind"] == "normal"
    assert detail["reason"] == "not_merge_gate_source"
    assert calls["files"] == 0
    assert any(a["content_type"] == "pr_merge_backfill_denied"
               for a in calls["audit"])


@pytest.mark.parametrize("kind", ["", "legacy", "other"])
def test_non_backfill_pr_kind_denied_even_when_whitelist_matches(monkeypatch, kind):
    monkeypatch.setenv("GRAPE_BACKFILL_MERGE_WHITELIST",
                       "weekly-mys: qa/delivery.json")
    monkeypatch.setattr(gra, "_pr_kind_of", lambda *a, **k: kind)
    calls = _calls()
    with pytest.raises(HTTPException) as ei:
        _run_merge(monkeypatch, calls, files=[{"filename": "qa/delivery.json"}])
    detail = ei.value.detail
    assert ei.value.status_code == 403
    assert detail["pr_kind"] == (kind or "normal")
    assert detail["reason"] == "not_merge_gate_source"
    assert calls["files"] == 0
    assert any(a["content_type"] == "pr_merge_backfill_denied"
               for a in calls["audit"])


def test_forged_metadata_pr_without_server_endorsement_is_denied(monkeypatch):
    monkeypatch.delenv("GRAPE_BACKFILL_MERGE_WHITELIST", raising=False)
    monkeypatch.setattr(gra, "_pr_kind_of", lambda *a, **k: "normal")
    calls = _calls()
    with pytest.raises(HTTPException) as ei:
        _run_merge(monkeypatch, calls, files=[{"filename": "qa/delivery.json"},
                                              {"filename": "qa/publish.json"}])
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "agent_self_merge_denied"
    assert calls["files"] == 0


def test_backfill_without_whitelist_returns_structured_403_and_audit(monkeypatch):
    monkeypatch.delenv("GRAPE_BACKFILL_MERGE_WHITELIST", raising=False)
    monkeypatch.setattr(gra, "_pr_kind_of", lambda *a, **k: "backfill")
    calls = _calls()
    with pytest.raises(HTTPException) as ei:
        _run_merge(monkeypatch, calls)
    detail = ei.value.detail
    assert ei.value.status_code == 403
    assert detail["error_code"] == "agent_self_merge_denied"
    assert detail["pr_kind"] == "backfill"
    assert detail["reason"]
    assert detail["allowed_fallback"] == "independent_slot"
    assert detail["fallback_flow"]
    assert any(a["content_type"] == "pr_merge_backfill_denied" for a in calls["audit"])


def test_backfill_whitelist_channel_merges_with_base_and_file_constraints(monkeypatch):
    monkeypatch.setenv("GRAPE_BACKFILL_MERGE_WHITELIST",
                       "weekly-mys: qa/delivery.json")
    monkeypatch.setattr(gra, "_pr_kind_of", lambda *a, **k: "backfill")
    calls = _calls()
    resp = _run_merge(monkeypatch, calls)
    assert resp["merged"] is True
    assert resp["backfill"]["allowed"] is True
    assert resp["backfill"]["pr_kind"] == "backfill"
    assert resp["backfill"]["source"] == "whitelist"
    assert resp["backfill"]["audit_ref"].startswith("pr_merge_backfill_allowed:")
    assert [a["content_type"] for a in calls["audit"]].count(
        "pr_merge_backfill_allowed") == 1


def test_backfill_whitelist_rejects_out_of_scope_changes(monkeypatch):
    monkeypatch.setenv("GRAPE_BACKFILL_MERGE_WHITELIST",
                       "weekly-mys: qa/delivery.json")
    monkeypatch.setattr(gra, "_pr_kind_of", lambda *a, **k: "backfill")
    calls = _calls()
    with pytest.raises(HTTPException) as ei:
        _run_merge(monkeypatch, calls, files=[{"filename": "src/app.py"}])
    assert ei.value.status_code == 403
    assert ei.value.detail["pr_kind"] == "backfill"


def test_independent_slot_task_can_complete_merge(monkeypatch):
    monkeypatch.delenv("GRAPE_BACKFILL_MERGE_WHITELIST", raising=False)
    monkeypatch.setattr(gra, "_pr_kind_of", lambda *a, **k: "normal")
    calls = _calls()
    resp = _run_merge(monkeypatch, calls, origin="task:independent-slot")
    assert resp["merged"] is True


def test_outbound_ledger_persists_pr_kind():
    from src.kernel.outbound_ledger import pr_kind_of, record_outbound

    rk = "gitcode:test/i8658-ledger"
    assert record_outbound("gitcode", rk, "pr", "865801",
                           origin_task="task:t-8658", pr_kind="backfill")
    assert pr_kind_of("gitcode", rk, "pr", "865801") == "backfill"


def test_create_pull_ledger_merge_pull_end_to_end_merge_gate_chain(monkeypatch):
    from src.kernel.outbound_ledger import pr_kind_of

    session = _E2E_SESSION_KEY
    user = {**_USER, "session_key": session, "agent_type": "sre"}
    _clean_ledger(content_ids=(901, 902), sessions=(session,))
    _seed_task(session, skill="article-sre", agent_type="sre")
    try:
        calls = _calls()
        with monkeypatch.context() as mp:
            _run_merge(mp, calls, pr_detail=_detail(number=901), pr=901,
                       origin="task:delivery-other", user=user, patch_ledger=False)
        _create_pull_for_e2e(monkeypatch, number=902, user=user)
        assert pr_kind_of("gitcode", _REPO_KEY, "pr", "902") == "backfill"

        monkeypatch.delenv("GRAPE_BACKFILL_MERGE_WHITELIST", raising=False)
        with pytest.raises(HTTPException) as ei:
            _run_merge(monkeypatch, calls, pr_detail=_detail(number=902), pr=902,
                       user=user, patch_origin=False, patch_ledger=False)
        detail = ei.value.detail
        assert detail["pr_kind"] == "backfill"
        assert detail["allowed_fallback"] == "independent_slot"

        monkeypatch.setenv("GRAPE_BACKFILL_MERGE_WHITELIST",
                           "weekly-mys: qa/delivery.json")
        resp = _run_merge(monkeypatch, calls, pr_detail=_detail(number=902), pr=902,
                          user=user, files=[{"filename": "qa/delivery.json"}],
                          patch_origin=False, patch_ledger=False)
        assert resp["merged"] is True
        assert resp["backfill"]["allowed"] is True
        assert resp["backfill"]["pr_kind"] == "backfill"
    finally:
        _clean_ledger(content_ids=(901, 902), sessions=(session,))


def test_server_pr_kind_requires_exact_skill_not_substring(monkeypatch):
    from src.kernel.outbound_ledger import record_outbound

    _clean_ledger(content_ids=(910, 911), sessions=(_E2E_SESSION_KEY,))
    _seed_task(_E2E_SESSION_KEY, skill="article-sre-copy", agent_type="sre")
    user = {**_USER, "session_key": _E2E_SESSION_KEY, "agent_type": "sre"}
    try:
        record_outbound("gitcode", _REPO_KEY, "pr_merge", "910",
                        origin_task=_E2E_SESSION_KEY, content_hash="weekly-mys",
                        pr_kind="merge_gate_source")
        _create_pull_for_e2e(monkeypatch, number=911, user=user)
        from src.kernel.outbound_ledger import pr_kind_of
        assert pr_kind_of("gitcode", _REPO_KEY, "pr", "911") == "normal"
    finally:
        _clean_ledger(content_ids=(910, 911), sessions=(_E2E_SESSION_KEY,))


def test_issue_pr_env_injects_article_target_branch_for_sre_archive(monkeypatch):
    from src.domains.runtime.pipeline.event_pipeline import _inject_issue_pr_env

    evt = {
        "type": "pull_request_merged",
        "payload": {"pull_request": {"number": 210,
                                     "base": {"sha": "b" * 40, "ref": "weekly-mys"}}},
    }
    env = {}
    _inject_issue_pr_env(env, evt, "gitcode:owner/repo", "sre")
    assert env["GRAPE_TARGET_BASE_REF"] == "weekly-mys"
    assert env["ARTICLE_TARGET_BRANCH"] == "weekly-mys"


def test_non_pr_sre_env_injects_article_target_branch_from_target_ref(monkeypatch):
    from src.domains.runtime.pipeline.event_pipeline import (
        _inject_baseline_resolution_env, _inject_issue_pr_env,
    )

    evt = {"type": "a2a_event", "payload": {}}
    env = {"GRAPE_TARGET_BASE_REF": "weekly-mys"}
    _inject_issue_pr_env(env, evt, "gitcode:owner/repo", "sre")
    assert env["ARTICLE_TARGET_BRANCH"] == "weekly-mys"

    env2 = {"GRAPE_TARGET_BASE_REF": "weekly-mys"}
    _inject_baseline_resolution_env(env2, evt, "gitcode:owner/repo", "8658", "sre")
    assert env2["ARTICLE_TARGET_BRANCH"] == "weekly-mys"


def test_baseline_resolution_injects_same_source_article_target_branch(monkeypatch):
    from src.domains.runtime.pipeline.event_pipeline import _inject_baseline_resolution_env

    monkeypatch.setattr(
        "src.domains.runtime.engine.repogit._read_scene_work_branch",
        lambda *a, **k: "weekly-mys")
    env = {}
    _inject_baseline_resolution_env(env, {"payload": {}}, "gitcode:owner/repo",
                                    "8658", "coding")
    assert env["GRAPE_TARGET_BASE_REF"] == "weekly-mys"
    assert env["ARTICLE_TARGET_BRANCH"] == "weekly-mys"


def test_legacy_ledger_migration_failure_preserves_origin_task(monkeypatch):
    import sqlite3
    import threading

    import src.domains.mgmt.public as mgmt_public
    import src.kernel.ddl_safety as ddl_safety
    import src.kernel.session_manager as sm

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(
        "CREATE TABLE outbound_content_ledger ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT DEFAULT '', "
        "repo_key TEXT DEFAULT '', content_type TEXT DEFAULT '', "
        "content_id TEXT DEFAULT '', issue_number TEXT DEFAULT '', "
        "actor_identity TEXT DEFAULT '', origin_channel TEXT DEFAULT 'webhook', "
        "origin_task TEXT DEFAULT '', content_hash TEXT DEFAULT '', "
        "created_at TEXT DEFAULT '')")
    lock = threading.RLock()
    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", lock, raising=False)
    monkeypatch.setattr(
        ddl_safety, "ensure_column",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("alter blocked")))

    mgmt_public.ensure_outbound_ledger_table()
    mgmt_public.record_outbound_ledger(
        "gitcode", "gitcode:test/i8658-legacy", "pr", "7",
        origin_task="task:legacy", pr_kind="normal")
    row = conn.execute(
        "SELECT origin_task FROM outbound_content_ledger "
        "WHERE content_id='7'").fetchone()
    assert row and row[0] == "task:legacy"
    conn.close()


def test_transient_insert_failure_does_not_permanently_degrade_pr_kind(monkeypatch):
    import sqlite3
    import threading

    import src.domains.mgmt.public as mgmt_public
    import src.kernel.session_manager as sm

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(
        "CREATE TABLE outbound_content_ledger ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT DEFAULT '', "
        "repo_key TEXT DEFAULT '', content_type TEXT DEFAULT '', "
        "content_id TEXT DEFAULT '', issue_number TEXT DEFAULT '', "
        "actor_identity TEXT DEFAULT '', origin_channel TEXT DEFAULT 'webhook', "
        "origin_task TEXT DEFAULT '', content_hash TEXT DEFAULT '', "
        "created_at TEXT DEFAULT '', pr_kind TEXT DEFAULT '')")

    fail_count = [0]

    class _WrappedCursor:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args):
            if "pr_kind" in sql and "INSERT" in sql and fail_count[0] < 1:
                fail_count[0] += 1
                raise RuntimeError("connection temporarily unavailable")
            return self._real.execute(sql, *args)

        def fetchone(self):
            return self._real.fetchone()

        def fetchall(self):
            return self._real.fetchall()

    class _WrappedConn:
        def cursor(self):
            return _WrappedCursor(conn.cursor())

        def commit(self):
            conn.commit()

    lock = threading.RLock()
    monkeypatch.setattr(sm, "db", _WrappedConn(), raising=False)
    monkeypatch.setattr(sm, "db_lock", lock, raising=False)

    mgmt_public.ensure_outbound_ledger_table()
    assert mgmt_public._outbound_pr_kind_cache is None

    mgmt_public.record_outbound_ledger(
        "gitcode", "gitcode:test/transient", "pr", "1",
        origin_task="task:t", pr_kind="normal")
    assert mgmt_public._outbound_pr_kind_cache is None

    mgmt_public.record_outbound_ledger(
        "gitcode", "gitcode:test/transient", "pr", "2",
        origin_task="task:t2", pr_kind="squash")
    assert mgmt_public._outbound_pr_kind_cache is True

    row = conn.execute(
        "SELECT pr_kind FROM outbound_content_ledger "
        "WHERE content_id='2'").fetchone()
    assert row and row[0] == "squash"
    conn.close()


def test_schema_error_on_insert_permanently_degrades_to_legacy(monkeypatch):
    import sqlite3
    import threading

    import src.domains.mgmt.public as mgmt_public
    import src.kernel.session_manager as sm

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(
        "CREATE TABLE outbound_content_ledger ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT DEFAULT '', "
        "repo_key TEXT DEFAULT '', content_type TEXT DEFAULT '', "
        "content_id TEXT DEFAULT '', issue_number TEXT DEFAULT '', "
        "actor_identity TEXT DEFAULT '', origin_channel TEXT DEFAULT 'webhook', "
        "origin_task TEXT DEFAULT '', content_hash TEXT DEFAULT '', "
        "created_at TEXT DEFAULT '', pr_kind TEXT DEFAULT '')")

    schema_fail = [False]

    class _WrappedCursor:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args):
            if schema_fail[0] and "pr_kind" in sql and "INSERT" in sql:
                raise sqlite3.OperationalError(
                    "table outbound_content_ledger has no column named pr_kind")
            return self._real.execute(sql, *args)

        def fetchone(self):
            return self._real.fetchone()

        def fetchall(self):
            return self._real.fetchall()

    class _WrappedConn:
        def cursor(self):
            return _WrappedCursor(conn.cursor())

        def commit(self):
            conn.commit()

    lock = threading.RLock()
    monkeypatch.setattr(sm, "db", _WrappedConn(), raising=False)
    monkeypatch.setattr(sm, "db_lock", lock, raising=False)

    mgmt_public.ensure_outbound_ledger_table()
    assert mgmt_public._outbound_pr_kind_cache is None

    mgmt_public.record_outbound_ledger(
        "gitcode", "gitcode:test/schema-ok", "pr", "1",
        origin_task="task:s1", pr_kind="normal")
    assert mgmt_public._outbound_pr_kind_cache is True

    schema_fail[0] = True
    mgmt_public.record_outbound_ledger(
        "gitcode", "gitcode:test/schema-fail", "pr", "2",
        origin_task="task:s2", pr_kind="squash")
    assert mgmt_public._outbound_pr_kind_cache is False

    schema_fail[0] = False
    mgmt_public.record_outbound_ledger(
        "gitcode", "gitcode:test/schema-after", "pr", "3",
        origin_task="task:s3", pr_kind="normal")
    assert mgmt_public._outbound_pr_kind_cache is False

    row = conn.execute(
        "SELECT origin_task FROM outbound_content_ledger "
        "WHERE content_id='3'").fetchone()
    assert row and row[0] == "task:s3"
    conn.close()


def test_outbound_pr_kind_schema_error_classifier():
    import sqlite3
    import src.domains.mgmt.public as mgmt_public

    cls = mgmt_public._is_outbound_pr_kind_schema_error
    assert cls(sqlite3.OperationalError(
        "table outbound_content_ledger has no column named pr_kind"))
    assert cls(sqlite3.OperationalError("no such column: pr_kind"))
    assert cls(Exception("Unknown column 'pr_kind' in 'field list'"))
    assert cls(Exception("UNDEFINED COLUMN: pr_kind"))
    assert not cls(RuntimeError("connection temporarily unavailable"))
    assert not cls(Exception("database is locked"))


def test_real_missing_column_insert_degrades_to_legacy(monkeypatch):
    import sqlite3
    import threading
    import src.domains.mgmt.public as mgmt_public
    import src.kernel.session_manager as sm

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(
        "CREATE TABLE outbound_content_ledger ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT DEFAULT '', "
        "repo_key TEXT DEFAULT '', content_type TEXT DEFAULT '', "
        "content_id TEXT DEFAULT '', issue_number TEXT DEFAULT '', "
        "actor_identity TEXT DEFAULT '', origin_channel TEXT DEFAULT 'webhook', "
        "origin_task TEXT DEFAULT '', content_hash TEXT DEFAULT '', "
        "created_at TEXT DEFAULT '')")

    class _WrappedCursor:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args):
            return self._real.execute(sql, *args)

        def fetchone(self):
            return self._real.fetchone()

        def fetchall(self):
            return self._real.fetchall()

    class _WrappedConn:
        def cursor(self):
            return _WrappedCursor(conn.cursor())

        def commit(self):
            conn.commit()

    lock = threading.RLock()
    monkeypatch.setattr(sm, "db", _WrappedConn(), raising=False)
    monkeypatch.setattr(sm, "db_lock", lock, raising=False)

    mgmt_public._outbound_pr_kind_cache = True

    mgmt_public.record_outbound_ledger(
        "gitcode", "gitcode:test/real-missing", "pr", "1",
        origin_task="task:real", pr_kind="normal")
    assert mgmt_public._outbound_pr_kind_cache is False

    row = conn.execute(
        "SELECT origin_task FROM outbound_content_ledger "
        "WHERE content_id='1'").fetchone()
    assert row and row[0] == "task:real"
    conn.close()

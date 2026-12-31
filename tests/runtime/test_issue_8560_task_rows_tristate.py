from __future__ import annotations

import contextlib
import sqlite3

import pytest


RK = "gitcode:org/issue8560"


def _trace_db():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.executescript(
        """
        CREATE TABLE agent_tasks (
            id TEXT PRIMARY KEY, event_seq INTEGER, status TEXT, result_text TEXT,
            exit_code INTEGER, errors TEXT, created_at TEXT, started_at TEXT,
            completed_at TEXT, runtime_id TEXT, repo_key TEXT
        );
        """
    )
    sqls: list[str] = []
    conn.set_trace_callback(sqls.append)
    return conn, sqls


@pytest.fixture()
def any_cursor(monkeypatch):
    from src.domains.runtime import public as rt_public

    conn, sqls = _trace_db()

    @contextlib.contextmanager
    def _cursor():
        c = conn.cursor()
        try:
            yield c
        finally:
            c.close()

    def _any_cursor(write=False, hold_process_lock=True):
        return _cursor()

    monkeypatch.setattr(rt_public, "_any_cursor", _any_cursor)
    yield conn, sqls
    conn.set_trace_callback(None)
    conn.close()


def test_segment_task_rows_empty_seq_returns_empty_without_sql(any_cursor):
    from src.domains.runtime import public as rt_public

    conn, sqls = any_cursor
    conn.execute(
        "INSERT INTO agent_tasks (id, event_seq, status, result_text, exit_code, errors, created_at, repo_key) "
        "VALUES ('t1', 7, 'completed', 'ok', 0, '', '2026-01-01T00:00:00+00:00', ?)",
        (RK,),
    )
    sqls.clear()
    assert rt_public.segment_task_rows_any([RK], []) == []
    assert rt_public.latest_task_progress_rows_any([RK], []) == []
    assert rt_public.segment_task_rows_any([RK], [None, 0, ""]) == []
    assert rt_public.latest_task_progress_rows_any([RK], [None]) == []
    assert sqls == [], f"空集合不得执行 SQL: {sqls}"


def test_segment_task_rows_none_and_nonempty_states(any_cursor):
    from src.domains.runtime import public as rt_public

    conn, sqls = any_cursor
    conn.execute(
        "INSERT INTO agent_tasks (id, event_seq, status, result_text, exit_code, errors, created_at, repo_key) "
        "VALUES ('t1', 7, 'completed', 'ok', 0, '', '2026-01-01T00:00:00+00:00', ?)",
        (RK,),
    )
    sqls.clear()
    rows_all = rt_public.segment_task_rows_any([RK], None)
    assert len(rows_all) == 1 and rows_all[0][0] == "t1"
    assert any("agent_tasks" in s for s in sqls), "None 语义应保持全量查询"

    sqls.clear()
    rows_by_seq = rt_public.segment_task_rows_any([RK], [7])
    assert len(rows_by_seq) == 1 and rows_by_seq[0][0] == "t1"
    assert any("event_seq IN" in s for s in sqls), f"非空 seq 应走 by_seq SQL: {sqls}"

    sqls.clear()
    progress_all = rt_public.latest_task_progress_rows_any([RK], None)
    assert len(progress_all) == 1
    progress_seq = rt_public.latest_task_progress_rows_any([RK], [7])
    assert len(progress_seq) == 1
    assert any("event_seq IN" in s for s in sqls)


def test_load_segment_task_refs_skips_empty_seq(monkeypatch):
    from src.domains.runtime import pipeline_status as ps
    from src.domains.runtime import public as rt_public

    calls: list[tuple] = []
    monkeypatch.setattr(rt_public, "segment_task_rows_any",
                        lambda *a, **k: calls.append((a, k)) or [])
    assert ps.load_segment_task_refs([RK], []) == {}
    assert calls == [], "空 seq 不得进入任务行查询"


def _patch_detail(monkeypatch, ri, number="85"):
    import src.domains.runtime.pipeline_status as ps

    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [RK])
    monkeypatch.setattr(ri, "_enforce_session_repo_scope", lambda u, ks: None)
    monkeypatch.setattr(ri, "_repo_is_hosted", lambda o, r: True)
    monkeypatch.setattr(ri, "guard_repo_read", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None, **kw: {
        str(number): {"stage": "coding", "internal_id": None, "title": "t", "issue_id": f"#{number}"}})
    monkeypatch.setattr(ri, "_task_status_map", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {str(number): []})
    monkeypatch.setattr(ri, "_issue_title_map", lambda ks, numbers=None: {str(number): "t"})
    monkeypatch.setattr(ri, "_resolve_issue_presence", lambda *a, **k: {
        "state": "exists", "vcs": None, "synced": False, "source": "ledger", "vcs_provider": ""})
    monkeypatch.setattr(ri, "_get_external_sync_status", lambda *a: None)
    monkeypatch.setattr(ri, "_issue_attachments_batch", lambda *a, **k: {})
    monkeypatch.setattr(ri, "_review_point_readonly", lambda *a, **k: {"status": "", "references": ""})
    monkeypatch.setattr(ri, "_pipeline_readout", lambda *a, **k: {
        "issue": {}, "summary": "", "status": "unknown", "segments": [],
        "seq_sources": [], "seq_source": "live", "as_of": "", "latest_seq": 0})
    monkeypatch.setattr(ri, "_issue_internal_id_by_number", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_stage_status_by_id", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_vcs_readback", lambda *a, **k: {
        "state": "", "labels": [], "priority": None, "issue_type": ""})
    monkeypatch.setattr(ri, "_issue_sync_fields", lambda *a, **k: {
        "vcs_check": "ok", "vcs_exists": True, "vcs_checked_at": ""})
    monkeypatch.setattr(ri, "_attach_person_nicknames", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_attach_detail_readout", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_attach_issue_visible_skipped", lambda *a, **k: None)
    monkeypatch.setattr(ps, "load_issue_business_status", lambda ks, n: ("coding", ""))
    monkeypatch.setattr(ps, "enrich_pipeline_business_status", lambda *a, **k: None)
    monkeypatch.setattr(ps, "_pipeline_segment_seqs", lambda p: [])
    monkeypatch.setattr(ps, "attach_observability", lambda *a, **k: None)


def test_detail_empty_pipeline_skips_task_query(monkeypatch):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.pipeline_status as ps
    from src.domains.runtime import public as rt_public

    _patch_detail(monkeypatch, ri)
    calls: list = []
    monkeypatch.setattr(ps, "load_segment_task_refs", lambda ks, seqs: calls.append(seqs) or {})
    monkeypatch.setattr(rt_public, "segment_task_rows_any",
                        lambda *a, **k: calls.append(("sql", a, k)) or [])
    ri.get_issue_detail("org", "issue8560", "85", user={"id": 1, "auth_type": "jwt"})
    assert calls == [], f"空 pipeline 不得触发任务行查询: {calls}"


def test_pipeline_empty_segments_skips_task_query(monkeypatch):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.pipeline_status as ps
    from src.domains.runtime import public as rt_public

    _patch_detail(monkeypatch, ri)
    monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_issue_group_events", lambda gm, ks, n: [])
    monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None: {"85": {"internal_id": None}})
    monkeypatch.setattr(ri, "_issue_native_state", lambda rk, n: "")
    monkeypatch.setattr(ps, "load_issue_business_status", lambda ks, n: ("coding", ""))
    monkeypatch.setattr(ps, "enrich_pipeline_business_status", lambda *a, **k: None)
    monkeypatch.setattr(ps, "_pipeline_segment_seqs", lambda p: [])
    monkeypatch.setattr(ps, "attach_observability", lambda *a, **k: None)
    calls: list = []
    monkeypatch.setattr(ps, "load_segment_task_refs", lambda ks, seqs: calls.append(seqs) or {})
    monkeypatch.setattr(rt_public, "segment_task_rows_any",
                        lambda *a, **k: calls.append(("sql", a, k)) or [])
    ri.get_issue_pipeline("org", "issue8560", "85", user={"id": 1, "auth_type": "jwt"})
    assert calls == [], f"空 pipeline 不得触发任务行查询: {calls}"


def test_pipeline_by_id_empty_events_skips_task_query(monkeypatch):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.pipeline_status as ps
    from src.domains.runtime import public as rt_public
    from src.domains.runtime import event_store
    from src.api import session_store

    class _Cur:
        def execute(self, *a, **k):
            return self

        def fetchone(self):
            return (RK, 85, "")

    @contextlib.contextmanager
    def _runtime_read(_db):
        yield _Cur()

    monkeypatch.setattr(ri, "runtime_read", _runtime_read)
    monkeypatch.setattr(ri, "_rt_db", object())
    monkeypatch.setattr(ri, "guard_repo_read", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None, **kw: {"85": {"internal_id": None}})
    monkeypatch.setattr(ri, "_issue_stage_status_by_id", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_native_state", lambda rk, n: "")
    monkeypatch.setattr(ri, "_pipeline_readout", lambda *a, **k: {
        "issue": {}, "summary": "", "status": "unknown", "segments": [],
        "seq_sources": [], "seq_source": "live", "as_of": "", "latest_seq": 0})
    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **k: ("scene", None))
    monkeypatch.setattr(session_store, "get_issue_stage", lambda *a, **k: None)
    monkeypatch.setattr(session_store, "get_carried_context", lambda *a, **k: None)
    monkeypatch.setattr(event_store, "get_events", lambda *a, **k: [])
    monkeypatch.setattr(ri, "_vcs_issue_lookup", lambda *a, **k: None)
    monkeypatch.setattr(ps, "attach_trace_origins_for", lambda *a, **k: None)
    monkeypatch.setattr(ps, "compute_node_statuses", lambda *a, **k: ([], None))
    monkeypatch.setattr(ps, "load_segment_task_refs", lambda ks, seqs: calls.append(seqs) or {})
    monkeypatch.setattr(ps, "attach_stall_state", lambda *a, **k: None)
    monkeypatch.setattr(ps, "extract_failed_node", lambda *a, **k: (None, ""))
    monkeypatch.setattr(ps, "attach_observability", lambda *a, **k: None)
    monkeypatch.setattr(rt_public, "segment_task_rows_any",
                        lambda *a, **k: calls.append(("sql", a, k)) or [])
    calls: list = []
    out = ri.get_issue_pipeline_by_id(85, user={"id": 1})
    assert out["events"] == []
    assert calls == [], f"空 events 不得触发任务行查询: {calls}"
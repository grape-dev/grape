"""Issue #7715：read-path lock migration, schema probe cache and PR ledger column."""
from __future__ import annotations

import json
import sqlite3
import threading

from src.domains.runtime.event_store import append_event
from src.domains.runtime import event_store, schema_probe
from src.domains.runtime.migrations import events_pr_number_column as pr_mig
from src.kernel.session_manager import db, db_lock

REPO_KEY = "gitcode:issue7715/ledger"
PR = "7715"
HEAD = "7715a0b0aa11bb22cc33dd44ee55ff6677889900"


def _clean(repo_key=REPO_KEY):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (repo_key,))
        db.commit()


def _seed_qa(repo_key=REPO_KEY, pr=PR, result="QA pass", status="completed",
             payload_extra=None):
    payload = {"issue_number": "5", "pr_number": pr, "context": result}
    if payload_extra:
        payload.update(payload_extra)
    return append_event(
        repo_key=repo_key, event_type="a2a_event", title="A2A: qa",
        issue_id="#5", source="a2a", agent_type="qa", summary="A2A: → qa",
        payload=payload, status=status, result=result)


class _ScopeCursor:
    """Wrap a sqlite cursor with an explicit cache scope for schema_probe."""

    def __init__(self, cursor, scope):
        self._c = cursor
        self.cache_scope = scope
        self.sql = []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        if params is None:
            self._c.execute(sql)
        else:
            self._c.execute(sql, params)
        return self

    def fetchall(self):
        return self._c.fetchall()

    def fetchone(self):
        return self._c.fetchone()

    def close(self):
        self._c.close()


def _table_info_sql(cur):
    return [s for s in cur.sql if "table_info" in s]


def test_column_exists_cache_hit_and_cross_process_ddl(tmp_path):
    db_path = tmp_path / "probe.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE cache_probe_7715 (id INTEGER)")
    conn.commit()
    other = sqlite3.connect(db_path)
    cur = _ScopeCursor(conn.cursor(), "case-7715-cache")
    schema_probe.invalidate_schema_cache("test-start")

    assert schema_probe.column_exists(cur, "cache_probe_7715", "new_col") is False
    assert len(_table_info_sql(cur)) == 1, "首次探测执行一次 PRAGMA table_info"
    assert schema_probe.column_exists(cur, "cache_probe_7715", "new_col") is False
    assert len(_table_info_sql(cur)) == 1, "命中缓存不得重复执行列探测 SQL"

    # 另一进程/连接提交 DDL：读进程不调用本地失效，也必须通过 DB schema 代次收敛。
    other.execute("ALTER TABLE cache_probe_7715 ADD COLUMN new_col TEXT DEFAULT ''")
    other.commit()
    assert schema_probe.column_exists(cur, "cache_probe_7715", "new_col") is True
    assert len(_table_info_sql(cur)) == 2, "跨进程 DDL 后重新探测一次"

    other.execute("ALTER TABLE cache_probe_7715 DROP COLUMN new_col")
    other.commit()
    assert schema_probe.column_exists(cur, "cache_probe_7715", "new_col") is False
    assert len(_table_info_sql(cur)) == 3, "回滚删列后缓存同步回退为 False"
    other.close()
    conn.close()


def test_column_exists_failed_probe_not_cached():
    class _Flaky:
        cache_scope = "case-7715-flaky"

        def __init__(self):
            self.calls = 0
            self.last_sql = ""

        def execute(self, sql, params=None):
            self.last_sql = sql
            if "table_info" in sql:
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("db down")
            return self

        def fetchall(self):
            return [(0, "id"), (1, "target_col")]

        def fetchone(self):
            return (1,) if "schema_version" in self.last_sql else None

    schema_probe.invalidate_schema_cache("test-flaky")
    cur = _Flaky()
    assert schema_probe.column_exists(cur, "t", "target_col") is False
    assert schema_probe.column_exists(cur, "t", "target_col") is True
    assert cur.calls == 2, "探测失败不缓存，下次必须重试"


def _make_legacy_events_conn(tmp_path):
    conn = sqlite3.connect(tmp_path / "legacy.sqlite")
    conn.execute(
        "CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
        "repo_key TEXT, issue_id TEXT, event_type TEXT, agent_type TEXT, "
        "payload TEXT, status TEXT, result TEXT)")
    rows = [
        (REPO_KEY, "#5", "a2a_event", "qa",
         json.dumps({"issue_number": "5", "pr_number": PR}), "completed", "pass"),
        (REPO_KEY, "#5", "a2a_event", "qa",
         json.dumps({"issue_number": "5", "pull_request": {"number": 42}}),
         "running", "nested"),
        (REPO_KEY, "#6", "issue_opened", "", "{}", "completed", ""),
    ]
    conn.executemany(
        "INSERT INTO events (repo_key, issue_id, event_type, agent_type, payload, "
        "status, result) VALUES (?,?,?,?,?,?,?)", rows)
    conn.commit()
    return conn


def test_pr_number_extraction_normalizes_digits_and_length(tmp_path):
    assert pr_mig.event_pr_number_from_payload({"pr_number": " #77 "}) == "77"
    assert pr_mig.event_pr_number_from_payload({"pr_number": 77}) == "77"
    assert pr_mig.event_pr_number_from_payload(
        {"pull_request": {"number": 42}}) == "42"
    assert pr_mig.event_pr_number_from_payload({"pr_number": "abc"}) == ""
    assert pr_mig.event_pr_number_from_payload({"pr_number": "7" * 40}) == ""
    assert pr_mig.event_pr_number_from_payload({"pr_number": True}) == ""
    assert pr_mig.event_pr_number_from_payload({"pr_number": "12345678901234567890123456789012"}) == (
        "12345678901234567890123456789012")

    conn = _make_legacy_events_conn(tmp_path)
    conn.execute(
        "INSERT INTO events (repo_key, issue_id, event_type, agent_type, payload, "
        "status, result) VALUES (?,?,?,?,?,?,?)",
        (REPO_KEY, "#7", "a2a_event", "qa",
         json.dumps({"pr_number": "x" * 40}), "running", "overlong"))
    conn.commit()
    report = pr_mig.ensure_events_pr_number_column(conn)
    assert report["updated"] == 2
    rows = conn.execute(
        "SELECT result, COALESCE(pr_number,'') FROM events WHERE seq>3 "
        "ORDER BY seq").fetchall()
    assert rows == [("overlong", "")], rows
    conn.close()


def test_migration_adds_shadow_column_immediately_and_rolls_back(tmp_path):
    conn = _make_legacy_events_conn(tmp_path)
    old_db_path = __import__("os").environ.get("DEVOPS_DB_PATH")
    try:
        # 让迁移的 _table_present 等判断按 sqlite 运行；列探测用显式 scope 隔离。
        cur = _ScopeCursor(conn.cursor(), "case-7715-migration")
        schema_probe.invalidate_schema_cache("test-migration")
        assert schema_probe.column_exists(cur, "events", "pr_number") is False

        report = pr_mig.ensure_events_pr_number_column(conn)
        assert report["updated"] == 2
        # 迁移内部已失效全局缓存，新列无需手工失效即可见
        assert schema_probe.column_exists(cur, "events", "pr_number") is True
        rows = conn.execute(
            "SELECT COALESCE(pr_number,'') FROM events ORDER BY seq").fetchall()
        assert rows == [(PR,), ("42",), ("",)], rows
        assert pr_mig._index_present(conn.cursor()) is True

        # 幂等重跑不重复写
        assert pr_mig.ensure_events_pr_number_column(conn)["updated"] == 0

        pr_mig.rollback_events_pr_number(conn)
        assert pr_mig._index_present(conn.cursor()) is False
        assert schema_probe.column_exists(cur, "events", "pr_number") is False
    finally:
        if old_db_path is not None:
            __import__("os").environ["DEVOPS_DB_PATH"] = old_db_path
        conn.close()


def test_qa_queries_hit_structured_index_and_keep_like_fallback():
    _clean()
    old_pass = _seed_qa(result="old pass")
    new_fail = _seed_qa(result="new fail")
    for _ in range(3):
        _seed_qa(pr="8888", result="other PR")
    # 老/脏行 pr_number 为空：LIKE 回退分支仍须找到
    _seed_qa(result="legacy row with empty shadow", payload_extra={
        "_force_empty_pr_shadow": True})

    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE events SET pr_number='' WHERE repo_key=? AND result=?",
            (REPO_KEY, "legacy row with empty shadow"))
        base = ("FROM events WHERE repo_key=? AND agent_type='qa' "
                "AND event_type='a2a_event' AND seq>? ")
        sql = (
            "SELECT seq " + base + "AND pr_number=? "
            "UNION ALL "
            "SELECT seq " + base + "AND COALESCE(pr_number,'')='' AND payload LIKE ? "
            "ORDER BY seq DESC LIMIT 5")
        plan = " ".join(str(r[-1]) for r in c.execute(
            "EXPLAIN QUERY PLAN " + sql,
            (REPO_KEY, old_pass, PR, REPO_KEY, old_pass, f"%{PR}%")).fetchall())
    assert pr_mig.INDEX_NAME in plan, plan

    got_after = event_store.find_qa_events_after_seq_by_pr(
        REPO_KEY, PR, old_pass, limit=5)
    seqs = [e["seq"] for e in got_after]
    assert new_fail in seqs and old_pass not in seqs
    assert "legacy row with empty shadow" in [e["result"] for e in got_after]

    completed = event_store.find_completed_qa_events_by_pr(REPO_KEY, PR, limit=10)
    assert new_fail in [e["seq"] for e in completed]
    assert "legacy row with empty shadow" in [e["result"] for e in completed]


def test_qa_and_detail_read_paths_do_not_enter_db_lock(monkeypatch):
    _clean()
    seq = _seed_qa(result="read path")

    class _ForbiddenLock:
        def __enter__(self):
            raise AssertionError("pure read path must not acquire db_lock")

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(event_store, "db_lock", _ForbiddenLock())
    assert event_store.find_qa_events_after_seq_by_pr(
        REPO_KEY, PR, max(1, seq - 1), limit=5)
    assert event_store.find_completed_qa_events_by_pr(REPO_KEY, PR)
    assert event_store.find_latest_qa_event_by_pr(REPO_KEY, PR)
    assert event_store.find_event_by_seq(REPO_KEY, seq)["seq"] == seq
    assert event_store.read_event_failure(REPO_KEY, seq)["status"] == "completed"
    assert event_store.get_event_count(REPO_KEY) >= 1
    assert event_store.get_events(REPO_KEY, agent_type="qa", limit=5)


def test_concurrent_reader_thread_does_not_regress_writes():
    _clean()
    _seed_qa(result="baseline")
    errors = []
    stop = threading.Event()

    def _reader():
        try:
            while not stop.is_set():
                event_store.find_completed_qa_events_by_pr(REPO_KEY, PR, limit=20)
                event_store.find_qa_events_after_seq_by_pr(REPO_KEY, PR, 1, limit=20)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=_reader)
    t.start()
    try:
        for i in range(10):
            _seed_qa(result=f"concurrent-{i}")
    finally:
        stop.set()
        t.join(timeout=10)
    assert not errors, errors
    rows = event_store.find_completed_qa_events_by_pr(REPO_KEY, PR, limit=50)
    assert len([e for e in rows if (e.get("result") or "").startswith("concurrent-")]) == 10


def test_qa_ledger_second_query_executes_zero_schema_sql(monkeypatch):
    from src.domains.runtime import db_read

    _clean()
    seq = _seed_qa(result="probe cache warm")
    sql_seen = []

    class _Cur:
        def __init__(self, cur):
            self._c = cur

        def execute(self, sql, params=None):
            sql_seen.append(sql)
            if params is None:
                self._c.execute(sql)
            else:
                self._c.execute(sql, params)
            return self

        def fetchall(self):
            return self._c.fetchall()

        def fetchone(self):
            return self._c.fetchone()

        def close(self):
            self._c.close()

        def __getattr__(self, item):
            return getattr(self._c, item)

    class _Conn:
        def __init__(self, conn):
            self._conn = conn

        def cursor(self):
            return _Cur(self._conn.cursor())

    real_conn = db_read._thread_reader_conn()
    monkeypatch.setattr(db_read, "_thread_reader_conn", lambda: _Conn(real_conn))
    schema_probe.invalidate_schema_cache("test-qa-probe-count")

    event_store.find_qa_events_after_seq_by_pr(REPO_KEY, PR, max(1, seq - 1), limit=5)
    first_schema = [s for s in sql_seen if "PRAGMA table_info" in s]
    assert len(first_schema) == 5, first_schema
    sql_seen.clear()
    event_store.find_qa_events_after_seq_by_pr(REPO_KEY, PR, max(1, seq - 1), limit=5)
    assert [s for s in sql_seen if "PRAGMA table_info" in s] == [], sql_seen

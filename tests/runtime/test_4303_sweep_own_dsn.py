import contextlib
import time

import pytest

from src.kernel import db_registry
from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import cleanup

_REPO = "gitcode:org/i4303-sweep"
_OLD_STARTED = "2020-01-01T00:00:00+00:00"


@pytest.fixture(autouse=True)
def _past_restart_window(monkeypatch):
    monkeypatch.setattr(cleanup, "_PROCESS_STARTED_AT", time.time() - 3600)


@pytest.fixture(autouse=True)
def _clean_rows():
    def _purge():
        with db_lock:
            for t in ("events", "agent_tasks", "event_active_guard"):
                try:
                    db.cursor().execute(
                        f"DELETE FROM {t} WHERE repo_key LIKE '{_REPO}%'")
                except Exception:
                    pass
            db.commit()
    _purge()
    yield
    _purge()


class _FakeRawCursor:

    def __init__(self, log):
        self._log = log
        self._conn: "_FakeRawPyConn | None" = None
        self._rows = []
        self.rowcount = 0
        self.lastrowid = 0

    def execute(self, sql, params=None):
        self._log.append((" ".join(sql.split()), params))
        _sqlite_sql = sql
        if params is not None:
            if "?" in sql:
                raise TypeError(
                    "not all arguments converted during string formatting")
            _sqlite_sql = sql.replace("%s", "?")
        with db_lock:
            cur = db.cursor()
            if params is not None:
                cur.execute(_sqlite_sql, params)
            else:
                cur.execute(_sqlite_sql)
            try:
                self._rows = cur.fetchall()
            except Exception:
                self._rows = []
            self.rowcount = getattr(cur, "rowcount", 0)
            db.commit()
        return self

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    @property
    def connection(self):
        return self._conn


class _FakeRawPyConn:

    def __init__(self, log):
        self._log = log

    def cursor(self, *a, **kw):
        cur = _FakeRawCursor(self._log)
        cur._conn = self
        return cur


class _FakeOwnConn:

    def __init__(self, log, raw_conn):
        self._log = log
        self._raw_conn = raw_conn
        self.executed = log

    def cursor(self, *a, **kw):
        cur = _FakeRawCursor(self._log)
        cur._conn = self._raw_conn
        return db_registry._CompatCursor(cur)

    def commit(self):
        pass

    def close(self):
        pass


@pytest.fixture
def own_dsn_topology(monkeypatch):
    log: list = []
    conn = _FakeOwnConn(log, _FakeRawPyConn(log))
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda domain: domain == "runtime")
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda domain, autocommit=True: conn)
    monkeypatch.setattr(cleanup, "_PROCESS_STARTED_AT", time.time() - 3600)
    return conn


def _mk_running_event(started_at=_OLD_STARTED, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, started_at) VALUES (?, '#1', 'issue_opened', 'vod', 't', ?, ?)",
            (_REPO, status, started_at))
        db.commit()
        return c.lastrowid


def _mk_task(tid, seq, status, exit_code=None, result_text=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "status, exit_code, result_text, prompt, repo_key, agent_type) "
            "VALUES (?, 'sess', 0, ?, ?, ?, ?, 'p', ?, 'vod')",
            (tid, seq, status, exit_code, result_text, _REPO))
        db.commit()


def _event_row(seq):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, exit_code, result FROM events WHERE seq=?",
            (seq,)).fetchone()


def _all_executed(conn):
    return conn.executed


class TestOwnDsnPerSeqRecovery:

    def test_per_seq_update_no_typeerror_no_bulk(self, own_dsn_topology):
        seq_no_task = _mk_running_event()
        seq_timeout = _mk_running_event()
        _mk_task("t-i4303-pend", seq_timeout, "pending_self_report")

        fixed = cleanup.sweep_stuck_events_once(no_start_minutes=10, stale_minutes=30)
        assert fixed == 2

        row_a, row_b = _event_row(seq_no_task), _event_row(seq_timeout)
        assert row_a[0] == "failed" and "创建任务失败" in row_a[2]
        assert row_b[0] == "failed" and "running 超时" in row_b[2]
        assert "创建任务失败" not in row_b[2]

        updates = [(s, p) for s, p in _all_executed(own_dsn_topology)
                   if s.startswith("UPDATE events SET status='failed'")
                   and "WHERE seq=%s" in s]
        assert updates, "per-seq 文案 UPDATE 应该发生（而不是 bulk）"
        for sql, params in updates:
            assert "?" not in sql, f"未翻译的 ? 泄漏进裸游标 SQL: {sql}"
            assert "%s" in sql
            assert len(params) == 3
        assert not [s for s, _ in _all_executed(own_dsn_topology)
                    if "UPDATE events" in s and "seq IN (" in s]

    def test_terminal_task_cascades_with_real_result(self, own_dsn_topology):
        real_text = "PR #2119 head cacd602f 架构审查 APPROVED，已通知人工合并"
        seq_term = _mk_running_event()
        _mk_task("t-i4303-done", seq_term, "completed", exit_code=0,
                 result_text=real_text)
        seq_no_task = _mk_running_event()

        fixed = cleanup.sweep_stuck_events_once(no_start_minutes=10, stale_minutes=30)
        assert fixed == 2

        row_t = _event_row(seq_term)
        assert row_t[0] == "completed", "终态任务的事件必须级联 completed，不是 failed"
        assert row_t[1] == 0
        assert real_text in row_t[2], "必须回填任务真实结论"
        assert "sweeper 兜底回收" not in row_t[2]
        assert _event_row(seq_no_task)[0] == "failed"


class TestRestartGraceWindow:

    def test_fresh_start_skips_inflight_recovery(self, monkeypatch):
        seq = _mk_running_event()
        monkeypatch.setattr(cleanup, "_PROCESS_STARTED_AT", time.time())
        assert cleanup.sweep_stuck_events_once(no_start_minutes=10,
                                               stale_minutes=30) == 0
        row = _event_row(seq)
        assert row[0] == "running", "重启恢复窗口内的在途事件不得被回收"
        assert not row[2]

    def test_window_expired_recovers_as_before(self, monkeypatch):
        seq = _mk_running_event()
        monkeypatch.setattr(cleanup, "_PROCESS_STARTED_AT", time.time() - 3600)
        assert cleanup.sweep_stuck_events_once(no_start_minutes=10,
                                               stale_minutes=30) == 1
        assert _event_row(seq)[0] == "failed"

    def test_grace_disabled_by_env(self, monkeypatch):
        seq = _mk_running_event()
        monkeypatch.setenv("SWEEPER_RESTART_GRACE_MINUTES", "0")
        monkeypatch.setattr(cleanup, "_PROCESS_STARTED_AT", time.time())
        assert cleanup.sweep_stuck_events_once(no_start_minutes=10,
                                               stale_minutes=30) == 1
        assert _event_row(seq)[0] == "failed"

    def test_fresh_start_skips_in_own_dsn_topology(self, monkeypatch,
                                                   own_dsn_topology):
        seq = _mk_running_event()
        monkeypatch.setattr(cleanup, "_PROCESS_STARTED_AT", time.time())
        assert cleanup.sweep_stuck_events_once(no_start_minutes=10,
                                               stale_minutes=30) == 0
        assert _event_row(seq)[0] == "running"


class _BlownSeqUpdateCursor:

    def __init__(self, inner):
        self._inner = inner
        self.executed = []

    def execute(self, sql, params=None):
        norm = " ".join(sql.split())
        self.executed.append((norm, params))
        if "UPDATE events" in norm and "WHERE seq=?" in norm:
            raise RuntimeError("simulated per-seq write failure")
        if params is not None:
            return self._inner.execute(sql, params)
        return self._inner.execute(sql)

    def __getattr__(self, item):
        return getattr(self._inner, item)


class TestPerSeqDegradation:

    @pytest.fixture
    def blown_per_seq_writes(self, monkeypatch):
        blown = []

        @contextlib.contextmanager
        def _sweep_cursor():
            with db_lock:
                cur = _BlownSeqUpdateCursor(db.cursor())
                blown.append(cur)
                yield cur

        monkeypatch.setattr(cleanup, "_sweep_cursor", _sweep_cursor)
        monkeypatch.setattr(cleanup, "_second_sweep_cursor",
                            lambda c: _BlownSeqUpdateCursor(db.cursor()))
        return blown

    def test_degrade_then_last_resort_bulk_uses_bound_params(
            self, monkeypatch, blown_per_seq_writes, caplog):
        seq = _mk_running_event()
        _mk_task("t-i4303-pend2", seq, "pending_self_report")

        with caplog.at_level("WARNING", logger="devops-bot"):
            fixed = cleanup.sweep_stuck_events_once(no_start_minutes=10,
                                                   stale_minutes=30)
        assert fixed == 1
        row = _event_row(seq)
        assert row[0] == "failed"
        assert "running 超时" in row[2]

        assert any("per-seq recovery failed for seq=" in r.message
                   for r in caplog.records)
        assert any("degraded per-seq recovery failed" in r.message
                   for r in caplog.records)
        bulk = [(s, p) for cur in blown_per_seq_writes for s, p in cur.executed
                if "UPDATE events" in s and "seq IN (" in s]
        assert bulk, "降级失败后应走最后手段 bulk"
        for sql, params in bulk:
            assert cleanup._TIMEOUT_TXT not in sql, "文案不得内联进 SQL"
            assert params[1] == cleanup._TIMEOUT_TXT, "文案必须经绑定参数传入"

    def test_degraded_pass_recovers_when_second_cursor_blown(
            self, monkeypatch, caplog):
        monkeypatch.setattr(cleanup, "_second_sweep_cursor",
                            lambda c: _BlownSeqUpdateCursor(db.cursor()))
        seq = _mk_running_event()
        _mk_task("t-i4303-pend3", seq, "pending_self_report")

        with caplog.at_level("WARNING", logger="devops-bot"):
            fixed = cleanup.sweep_stuck_events_once(no_start_minutes=10,
                                                   stale_minutes=30)
        assert fixed == 1
        row = _event_row(seq)
        assert row[0] == "failed" and "running 超时" in row[2]
        assert any("per-seq recovery failed for seq=" in r.message
                   for r in caplog.records)
        assert not any("last-resort" in r.message for r in caplog.records)

    def test_degraded_pass_keeps_terminal_event_running_on_write_failure(
            self, monkeypatch, blown_per_seq_writes, caplog):
        real_text = "降级重读后回填的真实结论"
        seq_term = _mk_running_event()
        _mk_task("t-i4303-deg", seq_term, "completed", exit_code=0,
                 result_text=real_text)

        with caplog.at_level("DEBUG", logger="devops-bot"):
            fixed = cleanup.sweep_stuck_events_once(no_start_minutes=10,
                                                   stale_minutes=30)
        assert fixed == 0
        row = _event_row(seq_term)
        assert row[0] == "running", "级联写失败时不得把 completed 任务的事件标成 failed"
        assert any("per-seq" in r.message and f"seq={seq_term}" in r.message
                   for r in caplog.records)
        assert any("cascade retry failed" in r.message
                   for r in caplog.records)
        assert not [s for cur in blown_per_seq_writes for s, _ in cur.executed
                    if "UPDATE events" in s and "seq IN (" in s]

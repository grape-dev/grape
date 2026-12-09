"""Issue #6146：autopilot 重复派发 / 排队误判 / 最小运行时长 / 密文注入回归。

覆盖：
- 库级单飞：同一 autopilot task_id 存在非终态 execution 时拒绝新建，终态后可再建；
- 轮询超时三类归因：queue_wait_timeout / tool_call_hung / task_runtime_timeout；
- 认领后最小运行时长保护（<60s 不杀）；
- 阈值分层：排队硬阈值 < 轮询超时；
- is_secret 自定义字段经显式放行清单进入 hermes ACP 环境。
"""
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import scheduler as S
from src.domains.runtime.engine import queue_starve as QS
from src.domains.runtime.agents.executor import _build_acp_envs

TID = 961461
ATID = "t_i6146_poll"
SEQ = 961461
RK = "gitcode:issue6146/runtime"


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM task_messages WHERE task_id=?", (ATID,)),
            ("DELETE FROM agent_tasks WHERE id=?", (ATID,)),
            ("DELETE FROM autopilot_executions WHERE task_id=? OR id IN (?,?)", (TID, SEQ, SEQ + 1)),
            ("DELETE FROM events WHERE seq=?", (SEQ,)),
        ):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        db.commit()


def _seed_task(status="running", started_secs_ago=900, messages=None):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (ATID,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "issue_id, event_type, status, prompt, cwd, skill_files, env_extra, event_seq, "
            "skill, started_at, created_at, errors) "
            "VALUES (?,?,0,?,'coding',?,'autopilot_event',?,'x','','{}','{}',?,'coding',?,?,NULL)",
            (ATID, "sess-" + ATID, RK, f"autopilot-{TID}", status, SEQ,
             _iso_ago(started_secs_ago) if started_secs_ago is not None else None,
             _iso_ago(started_secs_ago or 120)))
        if messages:
            for i, (typ, ago) in enumerate(messages, start=1):
                c.execute(
                    "INSERT INTO task_messages (task_id, seq, type, tool, input_json, content, created_at) "
                    "VALUES (?,?,?, 'bash', '{}', 'x', ?)",
                    (ATID, i, typ, _iso_ago(ago)))
        db.commit()


def _seed_exec(status="dispatched"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM autopilot_executions WHERE id=?", (SEQ,))
        c.execute(
            "INSERT INTO autopilot_executions "
            "(id, task_id, status, a2a_seq, agent_task_id, started_at, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (SEQ, TID, status, SEQ, ATID, _iso_ago(900), _iso_ago(900)))
        db.commit()


def _task_row():
    with db_lock:
        return db.cursor().execute(
            "SELECT status, errors FROM agent_tasks WHERE id=?", (ATID,)).fetchone()


def _exec_row():
    with db_lock:
        return db.cursor().execute(
            "SELECT status, error, error_code FROM autopilot_executions WHERE id=?",
            (SEQ,)).fetchone()


def _codes(errors):
    try:
        return [e.get("error_code") for e in json.loads(errors or "[]") if isinstance(e, dict)]
    except Exception:
        return []


def _run_poll(timeout=0.15):
    return asyncio.run(S._poll_dispatched_completion(SEQ, timeout=timeout, poll_interval=0.02))


def setup_function(_):
    _clean()


def teardown_function(_):
    _clean()


def test_queue_threshold_layering_before_poll_timeout(monkeypatch):
    monkeypatch.delenv("QUEUE_STARVED_WARN_SECONDS", raising=False)
    monkeypatch.delenv("QUEUE_STARVED_CANCEL_SECONDS", raising=False)
    warn, cancel, _min_age = QS.thresholds()
    assert warn < cancel
    assert cancel < S._autopilot_poll_timeout()
    # 长尾巡检轮询单独一档，且允许部署级覆盖
    monkeypatch.setenv("AUTOPILOT_POLL_TIMEOUT_SECONDS", "6000")
    assert S._autopilot_poll_timeout() == 6000


def test_create_execution_single_flight_blocks_until_terminal():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM autopilot_executions WHERE task_id=?", (TID,))
        c.execute("DELETE FROM agent_tasks WHERE issue_id=?", (f"autopilot-{TID}",))
        db.commit()
    first = S._create_execution(TID, "coding", single_flight=True)
    assert first > 0
    assert S._create_execution(TID, "coding", single_flight=True) == 0, "非终态执行必须被单飞拦下"
    S._update_execution_result(first, "failed", error="test")
    assert S._create_execution(TID, "coding", single_flight=True) > 0, "终态后应允许正常重跑"


def test_single_flight_sql_mysql_compatible_and_uses_named_lock(monkeypatch):
    """Issue #6146 QA P1：MySQL 上必须带派生表（无 FROM 的 WHERE 会 1064），
    且并发单飞靠连接级 GET_LOCK 串行化「查重+插入」。"""
    import src.kernel.mysql_compat as _mc
    import src.kernel.db_registry as _db_reg

    executed = []

    class _FakeCursor:
        def __init__(self):
            self.rowcount = 0
            self.lastrowid = 4242
            self._row = None

        def execute(self, sql, params=None):
            executed.append(sql)
            if "GET_LOCK" in sql:
                self._row = (1,)
            elif "RELEASE_LOCK" in sql:
                self._row = (1,)
            elif sql.lstrip().upper().startswith("INSERT"):
                self.rowcount = 1
            return self

        def fetchone(self):
            return self._row

    class _FakeConn:
        def __init__(self):
            self._cur = _FakeCursor()
            self.closed = False

        def cursor(self):
            return self._cur

        def close(self):
            self.closed = True

    conn = _FakeConn()
    monkeypatch.setattr(_mc, "get_db_backend", lambda: "mysql")
    monkeypatch.setattr(_db_reg, "uses_own_dsn", lambda _d: True)
    monkeypatch.setattr(_db_reg, "new_connection", lambda *a, **kw: conn)

    got = S._create_execution(TID, "coding", single_flight=True)
    assert got == 4242
    upsert = [q for q in executed if q.lstrip().upper().startswith("INSERT")]
    assert upsert, "必须执行单飞插入"
    assert "FROM (SELECT 1 AS _one) AS _rows" in upsert[0], upsert[0]
    assert any("GET_LOCK" in q for q in executed)
    assert any("RELEASE_LOCK" in q for q in executed)
    assert conn.closed, "池外专用连接必须真关，避免持锁会话残留"


def test_single_flight_mysql_single_db_uses_dedicated_connection(monkeypatch):
    """Issue #6146 QA P1：单库 MySQL（仅 DEVOPS_DB_*、无 GRAPE_DSN_RUNTIME）不得走
    db_registry.new_connection（会抛 RuntimeError: domain 'runtime' 无自有 DSN），
    应回落到 session_manager.db.dedicated_connection() 并显式 commit。"""
    import src.kernel.mysql_compat as _mc
    import src.kernel.db_registry as _db_reg
    import src.kernel.session_manager as _sm

    executed = []
    committed = {"n": 0}

    class _FakeCursor:
        def __init__(self):
            self.rowcount = 0
            self.lastrowid = 7777
            self._row = None

        def execute(self, sql, params=None):
            executed.append(sql)
            if "GET_LOCK" in sql or "RELEASE_LOCK" in sql:
                self._row = (1,)
            elif sql.lstrip().upper().startswith("INSERT"):
                self.rowcount = 1
            return self

        def fetchone(self):
            return self._row

    class _FakeConn:
        def __init__(self):
            self.closed = False

        def cursor(self):
            return _FakeCursor()

        def commit(self):
            committed["n"] += 1

        def close(self):
            self.closed = True

    conn = _FakeConn()
    monkeypatch.setattr(_mc, "get_db_backend", lambda: "mysql")
    monkeypatch.setattr(_db_reg, "uses_own_dsn", lambda _d: False)

    def _boom(*_a, **_kw):
        raise AssertionError("single-DB MySQL must not call db_registry.new_connection")

    monkeypatch.setattr(_db_reg, "new_connection", _boom)
    monkeypatch.setattr(
        _sm, "db",
        type("_DBProxy", (), {"dedicated_connection": staticmethod(lambda: conn)})())

    got = S._create_execution(TID, "coding", single_flight=True)
    assert got == 7777
    assert committed["n"] == 1, "单库专用连接（autocommit=False）必须显式 commit"
    assert any("GET_LOCK" in q for q in executed)
    assert any("RELEASE_LOCK" in q for q in executed)
    assert conn.closed, "池外专用连接必须真关，避免持锁会话残留"


def test_poll_timeout_queue_wait_timeout_with_candidate_count():
    # Issue #6146 QA P2：未认领（回炉/queued，started_at 空）不在此终止——否则
    # expected_started_at 为空会丧失乐观条件、误杀归因后瞬间被认领的新执行。
    # 排队饿死交由 queue_starve 硬阈值收口；轮询只写 exec failed 诊断。
    _seed_task(status="queued", started_secs_ago=None)
    _seed_exec(status="dispatched")
    assert _run_poll() == "failed"
    row = _task_row()
    assert row[0] == "queued", "未认领任务不得被轮询终止"
    assert S.ERROR_QUEUE_WAIT_TIMEOUT not in (row[1] or "")
    exec_row = _exec_row()
    assert exec_row[2] == S.ERROR_QUEUE_WAIT_TIMEOUT
    for token in ("waited_seconds=", "candidate_count="):
        assert token in (exec_row[1] or ""), exec_row[1]
    assert "worker 执行超时" not in (exec_row[1] or "")


def test_queue_wait_timeout_text_uses_queue_hard_threshold(monkeypatch):
    """Issue #6146 QA P2：文案中的硬阈值必须是排队硬阈值(1800)，不是轮询超时(5400)。"""
    seen = {}

    def _fake_timeout_text(probe, waited, cancel_seconds):
        seen["cancel"] = int(cancel_seconds)
        return "fake"

    monkeypatch.setattr(QS, "timeout_text", _fake_timeout_text)

    class _Cur:
        def execute(self, *a, **kw):
            return self

        def fetchone(self):
            return None

    S._classify_poll_timeout(_Cur(), SEQ, ATID, "queued", "", _iso_ago(5400), 5400)
    assert seen["cancel"] == QS.thresholds()[1]
    assert seen["cancel"] != 5400


def test_poll_timeout_tool_call_hung_attribution():
    _seed_task(status="running", started_secs_ago=900,
               messages=[("tool_use", 820), ("tool_use", 800)])
    _seed_exec(status="dispatched")
    assert _run_poll() == "failed"
    row = _task_row()
    assert row[0] == "failed"
    assert S.ERROR_TOOL_CALL_HUNG in _codes(row[1])
    assert _exec_row()[2] == S.ERROR_TOOL_CALL_HUNG


def test_poll_timeout_runtime_attribution_when_last_progress_not_tool():
    _seed_task(status="running", started_secs_ago=900, messages=[("text", 10)])
    _seed_exec(status="dispatched")
    assert _run_poll() == "failed"
    row = _task_row()
    assert row[0] == "failed"
    assert S.ERROR_TASK_RUNTIME_TIMEOUT in _codes(row[1])
    assert _exec_row()[2] == S.ERROR_TASK_RUNTIME_TIMEOUT


def test_poll_min_runtime_guard_does_not_kill_recent_claim(monkeypatch):
    monkeypatch.setenv("AUTOPILOT_MIN_RUNTIME_SECONDS", "60")
    _seed_task(status="running", started_secs_ago=0, messages=[("tool_use", 0)])
    _seed_exec(status="dispatched")
    assert _run_poll() == "failed"
    row = _task_row()
    assert row[0] == "running", "认领后 60s 内不得被巡检终止"
    assert S.ERROR_TOOL_CALL_HUNG not in _codes(row[1])


def test_secret_custom_field_forwarded_via_explicit_allowlist():
    proc_env = {
        "REPORT_PAT": "secret-value",
        "REPO_OWNER": "grape-dev",
    }
    # 无放行清单：_PAT 不在上下文前缀，仍不进入 ACP（保持默认收敛）
    assert "REPORT_PAT" not in _build_acp_envs({}, proc_env)
    # 新版清单登记 name→value，executor 取登记值放行
    proc_env["GRAPE_CUSTOM_ENV_ALLOW"] = json.dumps({"REPORT_PAT": "secret-value"})
    env = _build_acp_envs({}, proc_env)
    assert env["REPORT_PAT"] == "secret-value"
    assert env["REPO_OWNER"] == "grape-dev"
    # Issue #6146 QA P3：放行清单本身（name→value，含明文密文）不得整包注入沙箱。
    assert "GRAPE_CUSTOM_ENV_ALLOW" not in env
    from src.domains.runtime.agents.executor import is_acp_context_env
    assert not is_acp_context_env("GRAPE_CUSTOM_ENV_ALLOW")


def test_bounded_json_list_drops_earliest_keeps_latest_parseable():
    """Issue #6146 QA P3：errors 超限按条目丢弃最早项，绝不从 JSON 中间截断。"""
    items = [{"error_code": "OLD", "reason": "x" * 1000} for _ in range(20)]
    items.append({"error_code": "NEW", "reason": "latest"})
    out = QS._bounded_json_list(items)
    assert len(out) <= QS._MAX_ERRORS_TEXT
    parsed = json.loads(out)
    assert parsed[-1]["error_code"] == "NEW"
    assert all(e["error_code"] == "OLD" for e in parsed[:-1])


def test_secret_allowlist_rejects_reserved_and_unregistered_sensitive_keys():
    """Issue #6146 QA P3：清单不得成为敏感键旁路——保留名与未登记的 proc_env
    大写敏感键（如 *_KEY/BOT_*）都不得进入 ACP。"""
    proc_env = {
        "MY_API_KEY": "should-not-leak",   # 敏感后缀、未在清单登记
        "HOME": "/root",                    # 系统保留名
        "REPORT_PAT": "ok",
        # 清单登记 REPORT_PAT，并故意塞入保留名；保留名必须被 executor 再拒一次
        "GRAPE_CUSTOM_ENV_ALLOW": json.dumps({
            "REPORT_PAT": "ok", "HOME": "/root",
        }),
    }
    env = _build_acp_envs({}, proc_env)
    assert env["REPORT_PAT"] == "ok"
    assert "MY_API_KEY" not in env
    assert "HOME" not in env


def test_secret_allowlist_legacy_list_still_filters_reserved_names():
    """旧版 name 数组清单兼容，但仍排除保留名（纵深防御）。"""
    proc_env = {
        "REPORT_PAT": "ok",
        "HOME": "/root",
        "GRAPE_CUSTOM_ENV_ALLOW": json.dumps(["REPORT_PAT", "HOME"]),
    }
    env = _build_acp_envs({}, proc_env)
    assert env["REPORT_PAT"] == "ok"
    assert "HOME" not in env


def test_injection_sites_write_custom_env_allowlist():
    import inspect
    from src.domains.runtime.engine import scheduler as _s
    from src.domains.runtime.pipeline import event_pipeline as _ep
    sch_src = inspect.getsource(_s._execute_autopilot_agent)
    ep_src = inspect.getsource(_ep._inject_scene_env)
    assert "CUSTOM_ENV_ALLOW_KEY" in sch_src
    assert "CUSTOM_ENV_ALLOW_KEY" in ep_src

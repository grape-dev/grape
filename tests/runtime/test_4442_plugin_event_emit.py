"""Issue #4442 回归测试：重派 plugin 事件（pipeline/node/requeued）可靠投递 + 失败可观测。

覆盖 spec 验收标准：
- AC-1 无 running loop（threading.Thread 模拟 AnyIO 线程池）+ plugin 模式 → 事件**恰好
  emit 一次**，且不再出现 `plugin event emit failed` WARNING；
- AC-2 有 running loop（create_task 路径）同样只 emit 一次；
- AC-3 有主 loop 引用（run_coroutine_threadsafe 路径）同样只 emit 一次，且投递落在主 loop；
- AC-4 `_bus.emit` 抛异常 → WARNING 含 seq/task_id/repo_key/issue_id/agent_type，
  `grape_pipeline_event_emit_fail_total{reason=emit_error}` +1，重派回执语义不变；
- AC-5 失败路径不漏报：loop 侧异步异常（create_task / Future）经 done 回调同口径打点；
- AC-6 改动文件无残留 `asyncio.get_event_loop()`（源级守卫）。
"""
import asyncio
import os
import sys
import threading

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import pytest

RK = "gitcode:test/i4442"
_EMIT_WARN = "plugin event emit failed"


# ===== 数据夹具（同 tests/runtime/test_issue_521_redispatch_queued.py 口径）=====


@pytest.fixture()
def setup_db(monkeypatch):
    import sqlite3
    from src.domains.runtime.engine import service as svc

    test_db = sqlite3.connect(":memory:", check_same_thread=False)
    test_db.execute("PRAGMA foreign_keys=OFF")
    test_db.executescript("""
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, agent_session_id TEXT DEFAULT '', runtime_id INTEGER DEFAULT 0,
        event_seq INTEGER, issue_id TEXT DEFAULT '', repo_key TEXT DEFAULT '',
        agent_type TEXT DEFAULT '', skill TEXT DEFAULT '', skill_id INTEGER DEFAULT 0,
        prompt TEXT DEFAULT '', cwd TEXT DEFAULT '', runtime_session_id TEXT DEFAULT '',
        event_type TEXT DEFAULT '', account TEXT DEFAULT '', user_id INTEGER DEFAULT 0,
        repo_gitcode_token TEXT DEFAULT '', env_extra TEXT DEFAULT '{}',
        skill_files TEXT DEFAULT '{}', server_url TEXT DEFAULT '',
        issue_session_id TEXT DEFAULT '',
        project_info_files TEXT DEFAULT '{}', project_info_meta TEXT DEFAULT '{}',
        knowledge_files TEXT DEFAULT '{}', project_info_file_urls TEXT DEFAULT '{}',
        knowledge_file_urls TEXT DEFAULT '{}', attempts INTEGER DEFAULT 0,
        pool_agent_type TEXT DEFAULT '', affinity_runtime_id INTEGER DEFAULT 0,
        pool_tag TEXT DEFAULT '', pool_engine_ids TEXT DEFAULT '', pool_selector TEXT DEFAULT '',
        status TEXT DEFAULT 'queued', stream_ended INTEGER DEFAULT 0, self_reported INTEGER DEFAULT 0,
        exit_code INTEGER, result_text TEXT DEFAULT '', errors TEXT DEFAULT '', stderr TEXT DEFAULT '',
        usage_json TEXT DEFAULT '{}', started_at TEXT, completed_at TEXT, created_at TEXT,
        user_gitcode_token TEXT DEFAULT ''
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, installed INTEGER DEFAULT 0, credential_id INTEGER DEFAULT 0,
        last_seen_at TEXT, scope TEXT DEFAULT '', busy_slots INTEGER DEFAULT 0,
        max_concurrent INTEGER DEFAULT 4, probe_status TEXT DEFAULT ''
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', device_name TEXT DEFAULT '', status TEXT DEFAULT 'active'
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4, enabled INTEGER DEFAULT 1
    );
    CREATE TABLE events (
        seq INTEGER PRIMARY KEY, repo_key TEXT, event_type TEXT, source TEXT, issue_id TEXT,
        title TEXT, summary TEXT, actor TEXT, payload TEXT DEFAULT '', agent_type TEXT,
        runtime TEXT, skill TEXT, status TEXT, exit_code INTEGER, duration REAL,
        agent_logs TEXT, result TEXT, structured_output TEXT,
        created_at TEXT, started_at TEXT, completed_at TEXT, entity_type TEXT DEFAULT ''
    );
    CREATE TABLE devops_agent_session (
        repo_key TEXT, agent_type TEXT, runtime_id INTEGER DEFAULT 0
    );
    """)
    _lock = threading.RLock()
    import src.kernel.session_manager as _sm
    import src.domains.runtime.event_store as _es
    monkeypatch.setattr(_sm, "db", test_db, raising=False)
    monkeypatch.setattr(_sm, "db_lock", _lock, raising=False)
    monkeypatch.setattr(_es, "db", test_db, raising=False)
    monkeypatch.setattr(_es, "db_lock", _lock, raising=False)
    monkeypatch.setattr(svc, "db", test_db, raising=False)
    monkeypatch.setattr(svc, "db_lock", _lock, raising=False)
    # _DomainDbProxy 在测试环境会走 uses_own_dsn 分支连真库 —— 直接钉死本用例内存库
    import src.domains.runtime.routes.events as _ev
    monkeypatch.setattr(_ev, "_rt_db", test_db, raising=False)
    yield test_db
    test_db.close()


def _mk_task(c, tid, status, runtime_id=0, pool_tag="", seq=9401):
    c.execute(
        "INSERT INTO agent_tasks (id, status, runtime_id, pool_tag, pool_engine_ids, pool_selector, "
        "agent_session_id, issue_session_id, created_at, agent_type, event_seq, repo_key, "
        "issue_id, prompt, skill, event_type, account) "
        "VALUES (?,?,?,?,'','', 's1', 'is', datetime('now'), 'coding', ?, ?, '5', 'do work', "
        "'skillx', 'push', 'tester')",
        (tid, status, runtime_id, pool_tag, seq, RK))
    c.commit()


_EVT = {"seq": 9401, "repo_key": RK, "issue_id": "5", "event_type": "push",
        "status": "running", "payload": "{}", "source": "gitcode", "actor": "tester",
        "agent_type": "coding", "scene_id": ""}


class _FakeBus:
    """最小事件总线替身：记录每次 emit 的事件与执行 loop（可注入异常）。"""

    def __init__(self, exc=None):
        self.calls = []
        self.loops = []
        self.exc = exc

    async def emit(self, event):
        self.calls.append(event)
        try:
            self.loops.append(asyncio.get_running_loop())
        except RuntimeError:
            self.loops.append(None)
        if self.exc is not None:
            raise self.exc


def _common_patches(monkeypatch, bus, plugin=True):
    from unittest.mock import MagicMock
    from src.domains.runtime.routes import events as ev
    from src.domains.runtime.pipeline import event_pipeline as epl
    from src.domains.runtime import event_store as est
    from src.api import event_bus as ebus
    from src.api import deps as _deps
    from src.domains.mgmt.user import db as udb
    from src.domains.runtime.engine import service as svc

    monkeypatch.setattr(ev, "_load_event", lambda s: dict(_EVT))
    monkeypatch.setattr(_deps, "check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(udb, "get_meta_value", lambda k: "")
    monkeypatch.setattr(udb, "set_meta_value", lambda k, v: None)
    monkeypatch.setattr(epl, "is_plugin_mode", lambda: plugin)
    monkeypatch.setattr(est, "reset_event_terminal", MagicMock())
    monkeypatch.setattr(epl, "build_task_env", lambda **k: {})
    monkeypatch.setattr(epl, "get_agent_workdir", lambda *a, **k: "/tmp/w")
    monkeypatch.setattr(svc, "enqueue_task", MagicMock(return_value="t_new_4442"))
    monkeypatch.setattr(svc, "requeue_task", MagicMock())
    monkeypatch.setattr(svc, "_remote_runtime_ready", lambda rid: True)
    monkeypatch.setattr(ebus, "get_event_bus", lambda: bus)
    # 主 loop 引用默认清空（避免跨用例串味）；需要投递主 loop 的用例自行注入
    monkeypatch.setattr(ev, "_PLUGIN_MAIN_LOOP", None, raising=False)
    return ev, svc


def _fail_count(ev, reason):
    # tests/conftest.py 逐用例清 sys.modules → 本模块会被重复执行，模块级句柄可能因
    # 重复注册而落 None；_ensure_emit_fail_counter() 幂等复用 registry 在册实例。
    counter = getattr(ev, "pipeline_event_emit_fail_total", None) or ev._ensure_emit_fail_counter()
    assert counter is not None, "grape_pipeline_event_emit_fail_total 未注册，失败不可观测"
    return counter.labels(reason=reason)._value.get()


# ===== AC-1：无 running loop（AnyIO 线程池线程）→ 恰好 emit 一次、无失败告警 =====


def test_thread_without_loop_emits_exactly_once(setup_db, monkeypatch, caplog):
    import logging as _logging
    bus = _FakeBus()
    ev, svc = _common_patches(monkeypatch, bus)
    monkeypatch.setattr(ev, "_plugin_main_loop", lambda: None)  # 强制走本线程 asyncio.run
    _mk_task(setup_db, "t_run1", "running", runtime_id=0)

    out = {}

    def _run():
        out["res"] = ev.redispatch_event(9401, user={"username": "admin"})
        out["has_running_loop"] = True
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            out["has_running_loop"] = False

    caplog.set_level(_logging.WARNING, logger="devops-bot")
    th = threading.Thread(target=_run, name="AnyIO worker thread")
    th.start()
    th.join(timeout=30)

    assert not th.is_alive(), "重派线程必须结束（不允许挂在线程池上）"
    assert out["res"]["status"] == "redispatched"
    assert out["res"]["task_id"] == "t_run1"
    assert out["has_running_loop"] is False, "用例前提：该线程无 running loop（模拟 AnyIO 线程池）"
    assert len(bus.calls) == 1, f"pipeline/node/requeued 应恰好 emit 一次，实际 {len(bus.calls)}"
    em = bus.calls[0]
    assert em.type == "pipeline/node/requeued"
    assert em.seq == 9401 and em.repo_key == RK and em.issue_id == "5"
    assert em.payload.get("task_id") == "t_run1"
    assert not [r for r in caplog.records if _EMIT_WARN in r.getMessage()], \
        "无 loop 线程必须投递成功，不得出现 plugin event emit failed"


# ===== AC-2：有 running loop → create_task 路径同样只 emit 一次 =====


def test_running_loop_emits_exactly_once():
    from src.api.event_bus import EventDomain, GrapeEvent
    from src.domains.runtime.routes import events as ev

    bus = _FakeBus()

    async def _main():
        loop = asyncio.get_running_loop()
        ok = ev._emit_redispatch_plugin_event(
            bus, GrapeEvent(domain=EventDomain.PIPELINE, type="pipeline/node/requeued",
                            repo_key=RK, issue_id="5", agent_type="coding", seq=7),
            seq=7, task_id="t_x", repo_key=RK, issue_id="5", agent_type="coding")
        await asyncio.sleep(0)      # 让 create_task 派生的 emit 跑完
        await asyncio.sleep(0)
        return loop, ok

    loop, ok = asyncio.run(_main())

    assert ok is True
    assert len(bus.calls) == 1, f"有 loop 路径应恰好 emit 一次，实际 {len(bus.calls)}"
    assert bus.loops == [loop], "emit 必须在调用方 loop 上执行（不新建 loop）"


# ===== AC-3：无 running loop 但持有主 loop 引用 → 投递回主 loop，恰好一次 =====


def test_no_loop_thread_delivers_to_captured_main_loop(setup_db, monkeypatch):
    bus = _FakeBus()
    ev, _svc = _common_patches(monkeypatch, bus)
    _mk_task(setup_db, "t_run3", "running", runtime_id=0)

    main_loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _serve():
        asyncio.set_event_loop(main_loop)
        ready.set()
        main_loop.run_forever()

    srv = threading.Thread(target=_serve, name="main-loop", daemon=True)
    srv.start()
    ready.wait(timeout=10)
    monkeypatch.setattr(ev, "_PLUGIN_MAIN_LOOP", main_loop, raising=False)

    out = {}

    def _run():
        out["res"] = ev.redispatch_event(9401, user={"username": "admin"})
        # 等主 loop 把 emit 跑完（run_coroutine_threadsafe 是异步的）
        for _ in range(200):
            if bus.calls:
                break
            threading.Event().wait(0.01)

    th = threading.Thread(target=_run, name="AnyIO worker thread")
    th.start()
    th.join(timeout=30)
    main_loop.call_soon_threadsafe(main_loop.stop)
    srv.join(timeout=10)
    main_loop.close()

    assert not th.is_alive()
    assert out["res"]["task_id"] == "t_run3"
    assert len(bus.calls) == 1, f"主 loop 投递路径应恰好 emit 一次，实际 {len(bus.calls)}"
    assert bus.loops == [main_loop], "emit 必须落在主 loop（不得新建 loop）"


# ===== AC-4：emit 抛异常 → 五字段 WARNING + 指标 +1，回执语义不变 =====


def test_emit_exception_warns_with_fields_and_counts(setup_db, monkeypatch, caplog):
    import logging as _logging
    bus = _FakeBus(exc=RuntimeError("bus down"))
    ev, _svc = _common_patches(monkeypatch, bus)
    monkeypatch.setattr(ev, "_plugin_main_loop", lambda: None)
    _mk_task(setup_db, "t_run4", "running", runtime_id=0)
    before = _fail_count(ev, "emit_error")

    caplog.set_level(_logging.WARNING, logger="devops-bot")
    res = ev.redispatch_event(9401, user={"username": "admin"})

    assert res["status"] == "redispatched", "emit 失败不改重派成功回执语义"
    assert res["task_id"] == "t_run4"
    assert len(bus.calls) == 1, "失败路径同样只尝试 emit 一次（不重试）"
    warns = [r.getMessage() for r in caplog.records if _EMIT_WARN in r.getMessage()]
    assert len(warns) == 1, f"emit 失败必须留一条 WARNING，实际 {warns}"
    line = warns[0]
    for token in ("seq=9401", "task_id=t_run4", f"repo_key={RK}", "issue_id=5",
                  "agent_type=coding", "reason=emit_error", "bus down"):
        assert token in line, f"WARNING 缺字段 {token}: {line}"
    assert _fail_count(ev, "emit_error") - before == 1, "emit_error 计数应 +1"
    assert _fail_count(ev, "no_running_loop") == 0, "不得串到 no_running_loop 口径"


# ===== AC-5：loop 侧异步异常同样打点（create_task 路径不漏报）=====


def test_async_emit_failure_is_reaped(caplog):
    import logging as _logging
    from src.api.event_bus import EventDomain, GrapeEvent
    from src.domains.runtime.routes import events as ev

    bus = _FakeBus(exc=ValueError("listener blew up"))
    before = _fail_count(ev, "emit_error")

    async def _main():
        ev._emit_redispatch_plugin_event(
            bus, GrapeEvent(domain=EventDomain.PIPELINE, type="pipeline/node/requeued",
                            repo_key=RK, issue_id="5", agent_type="coding", seq=9),
            seq=9, task_id="t_async", repo_key=RK, issue_id="5", agent_type="coding")
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    caplog.set_level(_logging.WARNING, logger="devops-bot")
    asyncio.run(_main())

    warns = [r.getMessage() for r in caplog.records if _EMIT_WARN in r.getMessage()]
    assert warns, "create_task 路径的异常必须经 done 回调落 WARNING（不能只剩 never-retrieved）"
    line = warns[0]
    for token in ("seq=9", "task_id=t_async", "reason=emit_error", "listener blew up"):
        assert token in line, f"异步失败 WARNING 缺字段 {token}: {line}"
    assert _fail_count(ev, "emit_error") - before == 1


# ===== AC-6：主 loop 引用解析 + 源级守卫 =====


def test_capture_and_resolve_main_loop():
    from src.domains.runtime.routes import events as ev

    ev._PLUGIN_MAIN_LOOP = None

    async def _main():
        ev._capture_plugin_main_loop()
        return asyncio.get_running_loop()

    loop = asyncio.run(_main())
    assert ev._PLUGIN_MAIN_LOOP is loop, "异步端点应记下当前 loop"
    # loop 已随 asyncio.run 关闭 → 解析结果必须为 None（回退 asyncio.run，不复用死 loop）
    assert ev._plugin_main_loop() is None
    ev._PLUGIN_MAIN_LOOP = None


def test_events_route_has_no_get_event_loop():
    import ast
    import inspect
    from src.domains.runtime.routes import events as ev

    tree = ast.parse(inspect.getsource(ev))
    calls = [n.func.attr for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
    assert "get_event_loop" not in calls, \
        "Issue #4442：重派路径不得再依赖 asyncio.get_event_loop()（非主线程直接抛错；" \
        "注释里可以提及，代码里不行）"
    assert "get_running_loop" in calls, "应以 get_running_loop() 判定执行上下文"
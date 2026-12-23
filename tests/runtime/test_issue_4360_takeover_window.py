"""Issue #4360：allow_queue 接管 + F11 窗口治理验收用例。

使用 sqlite 内存库驱动真实 service.claim_by_tag（不 mock 认领主路径），
并直接覆盖 takeover_window 的窗口决策与 a2a_dispatch 的 hold 钩子。
"""
import datetime as _dt
import json
import sqlite3
import threading

import pytest

from src.domains.runtime.engine import service
from src.domains.runtime.engine import takeover_window as tw


def _now_iso(offset_seconds: int = 0) -> str:
    return (_dt.datetime.now(_dt.timezone.utc)
            + _dt.timedelta(seconds=offset_seconds)).isoformat()


SCHEMA = """
CREATE TABLE agent_tasks (
    id TEXT PRIMARY KEY,
    agent_session_id TEXT DEFAULT '',
    runtime_id INTEGER DEFAULT 0,
    event_seq INTEGER,
    issue_id TEXT DEFAULT '',
    repo_key TEXT DEFAULT '',
    agent_type TEXT DEFAULT '',
    skill TEXT DEFAULT '',
    skill_id INTEGER DEFAULT 0,
    prompt TEXT DEFAULT '',
    cwd TEXT DEFAULT '',
    runtime_session_id TEXT DEFAULT '',
    event_type TEXT DEFAULT '',
    account TEXT DEFAULT '',
    user_id TEXT DEFAULT 0,
    repo_gitcode_token TEXT DEFAULT 'tk',
    user_gitcode_token TEXT DEFAULT '',
    env_extra TEXT DEFAULT '{}',
    skill_files TEXT DEFAULT '{}',
    server_url TEXT DEFAULT '',
    issue_session_id TEXT DEFAULT '',
    project_info_files TEXT DEFAULT '{}',
    project_info_meta TEXT DEFAULT '{}',
    knowledge_files TEXT DEFAULT '{}',
    project_info_file_urls TEXT DEFAULT '',
    knowledge_file_urls TEXT DEFAULT '',
    attempts INTEGER DEFAULT 0,
    pool_agent_type TEXT DEFAULT '',
    affinity_runtime_id INTEGER DEFAULT 0,
    pool_tag TEXT DEFAULT '',
    pool_engine_ids TEXT DEFAULT '',
    pool_engine_uids TEXT DEFAULT '',
    pool_selector TEXT DEFAULT '',
    engine_uid TEXT DEFAULT '',
    engine_name_snapshot TEXT DEFAULT '',
    pool_engine_source TEXT DEFAULT '',
    engine_priorities TEXT DEFAULT '',
    status TEXT DEFAULT 'queued',
    stream_ended INTEGER DEFAULT 0,
    self_reported INTEGER DEFAULT 0,
    pending_since TEXT DEFAULT NULL,
    exit_code INTEGER,
    result_text TEXT DEFAULT '',
    errors TEXT DEFAULT '',
    stderr TEXT DEFAULT '',
    usage_json TEXT DEFAULT '{}',
    started_at TEXT,
    completed_at TEXT,
    created_at TEXT,
    trace_context TEXT DEFAULT ''
);
CREATE TABLE agent_runtimes (
    id INTEGER PRIMARY KEY,
    credential_id INTEGER DEFAULT 0,
    name TEXT,
    status TEXT DEFAULT 'online',
    healthy INTEGER DEFAULT 1,
    probe_status TEXT DEFAULT 'ok',
    installed INTEGER DEFAULT 1,
    worker_version TEXT DEFAULT '1.0',
    busy_slots INTEGER DEFAULT 0,
    max_concurrent INTEGER DEFAULT 4,
    host_name TEXT DEFAULT '',
    last_seen_at TEXT,
    role_tags TEXT DEFAULT '',
    provider TEXT DEFAULT '',
    runtime_type TEXT DEFAULT '',
    runtime_info TEXT DEFAULT ''
);
CREATE TABLE runtime_credentials (
    id INTEGER PRIMARY KEY,
    scope TEXT DEFAULT 'global',
    owner_id TEXT DEFAULT '',
    owner_name TEXT DEFAULT '',
    device_name TEXT DEFAULT '',
    status TEXT DEFAULT 'active'
);
CREATE TABLE engine_capabilities (
    runtime_id INTEGER,
    tag TEXT,
    max_concurrent INTEGER DEFAULT 4,
    enabled INTEGER DEFAULT 1
);
CREATE TABLE runtime_health_scores (
    runtime_id INTEGER PRIMARY KEY,
    health_score REAL DEFAULT 100,
    total_tasks INTEGER DEFAULT 0,
    failed_tasks INTEGER DEFAULT 0,
    completed_tasks INTEGER DEFAULT 0,
    consecutive_failures INTEGER DEFAULT 0,
    failure_rate REAL DEFAULT 0,
    last_status TEXT DEFAULT 'completed',
    window_days INTEGER DEFAULT 7,
    updated_at TEXT DEFAULT '',
    failed_tasks_effective INTEGER DEFAULT 0,
    last_failure_at TEXT DEFAULT ''
);
CREATE TABLE events (
    seq INTEGER PRIMARY KEY,
    repo_key TEXT DEFAULT '',
    issue_id TEXT DEFAULT '',
    event_type TEXT DEFAULT 'a2a_event',
    agent_type TEXT DEFAULT 'coding',
    status TEXT DEFAULT 'running',
    payload TEXT DEFAULT '{}',
    created_at TEXT
);
"""


@pytest.fixture
def memdb(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.commit()
    lock = threading.RLock()

    import src.kernel.session_manager as _sm
    monkeypatch.setattr(service, "db", conn)
    monkeypatch.setattr(service, "db_lock", lock)
    monkeypatch.setattr(_sm, "db", conn)
    monkeypatch.setattr(_sm, "db_lock", lock)
    # takeover_window 独立 db_pair：测试里绑定到同一内存库与锁。
    monkeypatch.setattr(tw, "db", conn)
    monkeypatch.setattr(tw, "db_lock", lock)

    import src.domains.runtime.engine.health_scorer as _hs
    monkeypatch.setattr(_hs, "_cache", {})
    monkeypatch.setattr(_hs, "is_healthy", lambda *a, **k: True)

    # current stage 由用例按需覆盖。
    monkeypatch.setattr(service, "_current_stage_for_claim",
                        lambda repo_key, issue_id: "coding")

    yield conn
    conn.close()


def _engine(conn, eid=1, *, tag="coding"):
    conn.execute(
        "INSERT INTO agent_runtimes (id, credential_id, name, status, healthy, installed, "
        "probe_status, worker_version, max_concurrent, last_seen_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (eid, 0, "opencode", "online", 1, 1, "ok", "1.0", 4, _now_iso()))
    conn.execute(
        "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) "
        "VALUES (?,?,?,1)", (eid, tag, 4))
    conn.commit()


def _placeholder(conn, tid="t_ph_4360", *, seq=101, created_at=None,
                 status="queued", agent_type="coding", repo_key="gitcode:o/r",
                 issue_id="#4360", pool="[1]"):
    conn.execute(
        "INSERT INTO agent_tasks (id, status, runtime_id, pool_tag, pool_agent_type, "
        "pool_engine_ids, agent_type, repo_key, issue_id, event_seq, event_type, "
        "created_at, agent_session_id, issue_session_id, repo_gitcode_token) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, status, 0, agent_type, agent_type, pool, agent_type, repo_key,
         issue_id, seq, tw.PLACEHOLDER_EVENT_TYPE,
         created_at or _now_iso(), "s-" + tid, "is-" + tid, "tk"))
    conn.commit()
    return tid


def _event(conn, seq=101, status="running"):
    conn.execute(
        "INSERT INTO events (seq, repo_key, issue_id, status, created_at) "
        "VALUES (?,?,?,?,?)", (seq, "gitcode:o/r", "#4360", status, _now_iso()))
    conn.commit()


def _status(conn, tid):
    return conn.execute("SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()[0]


def test_default_allow_queue_off(monkeypatch):
    monkeypatch.delenv(tw.ALLOW_QUEUE_ENV, raising=False)
    assert tw.allow_queue_enabled() is False
    assert tw.allow_queue_enabled(None) is False
    assert tw.allow_queue_enabled(True) is True
    # 阈值默认 60s，且低于下限被夹到 10s
    assert tw.hold_window_seconds() == 60
    assert tw.hold_window_seconds(1) == tw.HOLD_WINDOW_MIN_SECONDS


def test_placeholder_hidden_by_default(memdb):
    _engine(memdb)
    tid = _placeholder(memdb)
    assert service.claim_by_tag("coding", 1) is None
    assert _status(memdb, tid) == "queued"


def test_allow_queue_claims_current_stage_placeholder(memdb):
    _engine(memdb)
    tid = _placeholder(memdb)
    claimed = service.claim_by_tag("coding", 1, allow_queue=True)
    assert claimed and claimed["id"] == tid
    assert _status(memdb, tid) == "running"


def test_single_channel_only_one_claim(memdb):
    _engine(memdb, 1)
    _engine(memdb, 2)
    tid = _placeholder(memdb, pool="[1,2]")
    first = service.claim_by_tag("coding", 1, allow_queue=True)
    second = service.claim_by_tag("coding", 2, allow_queue=True)
    assert first and first["id"] == tid
    assert second is None
    assert _status(memdb, tid) == "running"


def test_stage_advanced_blocks_claim(memdb, monkeypatch):
    _engine(memdb)
    tid = _placeholder(memdb)
    monkeypatch.setattr(service, "_current_stage_for_claim",
                        lambda repo_key, issue_id: "qa")
    assert service.claim_by_tag("coding", 1, allow_queue=True) is None
    assert _status(memdb, tid) == "queued"


def test_expired_placeholder_not_claimed(memdb):
    _engine(memdb)
    tid = _placeholder(memdb, created_at=_now_iso(-3600))
    assert service.claim_by_tag("coding", 1, allow_queue=True) is None
    assert _status(memdb, tid) == "cancelled"


def test_pre_dispatch_plan_needs_hold_and_window(memdb):
    _event(memdb, 101, "running")
    plan = tw.pre_dispatch_plan(
        "gitcode:o/r", 101, "#4360", "coding", [1], [1], allow_queue=True)
    assert plan["action"] == "needs_hold"
    assert plan["runtime_id"] == 1
    assert plan["window_seconds"] >= tw.HOLD_WINDOW_MIN_SECONDS
    assert plan["active_key"].startswith("tkwin:")


def test_pre_dispatch_plan_already_held_and_running(memdb):
    _event(memdb, 101, "running")
    tid = _placeholder(memdb, created_at=_now_iso(-1))
    plan = tw.pre_dispatch_plan(
        "gitcode:o/r", 101, "#4360", "coding", [1], [1], allow_queue=True)
    assert plan["action"] == "already_held"
    assert plan["placeholder_task_id"] == tid

    memdb.execute("UPDATE agent_tasks SET status='running' WHERE id=?", (tid,))
    memdb.commit()
    running = tw.pre_dispatch_plan(
        "gitcode:o/r", 101, "#4360", "coding", [1], [1], allow_queue=True)
    assert running["action"] == tw.HOLD_RUNNING_REASON
    assert "hold" in running["guidance"].lower()


def test_expired_hold_proceeds_and_does_not_recreate(memdb):
    _event(memdb, 101, "running")
    tid = _placeholder(memdb, created_at=_now_iso(-3600))
    plan = tw.pre_dispatch_plan(
        "gitcode:o/r", 101, "#4360", "coding", [1], [1], allow_queue=True)
    assert plan["action"] == "proceed"
    assert plan["reason"] == tw.WINDOW_PASSED_REASON
    assert _status(memdb, tid) == "cancelled"
    # 再次派发不会为同事件新建第二个 placeholder（避免窗口无限续期）。
    again = tw.pre_dispatch_plan(
        "gitcode:o/r", 101, "#4360", "coding", [1], [1], allow_queue=True)
    assert again["action"] == "proceed"
    rows = memdb.execute(
        "SELECT COUNT(*) FROM agent_tasks WHERE event_seq=101 AND event_type=?",
        (tw.PLACEHOLDER_EVENT_TYPE,)).fetchone()[0]
    assert rows == 1


def test_window_passed_on_terminal_event(memdb):
    _event(memdb, 101, "completed")
    plan = tw.pre_dispatch_plan(
        "gitcode:o/r", 101, "#4360", "coding", [1], [1], allow_queue=True)
    assert plan["action"] == tw.WINDOW_PASSED_REASON
    assert plan["reason"] == tw.WINDOW_PASSED_REASON


def test_pre_dispatch_plan_no_local_binding(memdb):
    _event(memdb, 101, "running")
    plan = tw.pre_dispatch_plan(
        "gitcode:o/r", 101, "#4360", "coding", [99], [1], allow_queue=True)
    assert plan["action"] == "proceed"
    assert plan["reason"] == "no_local_binding"


def test_run_a2a_dispatch_hold_creates_placeholder(memdb, monkeypatch):
    from src.domains.runtime import a2a_dispatch as ad
    import src.api.session_store as _ss
    import src.domains.mgmt.pipeline_config as _pc
    import src.domains.runtime.engine.local_claimer as _lc
    import src.domains.runtime.pipeline.event_pipeline as _ep

    _event(memdb, 202, "running")
    monkeypatch.setattr(_ss, "get_issue_scene", lambda *a, **k: ("default", 0))
    monkeypatch.setattr(_pc, "get_node_by_tag",
                        lambda *a, **k: {"id": "coding", "engine_runtime_ids": [1]})
    monkeypatch.setattr(_lc, "_local_direct_engine_ids", lambda: [1])
    created = {}

    def _fake_enqueue(*args, **kwargs):
        created.update(kwargs)
        return "t_ph_fake"

    monkeypatch.setattr(_ep, "_enqueue_pipeline_task", _fake_enqueue)

    result = ad._maybe_pre_dispatch_hold(
        "gitcode:o/r", 202, "coding", {"type": "a2a_event"}, "4360",
        "coding-cli-1", 0, "", "opencode", True)
    assert result and result["status"] == "held"
    assert result["placeholder_task_id"] == "t_ph_fake"
    assert result["window_seconds"] >= tw.HOLD_WINDOW_MIN_SECONDS
    assert created.get("takeover_placeholder") is True
    assert json.loads(created.get("placeholder_engine_ids")) == [1]


def test_terminal_events_align_with_replay_blocking(monkeypatch):
    from src.api.pipeline_constants import REPLAY_BLOCKING_EVENT_STATUSES

    assert tw.TERMINAL_EVENT_STATUSES == REPLAY_BLOCKING_EVENT_STATUSES
    assert "failed" not in tw.TERMINAL_EVENT_STATUSES
    assert "timeout" not in tw.TERMINAL_EVENT_STATUSES


def test_failed_event_keeps_retry_semantics(memdb):
    _event(memdb, 301, "failed")
    plan = tw.pre_dispatch_plan(
        "gitcode:o/r", 301, "#4360", "coding", [1], [1], allow_queue=True)
    assert plan["action"] == "needs_hold"


def test_stage_unknown_fails_closed(memdb, monkeypatch):
    _engine(memdb)
    tid = _placeholder(memdb)
    monkeypatch.setattr(service, "_current_stage_for_claim",
                        lambda repo_key, issue_id: "")
    assert service.claim_by_tag("coding", 1, allow_queue=True) is None
    assert _status(memdb, tid) == "queued"


def test_expired_cas_lost_to_claim_returns_hold_running(memdb, monkeypatch):
    _event(memdb, 101, "running")
    tid = _placeholder(memdb, created_at=_now_iso(-3600))

    def _claim_wins(task_id, reason=tw.WINDOW_PASSED_REASON):
        memdb.execute("UPDATE agent_tasks SET status='running' WHERE id=?", (task_id,))
        memdb.commit()
        return False

    monkeypatch.setattr(tw, "mark_placeholder_cancelled", _claim_wins)
    plan = tw.pre_dispatch_plan(
        "gitcode:o/r", 101, "#4360", "coding", [1], [1], allow_queue=True)
    assert plan["action"] == tw.HOLD_RUNNING_REASON
    assert plan["placeholder_task_id"] == tid


def test_expired_cas_lost_to_concurrent_cleanup_proceeds(memdb, monkeypatch):
    _event(memdb, 102, "running")
    tid = _placeholder(memdb, tid="t_ph_102", seq=102, created_at=_now_iso(-3600))

    def _other_cleanup_wins(task_id, reason=tw.WINDOW_PASSED_REASON):
        memdb.execute("UPDATE agent_tasks SET status='cancelled' WHERE id=?", (task_id,))
        memdb.commit()
        return False

    monkeypatch.setattr(tw, "mark_placeholder_cancelled", _other_cleanup_wins)
    plan = tw.pre_dispatch_plan(
        "gitcode:o/r", 102, "#4360", "coding", [1], [1], allow_queue=True)
    assert plan["action"] == "proceed"
    assert plan["reason"] == tw.WINDOW_PASSED_REASON
    assert _status(memdb, tid) == "cancelled"


def test_newer_placeholder_blocked_after_first_completed(memdb):
    _engine(memdb)
    _placeholder(memdb, tid="t_ph_old", seq=103, status="completed",
                 created_at=_now_iso(-120))
    tid_new = _placeholder(memdb, tid="t_ph_new", seq=103, status="queued",
                           created_at=_now_iso(-10))
    assert service.claim_by_tag("coding", 1, allow_queue=True) is None
    assert _status(memdb, tid_new) == "queued"


def test_claimer_allow_queue_reads_env(monkeypatch):
    from src.domains.runtime.engine import local_claimer as _lc

    monkeypatch.delenv(tw.ALLOW_QUEUE_ENV, raising=False)
    assert _lc._claimer_allow_queue() is False
    monkeypatch.setenv(tw.ALLOW_QUEUE_ENV, "1")
    assert _lc._claimer_allow_queue() is True
    monkeypatch.setenv(tw.ALLOW_QUEUE_ENV, "0")
    assert _lc._claimer_allow_queue() is False


def test_placeholder_enqueue_is_idempotent(memdb, monkeypatch):
    import src.domains.runtime.storage as _storage

    monkeypatch.setattr(_storage, "get_storage", lambda: None)
    monkeypatch.setattr(service, "_collect_server_env", lambda *a, **k: {})
    monkeypatch.setattr(service, "issue_and_inject_session_token", lambda *a, **k: "")
    monkeypatch.setattr(service, "_runtime_timeout_env_kv", lambda: {})
    monkeypatch.setattr(service, "acquire_repo_dispatch_lease", lambda repo: ("", 0.0))
    from src.domains.runtime.engine.session_tmpdir import inject_session_tmpdir_env
    monkeypatch.setattr("src.domains.runtime.engine.session_tmpdir.inject_session_tmpdir_env",
                        lambda *a, **k: None)
    kwargs = dict(
        agent_session_id="sess-4360", runtime_id=0, prompt="p", cwd=".",
        event_seq=105, issue_id="#4360", repo_key="gitcode:o/r", agent_type="coding",
        event_type=tw.PLACEHOLDER_EVENT_TYPE, pool_tag="coding",
        pool_agent_type="coding", pool_engine_ids="[1]",
        pool_engine_source=tw.TAKEOVER_PLACEHOLDER_POOL_SOURCE,
        project_info_files={}, knowledge_files={},
    )
    first = service.enqueue_task(**kwargs)
    second = service.enqueue_task(**kwargs)
    assert first == second
    rows = memdb.execute(
        "SELECT COUNT(*) FROM agent_tasks WHERE event_seq=105 AND event_type=?",
        (tw.PLACEHOLDER_EVENT_TYPE,)).fetchone()[0]
    assert rows == 1
    assert memdb.execute(
        "SELECT pool_engine_source FROM agent_tasks WHERE id=?", (first,)).fetchone()[0] \
        == tw.TAKEOVER_PLACEHOLDER_POOL_SOURCE


def test_request_allow_queue_tristate(monkeypatch):
    """P1：显式 false 必须覆盖 env=1；未传才交给环境变量。"""
    monkeypatch.setenv(tw.ALLOW_QUEUE_ENV, "1")
    assert tw.request_allow_queue(None, {}) is None
    assert tw.allow_queue_enabled(tw.request_allow_queue(None, {})) is True
    assert tw.request_allow_queue(False, {"allow_queue": True}) is False
    assert tw.allow_queue_enabled(
        tw.request_allow_queue(False, {"allow_queue": True})) is False
    assert tw.request_allow_queue(None, {"allow_queue": False}) is False
    assert tw.request_allow_queue(True, {}) is True


def test_force_and_reissue_skip_hold(memdb, monkeypatch):
    """P2：人工处置 force/reissue 直接跳过 hold（终态/运行中都不拦）。"""
    from src.domains.runtime import a2a_dispatch as ad
    import src.api.session_store as _ss
    import src.domains.mgmt.pipeline_config as _pc
    import src.domains.runtime.engine.local_claimer as _lc

    _event(memdb, 204, "completed")
    _placeholder(memdb, tid="t_ph_running_204", seq=204, status="running")
    monkeypatch.setattr(_ss, "get_issue_scene", lambda *a, **k: ("default", 0))
    monkeypatch.setattr(_pc, "get_node_by_tag",
                        lambda *a, **k: {"id": "coding", "engine_runtime_ids": [1]})
    monkeypatch.setattr(_lc, "_local_direct_engine_ids", lambda: [1])

    assert ad._maybe_pre_dispatch_hold(
        "gitcode:o/r", 204, "coding", {"type": "a2a_event"}, "4360",
        "coding-cli-1", 0, "", "opencode", True, force=True) is None
    assert ad._maybe_pre_dispatch_hold(
        "gitcode:o/r", 204, "coding", {"type": "a2a_event"}, "4360",
        "coding-cli-1", 0, "", "opencode", True, reissue=True) is None
    # 非 force 仍按终态短路（证明 force 是唯一放行来源）。
    blocked = ad._maybe_pre_dispatch_hold(
        "gitcode:o/r", 204, "coding", {"type": "a2a_event"}, "4360",
        "coding-cli-1", 0, "", "opencode", True)
    assert blocked and blocked["skipped"] == tw.WINDOW_PASSED_REASON


def test_expired_earliest_keeps_later_window_placeholder(memdb):
    """P3：过期最早清理后不得直接 proceed，需对剩余窗口内 queued 返回 already_held。"""
    _event(memdb, 104, "running")
    old = _placeholder(memdb, tid="t_ph_expired", seq=104, created_at=_now_iso(-3600))
    fresh = _placeholder(memdb, tid="t_ph_fresh", seq=104, created_at=_now_iso(-5))
    plan = tw.pre_dispatch_plan(
        "gitcode:o/r", 104, "#4360", "coding", [1], [1], allow_queue=True)
    assert plan["action"] == "already_held"
    assert plan["placeholder_task_id"] == fresh
    assert _status(memdb, old) == "cancelled"
    assert _status(memdb, fresh) == "queued"
    # 单一通道：过期占位被清理后，窗口内剩余占位可被 claimer 认领。
    _engine(memdb)
    claimed = service.claim_by_tag("coding", 1, allow_queue=True)
    assert claimed and claimed["id"] == fresh


def test_all_expired_placeholders_cleaned_then_proceed(memdb):
    """P3：全部过期 → 全部清理后放行，不残留可被认领的占位。"""
    _event(memdb, 106, "running")
    a = _placeholder(memdb, tid="t_ph_old_a", seq=106, created_at=_now_iso(-7200))
    b = _placeholder(memdb, tid="t_ph_old_b", seq=106, created_at=_now_iso(-3600))
    plan = tw.pre_dispatch_plan(
        "gitcode:o/r", 106, "#4360", "coding", [1], [1], allow_queue=True)
    assert plan["action"] == "proceed"
    assert plan["reason"] == tw.WINDOW_PASSED_REASON
    assert _status(memdb, a) == "cancelled"
    assert _status(memdb, b) == "cancelled"


def test_takeover_placeholder_forwards_pool_engine_source():
    """P4/S1：event_pipeline 必须把独立 takeover 来源落库（不止是赋值）。"""
    import inspect
    from src.domains.runtime.pipeline import event_pipeline as _ep

    src = inspect.getsource(_ep._enqueue_pipeline_task)
    assert "TAKEOVER_PLACEHOLDER_POOL_SOURCE" in src
    assert "pool_engine_source=pool_engine_source" in src


def test_placeholder_select_and_dedupe_single_source():
    """S3：占位 SELECT 列与去重状态不重复硬编码（常量单源）。"""
    import inspect
    from src.domains.runtime.engine import service as _svc

    assert "PLACEHOLDER_SELECT_SQL" in inspect.getsource(tw.find_placeholders)
    assert "PLACEHOLDER_SELECT_SQL" in inspect.getsource(_svc._takeover_placeholder_row)
    enqueue_src = inspect.getsource(_svc.enqueue_task)
    assert "PLACEHOLDER_OCCUPYING_STATUSES" in enqueue_src
    assert "'queued','dispatched','running','pending_self_report'" not in enqueue_src


def test_stage_cache_bounded(monkeypatch):
    """S4：长跑进程 _STAGE_CACHE 必须有上限，不能按 key 单调增长。"""
    import src.api.session_store as _ss

    monkeypatch.setattr(service, "_STAGE_CACHE", {})
    monkeypatch.setattr(service, "_STAGE_CACHE_MAX_ENTRIES", 8)
    monkeypatch.setattr(_ss, "get_issue_stage",
                        lambda repo_key, issue_id: {"stage": "coding"})
    for i in range(50):
        assert service._current_stage_for_claim("gitcode:o/r", f"#{i}") == "coding"
    assert len(service._STAGE_CACHE) <= 8


def test_run_a2a_dispatch_window_passed(memdb, monkeypatch):
    from src.domains.runtime import a2a_dispatch as ad
    import src.api.session_store as _ss
    import src.domains.mgmt.pipeline_config as _pc
    import src.domains.runtime.engine.local_claimer as _lc

    _event(memdb, 203, "completed")
    monkeypatch.setattr(_ss, "get_issue_scene", lambda *a, **k: ("default", 0))
    monkeypatch.setattr(_pc, "get_node_by_tag",
                        lambda *a, **k: {"id": "coding", "engine_runtime_ids": [1]})
    monkeypatch.setattr(_lc, "_local_direct_engine_ids", lambda: [1])
    result = ad._maybe_pre_dispatch_hold(
        "gitcode:o/r", 203, "coding", {"type": "a2a_event"}, "4360",
        "coding-cli-1", 0, "", "opencode", True)
    assert result and result["status"] == "skipped"
    assert result["skipped"] == tw.WINDOW_PASSED_REASON
    assert result["retriable"] is False

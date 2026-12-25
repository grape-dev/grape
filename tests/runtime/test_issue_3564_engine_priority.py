import datetime as _dt
import json
import sqlite3
import threading

import pytest

from src.domains.runtime.engine import service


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
    trace_context TEXT DEFAULT '',
    serial_wait_since TEXT DEFAULT NULL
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
"""


@pytest.fixture
def memdb(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.commit()

    import src.kernel.session_manager as _sm
    monkeypatch.setattr(service, "db", conn)
    monkeypatch.setattr(service, "db_lock", threading.RLock())
    monkeypatch.setattr(_sm, "db", conn)
    monkeypatch.setattr(_sm, "db_lock", threading.RLock())

    import src.domains.runtime.engine.health_scorer as _hs
    monkeypatch.setattr(_hs, "_cache", {})
    monkeypatch.setattr(_hs, "is_healthy", lambda *a, **k: True)

    yield conn
    conn.close()


def _engine(conn, eid, *, tag="vod", scope="global", owner_id="", owner_name="",
            status="online", healthy=1, installed=1, credential_id=0,
            last_seen=None, max_concurrent=4, probe_status="ok",
            worker_version="1.0", name="opencode"):
    cred_id = credential_id
    if cred_id:
        conn.execute(
            "INSERT INTO runtime_credentials (id, scope, owner_id, owner_name, device_name) "
            "VALUES (?,?,?,?,?)", (cred_id, scope, owner_id, owner_name, "dev"))
    else:
        pass
    conn.execute(
        "INSERT INTO agent_runtimes (id, credential_id, name, status, healthy, installed, "
        "probe_status, worker_version, max_concurrent, last_seen_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (eid, cred_id, name, status, healthy, installed, probe_status,
         worker_version, max_concurrent, last_seen if last_seen is not None else _now_iso()))
    conn.execute(
        "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) "
        "VALUES (?,?,?,1)", (eid, tag, max_concurrent))
    conn.commit()


def _task(conn, tid, *, tag="vod", prio=None, pool=None, created_at=None,
          status="queued", runtime_id=0, issue_session_id=None, repo_key="gitcode:o/r"):
    conn.execute(
        "INSERT INTO agent_tasks (id, status, runtime_id, pool_tag, pool_engine_ids, "
        "engine_priorities, agent_session_id, issue_session_id, created_at, agent_type, "
        "repo_key, repo_gitcode_token) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, status, runtime_id, tag, pool if pool is not None else "[1,2]",
         json.dumps(prio) if prio else "",
         "s-" + tid, issue_session_id if issue_session_id is not None else "is-" + tid,
         created_at or _now_iso(), tag, repo_key, "tk"))
    conn.commit()
    return tid


def _task_status(conn, tid):
    return conn.execute("SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()[0]


def _high_idle(conn, **kw):
    kw.setdefault("tag", "vod")
    _engine(conn, 1, **kw)


def _low(conn, **kw):
    _engine(conn, 2, tag="vod", **kw)


def test_high_priority_idle_low_is_skipped(memdb, caplog):
    _high_idle(memdb)
    _low(memdb)
    tid = _task(memdb, "t-prio-skip", prio={"1": 1, "2": 9})
    caplog.set_level("INFO")
    assert service.claim_by_tag("vod", 2) is None
    assert _task_status(memdb, tid) == "queued"
    assert "claim guard [priority]" in caplog.text
    assert "engine 1(p=1)" in caplog.text
    claimed = service.claim_by_tag("vod", 1)
    assert claimed and claimed["id"] == tid and claimed["status"] == "running"


def test_high_priority_full_low_claims(memdb):
    _high_idle(memdb, max_concurrent=1)
    _low(memdb)
    memdb.execute(
        "INSERT INTO agent_tasks (id, status, runtime_id, pool_tag, agent_session_id, "
        "issue_session_id, created_at, agent_type) VALUES "
        "('t-running', 'running', 1, 'vod', 's-run', 'is-run', ?, 'vod')",
        (_now_iso(),))
    memdb.commit()
    tid = _task(memdb, "t-prio-full", prio={"1": 1, "2": 9})
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid


def test_high_priority_offline_low_claims(memdb):
    _high_idle(memdb, credential_id=13, status="offline")
    _low(memdb)
    tid = _task(memdb, "t-prio-offline", prio={"1": 1, "2": 9})
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid


def test_high_priority_stale_heartbeat_low_claims(memdb):
    _high_idle(memdb, credential_id=11, last_seen=_now_iso(-600))
    _low(memdb)
    tid = _task(memdb, "t-prio-stale", prio={"1": 1, "2": 9})
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid


def test_high_priority_missing_tag_low_claims(memdb):
    _high_idle(memdb, tag="qa")
    _low(memdb)
    tid = _task(memdb, "t-prio-tag", prio={"1": 1, "2": 9})
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid


def test_high_priority_scope_mismatch_low_claims(memdb):
    _high_idle(memdb, credential_id=12, scope="repo", owner_id="other/repo")
    _low(memdb)
    tid = _task(memdb, "t-prio-scope", prio={"1": 1, "2": 9}, repo_key="gitcode:o/r")
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid


def test_unconfigured_priorities_legacy_behavior(memdb, caplog):
    _high_idle(memdb)
    _low(memdb)
    tid = _task(memdb, "t-prio-unset", prio=None)
    caplog.set_level("INFO")
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid and claimed["status"] == "running"
    assert "claim guard [priority]" not in caplog.text


def test_unconfigured_engine_treated_as_lowest(memdb):
    _high_idle(memdb)
    _low(memdb)
    tid = _task(memdb, "t-prio-only-high", prio={"1": 1})
    assert service.claim_by_tag("vod", 2) is None
    assert _task_status(memdb, tid) == "queued"
    claimed = service.claim_by_tag("vod", 1)
    assert claimed and claimed["id"] == tid


def test_queued_timeout_bypasses_priority(memdb, caplog):
    _high_idle(memdb)
    _low(memdb)
    tid = _task(memdb, "t-prio-timeout", prio={"1": 1, "2": 9},
                created_at=_now_iso(-300))
    caplog.set_level("INFO")
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid
    assert "bypass" in caplog.text and "ignore priority" in caplog.text


def test_equal_priority_does_not_skip(memdb):
    _high_idle(memdb)
    _low(memdb)
    tid = _task(memdb, "t-prio-equal", prio={"1": 1, "2": 1})
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid


def test_highest_priority_engine_claims(memdb):
    _high_idle(memdb)
    _low(memdb)
    tid = _task(memdb, "t-prio-high", prio={"1": 1, "2": 9})
    claimed = service.claim_by_tag("vod", 1)
    assert claimed and claimed["id"] == tid


def test_scene_binding_parses_engine_priorities(monkeypatch):
    import src.domains.mgmt.pipeline_config as pc
    cfg = {"name": "s", "nodes": [
        {"id": "coding", "engine_runtime_ids": [11, 12],
         "engine_priorities": {"11": 1, "12": "9", "99": 2, "12x": 3, "11bad": 1}},
    ]}
    monkeypatch.setattr(pc, "get_pipeline_config", lambda *a, **k: cfg)
    b = pc.get_scene_engine_binding("s1", "coding", repo_key="gitcode:o/r")
    assert b["status"] == "bound"
    assert b["engine_ids"] == [11, 12]
    assert b["engine_priorities"] == {"11": 1, "12": 9}


def test_scene_binding_without_priorities_is_empty(monkeypatch):
    import src.domains.mgmt.pipeline_config as pc
    cfg = {"name": "s", "nodes": [{"id": "coding", "engine_runtime_ids": [11]}]}
    monkeypatch.setattr(pc, "get_pipeline_config", lambda *a, **k: cfg)
    b = pc.get_scene_engine_binding("s1", "coding", repo_key="gitcode:o/r")
    assert b["engine_priorities"] == {}


def test_scene_pool_priorities_json(monkeypatch):
    import src.domains.mgmt.pipeline_config as pc
    import src.domains.runtime.engine.engine_select as es
    monkeypatch.setattr(pc, "get_scene_engine_binding", lambda *a, **k: {
        "status": "bound", "engine_ids": [11, 12],
        "engine_priorities": {"12": 9, "11": 1}})
    got = es.get_scene_engine_priorities("s1", "coding", repo_key="gitcode:o/r")
    assert json.loads(got) == {"11": 1, "12": 9}
    monkeypatch.setattr(pc, "get_scene_engine_binding", lambda *a, **k: {
        "status": "bound", "engine_ids": [11], "engine_priorities": {}})
    assert es.get_scene_engine_priorities("s1", "coding", repo_key="gitcode:o/r") == ""


def test_task_columns_include_engine_priorities():
    assert "engine_priorities" in service._TASK_COLUMNS_LIST



def test_high_priority_low_health_score_low_claims(memdb, monkeypatch):
    import src.domains.runtime.engine.health_scorer as _hs
    _high_idle(memdb)
    _low(memdb)
    monkeypatch.setattr(_hs, "is_healthy", lambda eid, *a, **k: int(eid) != 1)
    tid = _task(memdb, "t-prio-lowhealth", prio={"1": 1, "2": 9})
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid


def test_high_priority_health_check_error_low_claims(memdb, monkeypatch):
    import src.domains.runtime.engine.health_scorer as _hs

    def _boom(eid, *a, **k):
        if int(eid) == 1:
            raise RuntimeError("scorer down")
        return True

    _high_idle(memdb)
    _low(memdb)
    monkeypatch.setattr(_hs, "is_healthy", _boom)
    tid = _task(memdb, "t-prio-healtherr", prio={"1": 1, "2": 9})
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid


def test_high_priority_outside_pool_does_not_suppress(memdb):
    _high_idle(memdb)
    _low(memdb)
    tid = _task(memdb, "t-prio-outpool", prio={"1": 1, "2": 9}, pool="[2]")
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid


def test_high_priority_inside_pool_still_suppresses(memdb):
    _high_idle(memdb)
    _low(memdb)
    tid = _task(memdb, "t-prio-inpool", prio={"1": 1, "2": 9}, pool="[1,2]")
    assert service.claim_by_tag("vod", 2) is None
    assert _task_status(memdb, tid) == "queued"
    claimed = service.claim_by_tag("vod", 1)
    assert claimed and claimed["id"] == tid


def test_empty_pool_keeps_legacy_priority_semantics(memdb):
    _high_idle(memdb)
    _low(memdb)
    tid = _task(memdb, "t-prio-emptypool", prio={"1": 1, "2": 9}, pool="")
    assert service.claim_by_tag("vod", 2) is None
    assert _task_status(memdb, tid) == "queued"


def test_enqueue_task_writes_engine_priorities_column():
    import inspect
    import re as _re

    src = inspect.getsource(service.enqueue_task)
    assert _re.search(r"[\"']engine_priorities[\"']\s*:", src), \
        "enqueue_task 行构造缺 engine_priorities 列值"
    assert "_TASK_COLUMNS_LIST" in src or "_insert_cols" in src, \
        "enqueue_task INSERT 必须由列清单驱动"


def test_normalize_engine_priorities_single_source_of_truth():
    import src.domains.mgmt.pipeline_config as pc
    assert pc.normalize_engine_priorities(
        {"11": 1, "12": 0, "13": 10, "99": 2, "12x": 3}, allowed_ids={11, 12}) == {"11": 1}
    assert pc.normalize_engine_priorities(None) == {}
    assert pc.normalize_engine_priorities("bad") == {}
    with pytest.raises(ValueError):
        pc.normalize_engine_priorities("bad", strict=True)
    with pytest.raises(ValueError):
        pc.normalize_engine_priorities({"11": 0}, strict=True)
    with pytest.raises(ValueError):
        pc.normalize_engine_priorities({"99": 1}, allowed_ids={11}, strict=True)
    assert pc.ENGINE_PRIORITY_MIN == 1 and pc.ENGINE_PRIORITY_MAX == 9
    assert pc.ENGINE_PRIORITY_DEFAULT == 9


def test_normalize_task_priority_map_uses_shared_helper():
    assert service._normalize_task_priority_map('{"1": 1, "2": 9}') == {1: 1, 2: 9}
    assert service._normalize_task_priority_map({"1": 1, "2": 0, "x": 5}) == {1: 1}
    assert service._normalize_task_priority_map("not-json") == {}
    assert service._normalize_task_priority_map("") == {}
    assert service._normalize_task_priority_map(None) == {}


def test_get_scene_engine_priorities_signature_no_issue_creator():
    import inspect
    import src.domains.runtime.engine.engine_select as es
    params = list(inspect.signature(es.get_scene_engine_priorities).parameters)
    assert "issue_creator" not in params
    assert params[:4] == ["scene_id", "agent_type", "repo_key", "user_id"]



def test_high_priority_pending_ghost_low_claims(memdb):
    _high_idle(memdb, credential_id=13, probe_status="pending", worker_version="")
    _low(memdb)
    tid = _task(memdb, "t-prio-ghost", prio={"1": 1, "2": 9})
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid


def test_high_priority_spawn_failed_low_claims(memdb):
    _high_idle(memdb, credential_id=13, probe_status="spawn_failed", worker_version="1.0")
    _low(memdb)
    tid = _task(memdb, "t-prio-spawnfail", prio={"1": 1, "2": 9})
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid


def test_high_priority_local_uninstalled_low_claims(memdb):
    _high_idle(memdb, installed=0)
    _low(memdb)
    tid = _task(memdb, "t-prio-local-uninst", prio={"1": 1, "2": 9})
    claimed = service.claim_by_tag("vod", 2)
    assert claimed and claimed["id"] == tid


def test_high_priority_verified_remote_still_suppresses(memdb):
    _high_idle(memdb, credential_id=13, probe_status="ok", worker_version="1.4")
    _low(memdb)
    tid = _task(memdb, "t-prio-remote-ok", prio={"1": 1, "2": 9})
    assert service.claim_by_tag("vod", 2) is None
    assert _task_status(memdb, tid) == "queued"
    claimed = service.claim_by_tag("vod", 1)
    assert claimed and claimed["id"] == tid


def test_high_priority_stale_cached_health_low_claims(memdb, monkeypatch):
    import src.domains.runtime.engine.health_scorer as _hs

    def _stale_cache(eid, *a, **k):
        if int(eid) != 1:
            return True
        return bool(k.get("force_refresh"))

    _high_idle(memdb)
    _low(memdb)
    monkeypatch.setattr(_hs, "is_healthy", _stale_cache)
    tid = _task(memdb, "t-prio-stalecache", prio={"1": 1, "2": 9})
    assert service.claim_by_tag("vod", 2) is None
    assert _task_status(memdb, tid) == "queued"
    claimed = service.claim_by_tag("vod", 1)
    assert claimed and claimed["id"] == tid


def test_priority_gate_health_call_uses_force_refresh(monkeypatch):
    import inspect
    import re as _re
    src = inspect.getsource(service._engine_claimable_now)
    assert _re.search(r"\w*healthy\w*\(\s*engine_id\s*,\s*force_refresh\s*=\s*True\s*\)", src), \
        "_engine_claimable_now 健康分调用必须 is_healthy(engine_id, force_refresh=True)"


def test_priority_gate_calls_has_verified_executor():
    import inspect
    src = inspect.getsource(service._engine_claimable_now)
    assert "_has_verified_executor(" in src, \
        "_engine_claimable_now 缺幽灵执行器闸（须与 claim_by_tag 同口径）"


def test_priority_default_constant_single_source():
    import src.domains.mgmt.pipeline_config as pc
    assert service.ENGINE_PRIORITY_DEFAULT == pc.ENGINE_PRIORITY_DEFAULT == 9
    import inspect
    gate_src = inspect.getsource(service._claim_priority_gate)
    assert "from src.domains.mgmt.pipeline_config import ENGINE_PRIORITY_DEFAULT" not in gate_src, \
        "_claim_priority_gate 不得函数内重复 import 常量"


def test_toggle_agent_disable_clears_engine_priorities():
    from pathlib import Path
    import re as _re
    vue = Path(__file__).resolve().parents[2] / (
        "src/api/frontend/app/src/views/DashboardView.vue")
    src = vue.read_text(encoding="utf-8")
    m = _re.search(r"function toggleAgent\(agentType\) \{.*?\n\}", src, _re.S)
    assert m, "toggleAgent not found in DashboardView.vue"
    body = m.group(0)
    assert "node.engine_runtime_ids = []" in body
    assert "node.engine_priorities = {}" in body, \
        "toggleAgent 禁用分支必须同清 engine_priorities（孤儿优先级防 400）"


def test_confirm_engine_pick_uid_mode_clears_priorities():
    from pathlib import Path
    import re as _re
    vue = Path(__file__).resolve().parents[2] / (
        "src/api/frontend/app/src/views/DashboardView.vue")
    src = vue.read_text(encoding="utf-8")
    m = _re.search(r"function confirmEnginePick\(\) \{.*?\n\}", src, _re.S)
    assert m, "confirmEnginePick not found in DashboardView.vue"
    body = m.group(0)
    assert _re.search(
        r"mode === 'tag'\s*\|\|\s*\(node\.engine_runtime_uids\s*\|\|\s*\[\]\)\.length", body), \
        "confirmEnginePick 优先级清空条件必须覆盖 uid 绑定模式（tag || uids 非空）"
    assert "node.engine_priorities = {}" in body


def test_uid_binding_with_priorities_rejected_by_strict_validation():
    from fastapi import HTTPException
    from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids

    nodes = [{
        "id": "vod",
        "tag": "vod",
        "enabled": True,
        "engine_runtime_ids": [],
        "engine_runtime_uids": ["a" * 16],
        "engine_selector": {},
        "engine_priorities": {"1": 1},
    }]
    with pytest.raises(HTTPException) as ei:
        _validate_scene_engine_ids(nodes, "gitcode:o/r", "")
    assert ei.value.status_code == 400
    assert "已绑定引擎列表" in str(ei.value.detail)



def test_engine_priorities_migration_declares_runtime_domain_and_postcheck():
    from src.api import db_setup

    mig = next(m for m in db_setup._MIGRATIONS
               if m.name == "issue3564-agent-tasks-engine-priorities")
    assert mig.version == "202611240011", "迁移号需为未占用的新号（旧 202611240003 已在 mgmt 盖章）"
    assert mig.domains == ("runtime",), "agent_tasks 归属 runtime 域，迁移必须显式声明"
    assert mig.post_check is not None, "缺列迁移必须带 post_check（Issue #3648）"


def test_engine_priorities_migration_filtered_to_runtime_only(monkeypatch):
    from src.api import db_setup

    monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
    monkeypatch.setenv("GRAPE_MIGRATION_OWNER", "runtime")
    versions = {m.version for m in db_setup.filter_migration_registry(db_setup._MIGRATIONS)}
    assert "202611240011" in versions

    monkeypatch.setenv("GRAPE_MIGRATION_OWNER", "mgmt")
    versions = {m.version for m in db_setup.filter_migration_registry(db_setup._MIGRATIONS)}
    assert "202611240011" not in versions


def test_engine_priorities_migration_skips_view_and_checks_column(monkeypatch):
    import contextlib
    from src.api import db_setup

    class _DB:
        def cursor(self):
            return object()

        def commit(self):
            pass

    monkeypatch.setattr(db_setup, "db", _DB())
    monkeypatch.setattr(db_setup, "db_lock", contextlib.nullcontext())
    called = {"ensure": 0}
    monkeypatch.setattr(db_setup, "_table_present", lambda c, t: True)
    monkeypatch.setattr(db_setup, "_is_base_table", lambda c, t: False)
    monkeypatch.setattr(db_setup, "_ensure_column",
                        lambda *a, **k: called.__setitem__("ensure", called["ensure"] + 1))
    db_setup._fn_add_agent_tasks_engine_priorities()
    assert called["ensure"] == 0, "跨库视图不得 ALTER（列归属 owner 基表）"
    db_setup._postcheck_agent_tasks_engine_priorities()

    monkeypatch.setattr(db_setup, "_is_base_table", lambda c, t: True)
    monkeypatch.setattr(db_setup, "_uc_has_column", lambda c, t, col: False)
    with pytest.raises(RuntimeError):
        db_setup._postcheck_agent_tasks_engine_priorities()

    monkeypatch.setattr(db_setup, "_uc_has_column", lambda c, t, col: True)
    db_setup._postcheck_agent_tasks_engine_priorities()


def test_copy_scene_does_not_auto_disable_sre():
    from pathlib import Path
    import re as _re

    vue = Path(__file__).resolve().parents[2] / (
        "src/api/frontend/app/src/views/DashboardView.vue")
    src = vue.read_text(encoding="utf-8")
    m = _re.search(r"function doCopyScene\(\) \{.*?\n\}", src, _re.S)
    assert m, "doCopyScene not found in DashboardView.vue"
    body = m.group(0)
    assert not _re.search(r"tag\s*===\s*'sre'.*?enabled\s*=\s*false", body, _re.S), \
        "复制场景不得按空 engine_runtime_ids 自动停用 SRE（空绑定=广播模式）"


def test_priority_gate_capacity_cache_wiring_behavioral(memdb, monkeypatch):
    from src.domains.runtime.engine import sandbox_capacity as _sc

    _engine(memdb, 1, credential_id=21)
    _engine(memdb, 2, credential_id=22)
    _engine(memdb, 3)
    for eid in (1, 2):
        memdb.execute(
            "UPDATE agent_runtimes SET runtime_type='cloud', provider='cubesandbox', "
            "runtime_info=? WHERE id=?", ('{"provider_id": "p_dup"}', eid))
    memdb.commit()

    block_calls: list = []
    cache_sightings: list = []

    def _spy_block(rid, rtype, rinfo):
        if "p_dup" not in str(rinfo):
            return (False, "")
        block_calls.append(rid)
        return (True, f"provider full engine={rid}")

    monkeypatch.setattr(_sc, "claim_capacity_block", _spy_block)
    _real_state = service._engine_claim_capacity_state

    def _spy_state(cursor, runtime_id, capacity_cache=None):
        cache_sightings.append((runtime_id, capacity_cache))
        return _real_state(cursor, runtime_id, capacity_cache)

    monkeypatch.setattr(service, "_engine_claim_capacity_state", _spy_state)

    tid = _task(memdb, "t-cs803-wiring", prio={"1": 1, "2": 1, "3": 9}, pool="[1,2,3]")
    claimed = service.claim_by_tag("vod", 3)

    assert claimed and claimed["id"] == tid and claimed["status"] == "running", (
        "两个高优候选均被容量闸判满（缓存复用同 provider 判定）→ 低优认领须成功")
    wired = [(rid, c) for rid, c in cache_sightings if rid in (1, 2)]
    assert len(wired) == 2, f"两个高优候选各一次容量判定: {cache_sightings}"
    assert all(c is not None for _, c in wired), (
        f"容量判定收到 capacity_cache=None —— 闸门接线（capacity_cache=_cap_cache）"
        f"被静默断开: {cache_sightings}")
    assert wired[0][1] is wired[1][1], (
        f"同一次优先级判定内缓存须为同一对象: {[(r, id(c)) for r, c in wired]}")
    assert block_calls == [1], (
        f"同 provider 容量判定须只在首个候选上计算一次: {block_calls}")

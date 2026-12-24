"""Issue #5098：派发/认领期绑定引擎全不可达的可重试收敛。

覆盖 Spec 验收：
- 瞬时不可达（offline/stale_heartbeat/backend_degraded）→ 不立即 failed，回队列
  按退避梯度停放，事件保持 pending，errors 含 error_code/attempt/max/next_retry_at；
- 达上限 → 判死，failure_info 含 error_class/retryable/suggested_action；
- 永久错误（no_tag/scope_mismatch/engine_missing）→ 立即 failed + 逐引擎原因；
- 混合原因：任一瞬时原因即可重试（AC4）；
- GRAPE_DISPATCH_TRANSIENT_RETRY_MAX 运行期生效（不在 import 期固化）。
"""
import json
import os
import sys
import threading
from datetime import datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import pytest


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
        pool_tag TEXT DEFAULT '', pool_engine_ids TEXT DEFAULT '',
        status TEXT DEFAULT 'queued', stream_ended INTEGER DEFAULT 0, self_reported INTEGER DEFAULT 0,
        exit_code INTEGER, result_text TEXT DEFAULT '', errors TEXT DEFAULT '', stderr TEXT DEFAULT '',
        usage_json TEXT DEFAULT '{}', started_at TEXT, completed_at TEXT, created_at TEXT,
        user_gitcode_token TEXT DEFAULT '',
        queue_throttle_streak INTEGER DEFAULT 0, queue_parked_until TEXT DEFAULT NULL,
        queue_long_alerted_at TEXT DEFAULT NULL, serial_wait_since TEXT DEFAULT NULL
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
        agent_logs TEXT, result TEXT, structured_output TEXT, failure_info TEXT,
        created_at TEXT, started_at TEXT, completed_at TEXT, entity_type TEXT DEFAULT ''
    );
    CREATE TABLE task_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, created_at TEXT, content TEXT
    );
    """)
    monkeypatch.setattr(svc, "db", test_db)
    monkeypatch.setattr(svc, "db_lock", threading.Lock())
    import src.kernel.session_manager as _sm
    import src.domains.runtime.event_store as _es
    monkeypatch.setattr(_sm, "db", test_db)
    monkeypatch.setattr(_sm, "db_lock", threading.Lock())
    monkeypatch.setattr(_es, "db", test_db)
    monkeypatch.setattr(_es, "db_lock", threading.Lock())
    yield test_db
    test_db.close()


def _now():
    return datetime.now(timezone.utc).isoformat()


def _mk_engine(c, rid, name, status="online", healthy=1, cred=63, seen="now",
               tag="coding", probe="ok", cred_scope="global", cred_owner=""):
    _seen = _now() if seen == "now" else seen
    c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, installed, credential_id, "
              "last_seen_at, busy_slots, max_concurrent, probe_status) "
              "VALUES (?,?,?,?,1,?,?,0,4,?)",
              (rid, name, status, healthy, cred, _seen, probe))
    if tag is not None:
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) "
                  "VALUES (?,?,4,1)", (rid, tag))
    c.execute("INSERT OR REPLACE INTO runtime_credentials "
              "(id, scope, owner_id, owner_name) VALUES (?,?,?,?)",
              (cred, cred_scope, cred_owner, cred_owner))


def _mk_task(c, tid="t_5098", event_seq=9500, errors=None, pool_tag="coding"):
    c.execute("INSERT INTO agent_tasks (id, status, runtime_id, pool_tag, pool_engine_ids, "
              "agent_session_id, issue_session_id, created_at, agent_type, event_seq, errors) "
              "VALUES (?, 'queued', 0, ?, '[1]', 's', 'is', ?, 'coding', ?, ?)",
              (tid, pool_tag, _now(), event_seq, errors or ""))
    c.execute("INSERT INTO events (seq, repo_key, status) VALUES (?, 'gitcode:x/r', 'running')",
              (event_seq,))


def _call(svc, c, tid, engine_ids, **kw):
    with svc.db_lock:
        svc._fail_task_pool_unreachable(c, tid, engine_ids, kw.pop("pool_tag", "coding"), **kw)


def _task(c, tid="t_5098"):
    return c.execute("SELECT status, errors, queue_parked_until, result_text "
                     "FROM agent_tasks WHERE id=?", (tid,)).fetchone()


def _event(c, seq=9500):
    return c.execute("SELECT status, result, failure_info FROM events WHERE seq=?",
                     (seq,)).fetchone()


def _records(row):
    raw = row[1] or ""
    try:
        v = json.loads(raw)
        return v if isinstance(v, list) else []
    except Exception:
        return []


def test_transient_offline_parks_and_keeps_pending(setup_db, monkeypatch):
    monkeypatch.setenv("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "3")
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_engine(c, 1, "eng-offline", status="offline", healthy=0)
    _mk_task(c)
    c.commit()

    _call(svc, c.cursor(), "t_5098", [1])

    row = _task(c)
    assert row[0] == "queued", f"瞬时不可达不得立即判死，实际 {row[0]}"
    assert row[2], "应写入 queue_parked_until 停放截止"
    recs = _records(row)
    rec = next(r for r in recs if r.get("error_code") == "DISPATCH_TRANSIENT_RETRY")
    assert rec["attempt"] == 1 and rec["max"] == 3
    assert rec["next_retry_at"] and rec["retryable"] is True
    assert rec["suggested_action"] == "redispatch"
    ev = _event(c)
    assert ev[0] == "pending", f"事件应保持 pending，实际 {ev[0]}"


def test_parked_window_does_not_increment_attempt(setup_db, monkeypatch):
    monkeypatch.setenv("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "3")
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_engine(c, 1, "eng-offline", status="offline", healthy=0)
    _mk_task(c)
    c.commit()

    _call(svc, c.cursor(), "t_5098", [1])
    first = _records(_task(c))[0]
    _call(svc, c.cursor(), "t_5098", [1])
    recs = _records(_task(c))
    attempt = [r for r in recs if r.get("error_code") == "DISPATCH_TRANSIENT_RETRY"][0]["attempt"]
    assert attempt == 1, "停放窗口内重复扫描不得重复消耗 attempt"
    assert first["next_retry_at"]


def test_transient_exhausted_marks_failed_with_failure_info(setup_db, monkeypatch):
    monkeypatch.setenv("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "2")
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_engine(c, 1, "eng-offline", status="offline", healthy=0)
    prior = json.dumps([{
        "error_code": "DISPATCH_TRANSIENT_RETRY", "attempt": 2, "max": 2,
        "retryable": True, "suggested_action": "redispatch",
        "error_class": "dispatch_unreachable", "next_retry_at": _now()}])
    _mk_task(c, errors=prior)
    c.commit()

    _call(svc, c.cursor(), "t_5098", [1])

    row = _task(c)
    assert row[0] == "failed"
    recs = _records(row)
    assert any(r.get("error_code") == "DISPATCH_TRANSIENT_RETRY_EXHAUSTED" for r in recs)
    ev = _event(c)
    assert ev[0] == "failed"
    fi = json.loads(ev[2] or "{}")
    assert fi.get("error_class") == "dispatch_unreachable"
    assert fi.get("retryable") is True
    assert fi.get("suggested_action") == "redispatch"


def test_transient_retry_max_runtime_env(setup_db, monkeypatch):
    monkeypatch.setenv("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "1")
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_engine(c, 1, "eng-offline", status="offline", healthy=0)
    _mk_task(c)
    c.commit()

    _call(svc, c.cursor(), "t_5098", [1])
    assert _task(c)[0] == "queued"
    assert _records(_task(c))[0]["max"] == 1

    # 手动放行停放窗口后再判 → 第 2 次 attempt 超过 max=1 → 判死
    c.execute("UPDATE agent_tasks SET queue_parked_until=NULL WHERE id='t_5098'")
    c.commit()
    _call(svc, c.cursor(), "t_5098", [1])
    assert _task(c)[0] == "failed"


def test_zero_max_disables_retry_and_fails_immediately(setup_db, monkeypatch):
    monkeypatch.setenv("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "0")
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_engine(c, 1, "eng-offline", status="offline", healthy=0)
    _mk_task(c)
    c.commit()

    _call(svc, c.cursor(), "t_5098", [1])
    assert _task(c)[0] == "failed"


def test_permanent_no_tag_fails_immediately(setup_db, monkeypatch):
    monkeypatch.setenv("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "3")
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_engine(c, 2, "eng-notag", tag="other")
    _mk_task(c)
    c.commit()

    _call(svc, c.cursor(), "t_5098", [2])

    row = _task(c)
    assert row[0] == "failed"
    assert "无对应标签能力" in (row[1] or "")
    assert "grape#253" in (row[1] or "")
    assert "Issue #253" not in (row[1] or "")
    fi = json.loads(_event(c)[2] or "{}")
    assert fi.get("error_class") == "dispatch_unreachable_permanent"
    assert fi.get("retryable") is False
    assert fi.get("suggested_action") == "manual_intervention"


def test_engine_missing_is_permanent(setup_db, monkeypatch):
    monkeypatch.setenv("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "3")
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_task(c)
    c.commit()

    _call(svc, c.cursor(), "t_5098", [99999])

    row = _task(c)
    assert row[0] == "failed"
    assert "引擎行缺失" in (row[1] or "")


def test_mixed_offline_and_no_tag_retries(setup_db, monkeypatch):
    monkeypatch.setenv("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "3")
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_engine(c, 1, "eng-offline", status="offline", healthy=0)
    _mk_engine(c, 2, "eng-notag", tag="other")
    _mk_task(c)
    c.commit()

    _call(svc, c.cursor(), "t_5098", [1, 2])

    row = _task(c)
    assert row[0] == "queued", "任一瞬时原因即可重试（AC4）"
    assert any(r.get("error_code") == "DISPATCH_TRANSIENT_RETRY" for r in _records(row))

def test_scene_transient_retry_ids_only_for_transient(setup_db, monkeypatch):
    from src.domains.runtime.engine import service as svc  # noqa: F401 (fixture wiring)
    from src.domains.runtime.engine import engine_select as es
    c = setup_db
    _mk_engine(c, 1, "eng-offline", status="offline", healthy=0)
    _mk_engine(c, 2, "eng-notag", tag="other")
    c.commit()

    def _binding_ids(scene_id, agent_type, repo_key="", user_id=0):
        return {"engine_ids": [1], "engine_uids": []}

    def _binding_tag(scene_id, agent_type, repo_key="", user_id=0):
        return {"engine_ids": [2], "engine_uids": []}

    import src.domains.mgmt.pipeline_config as pc

    monkeypatch.setattr(pc, "get_scene_engine_binding", _binding_ids)
    assert es.scene_transient_retry_engine_ids("s", "coding", repo_key="gitcode:x/r") == [1]

    monkeypatch.setattr(pc, "get_scene_engine_binding", _binding_tag)
    assert es.scene_transient_retry_engine_ids("s", "coding", repo_key="gitcode:x/r") == [], \
        "无对应标签能力属永久错误，不应延迟入队重试"


def test_scene_transient_retry_ids_mixed_retries(setup_db, monkeypatch):
    from src.domains.runtime.engine import service as svc  # noqa: F401 (fixture wiring)
    from src.domains.runtime.engine import engine_select as es
    c = setup_db
    _mk_engine(c, 1, "eng-offline", status="offline", healthy=0)
    _mk_engine(c, 2, "eng-notag", tag="other")
    c.commit()

    import src.domains.mgmt.pipeline_config as pc
    monkeypatch.setattr(pc, "get_scene_engine_binding",
                        lambda *a, **kw: {"engine_ids": [1, 2], "engine_uids": []})
    assert es.scene_transient_retry_engine_ids("s", "coding", repo_key="gitcode:x/r") == [1, 2]


def test_legacy_pipeline_transient_retry_resolves_engine_id(monkeypatch):
    """legacy run_pipeline：pick_engine=None 但仅瞬时不可达 → 用原始绑定首 id 占位。

    回归审查意见：原重试块位于 `if engine_id is None: ... return` 之后不可达，
    单绑定引擎全不可达时先早退判死。修复后该解析必须先于早退执行。
    """
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.engine import engine_select as es

    monkeypatch.setattr(es, "resolve_transient_retry_pool_ids_json",
                        lambda *a, **kw: json.dumps([7]))
    engine_id, pool = ep._resolve_transient_dispatch_retry_5098(
        None, None, "scene-x", "coding", "gitcode:x/r", 0, False)
    assert engine_id == 7, "瞬时不可达应取原始绑定首 id 继续入队，而非停在 None 判死"
    assert json.loads(pool) == [7]


def test_legacy_pipeline_transient_retry_keeps_broadcast_engine(monkeypatch):
    """plugin broadcast（engine_id=0）保留 0，仅回填原始绑定池供认领。"""
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.engine import engine_select as es

    monkeypatch.setattr(es, "resolve_transient_retry_pool_ids_json",
                        lambda *a, **kw: json.dumps([7]))
    engine_id, pool = ep._resolve_transient_dispatch_retry_5098(
        0, None, "scene-x", "coding", "gitcode:x/r", 0, False)
    assert engine_id == 0
    assert json.loads(pool) == [7]


def test_legacy_pipeline_permanent_unreachable_keeps_none(monkeypatch):
    """永久错误 / 无瞬时绑定 → 不解算池，保持 #259 立即失败语义。"""
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.engine import engine_select as es

    monkeypatch.setattr(es, "resolve_transient_retry_pool_ids_json", lambda *a, **kw: None)
    engine_id, pool = ep._resolve_transient_dispatch_retry_5098(
        None, None, "scene-x", "coding", "gitcode:x/r", 0, False)
    assert engine_id is None
    assert pool is None


def test_legacy_pipeline_retry_resolution_precedes_none_early_return():
    """源级守卫：瞬时重试解析必须位于 `if engine_id is None:` 提前判死之前。"""
    import inspect
    from src.domains.runtime.pipeline import event_pipeline as ep

    src = ""
    for stage in ep.PIPELINE_STAGE_FUNCS:
        _stage_src = inspect.getsource(stage)
        if "_resolve_transient_dispatch_retry_5098(" in _stage_src \
                and "if engine_id is None:" in _stage_src:
            src = _stage_src
            break
    assert src, "未找到同时含重试解析与 None 早退的派发段"
    _resolve_at = src.index("_resolve_transient_dispatch_retry_5098(")
    _none_at = src.index("if engine_id is None:")
    assert _resolve_at < _none_at, "重试解析被早退块挡住将导致单绑定引擎全不可达时不可达"


def test_retry_prune_preserves_pinned_model_config_alert(setup_db, monkeypatch):
    """回归审查意见：errors 裁剪不得用裸切片挤掉 pin 条目（模型配置/交接）。"""
    monkeypatch.setenv("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "3")
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_engine(c, 1, "eng-offline", status="offline", healthy=0)
    prior = json.dumps([
        {"error_code": "MODEL_CONFIG_ALERT", "count": 2},
        {"error_code": "E1"}, {"error_code": "E2"}, {"error_code": "E3"},
        {"error_code": "E4"}, {"error_code": "E5"}, {"error_code": "E6"},
    ])
    _mk_task(c, errors=prior)
    c.commit()

    _call(svc, c.cursor(), "t_5098", [1])

    recs = _records(_task(c))
    codes = [r.get("error_code") for r in recs if isinstance(r, dict)]
    assert "MODEL_CONFIG_ALERT" in codes, "pin 住的模型配置条目不得被裁掉"
    assert "DISPATCH_TRANSIENT_RETRY" in codes, "本次重试记录应写入"
    assert len(recs) <= 5


def test_dispatch_entries_resolve_retry_before_none_early_return():
    """源级守卫：a2a / pipeline_executor 两入口的瞬时重试解算须先于 None 早退。"""
    import inspect
    from src.domains.runtime import a2a_dispatch as a2a
    from src.api import pipeline_executor as px

    src_a2a = inspect.getsource(a2a.run_a2a_dispatch)
    assert src_a2a.index("_resolve_transient_dispatch_retry_5098") \
        < src_a2a.index("if engine_id is None:"), \
        "a2a_dispatch 重试解算被 None 早退挡住，legacy 模式不可达"

    src_px = inspect.getsource(px._enqueue_via_pipeline)
    assert src_px.index("_resolve_transient_dispatch_retry_5098") \
        < src_px.index("if _picked is None:"), \
        "pipeline_executor 重试解算被 None 早退挡住，legacy 模式不可达"


def test_legacy_a2a_enqueue_passes_backfilled_pool_engine_ids():
    """源级守卫：legacy（非 plugin）入队必须透传回填后的 pool_engine_ids。

    否则 `_resolve_transient_dispatch_retry_5098` 回填的池在入队处丢失：任务行
    pool 为空且 runtime_id>0，service 过期扫描（仅非空池）与 queue_starve
    （仅 runtime_id=0）都不处理，瞬时不可达既不重试也不判死（#5098）。
    """
    import inspect
    from src.domains.runtime import a2a_dispatch as a2a

    src = inspect.getsource(a2a.run_a2a_dispatch)
    assert "pool_engine_ids=_a2a_pool_eids" in src, \
        "legacy a2a 入队未透传 _a2a_pool_eids，#5098 瞬时重试池回填丢失"
    assert src.index("pool_engine_ids=_a2a_pool_eids") \
        > src.index("_resolve_transient_dispatch_retry_5098"), \
        "透传的池必须取自重试解算之后（回填值），不能在解算前读取"

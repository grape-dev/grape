import datetime
import json
import uuid

import pytest

from src.domains.runtime.engine import service
from src.domains.runtime.engine.engine_select import resolve_pool_explicit
from src.kernel.session_manager import db, db_lock


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


@pytest.fixture
def env():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:bk5978/%'")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'bk5978-%'")
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id NOT IN "
                  "(SELECT id FROM agent_runtimes)")
        now = _now()
        ids = []
        for name in ("bk5978-a", "bk5978-b"):
            c.execute(
                "INSERT INTO agent_runtimes (credential_id, name, status, healthy, installed, "
                "max_concurrent, last_seen_at, scope, owner_id) "
                "VALUES (0, ?, 'online', 1, 1, 8, ?, 'global', '')",
                (name, now))
            ids.append(c.lastrowid)
        for _rid in ids:
            c.execute(
                "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled, "
                "created_at, updated_at) VALUES (?, 'issue', 8, 1, ?, ?)",
                (_rid, now, now))
        db.commit()
    yield ids[0], ids[1]
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:bk5978/%'")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'bk5978-%'")
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id NOT IN "
                  "(SELECT id FROM agent_runtimes)")
        db.commit()


def _set_broadcast(rid: int, enabled: bool) -> None:
    with db_lock:
        db.cursor().execute("UPDATE agent_runtimes SET broadcast_enabled=? WHERE id=?",
                            (1 if enabled else 0, rid))
        db.commit()


def _mk_task(*, runtime_id=0, pool_agent_type="issue", pool_tag="", pool_engine_ids="",
             pool_explicit=0, seq=1) -> str:
    tid = f"bk5978-{uuid.uuid4().hex[:12]}"
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, pool_agent_type, pool_tag, "
            "pool_engine_ids, pool_explicit, agent_session_id, issue_session_id, created_at, "
            "event_seq, agent_type, repo_key, skill, prompt) "
            "VALUES (?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'issue', "
            "'gitcode:bk5978/repo', '', 'p')",
            (tid, runtime_id, pool_agent_type, pool_tag, pool_engine_ids, pool_explicit,
             f"sess-{tid}", f"issue-{tid}", _now(), seq))
        db.commit()
    return tid


def _task_status(tid: str) -> str:
    with db_lock:
        row = db.cursor().execute("SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    return row[0] if row else ""


def _enable_legacy_claim(monkeypatch):
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)



def test_resolve_pool_explicit_marks():
    assert resolve_pool_explicit(json.dumps([5]), "scene") == 1, "显式单选 = 单元素集合"
    assert resolve_pool_explicit(json.dumps([5, 6]), "scene") == 1, "显式多选"
    assert resolve_pool_explicit(json.dumps([5]), "directed") == 1, "定向锁定"
    assert resolve_pool_explicit(json.dumps([5]), "auto") == 0, "系统自动选择不是显式"
    assert resolve_pool_explicit("", "scene") == 0, "空池 = 无约束广播"
    assert resolve_pool_explicit("[]", "scene") == 0, "空数组 = 无约束广播"
    assert resolve_pool_explicit(json.dumps([5]), "", scene_id="s1") == 1, \
        "门禁未标来源但带场景上下文 → 场景绑定仍是显式集合"
    assert resolve_pool_explicit(json.dumps([5]), "", hint=0) == 0, "hint 优先"


def test_resolve_pool_explicit_source_priority():
    for _src in ("auto", "scene_missing", "degraded"):
        assert resolve_pool_explicit(json.dumps([5]), _src, scene_id="s1") == 0, \
            f"来源 {_src} 非显式 → 0（scene_id 不得翻盘）"
    assert resolve_pool_explicit(json.dumps([5]), "scene", scene_id="s1") == 1
    assert resolve_pool_explicit(json.dumps([5]), "directed", scene_id="s1") == 1
    assert resolve_pool_explicit("", "directed", scene_id="s1") == 0



def test_claim_explicit_multi_set_when_broadcast_disabled(env, monkeypatch):
    rid_a, rid_b = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_engine_ids=json.dumps([rid_a, rid_b]), pool_explicit=1, seq=1001)

    got = service.claim(rid_a)
    assert got and got["id"] == tid, "显式集合包含本引擎 → 关闭广播后仍应认领"
    assert _task_status(tid) == "running"


def test_claim_explicit_single_set_when_broadcast_disabled(env, monkeypatch):
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_engine_ids=json.dumps([rid_a]), pool_explicit=1, seq=1011)

    got = service.claim(rid_a)
    assert got and got["id"] == tid
    assert _task_status(tid) == "running"


def test_claim_skips_explicit_set_not_containing_engine(env, monkeypatch):
    rid_a, rid_b = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_engine_ids=json.dumps([rid_b]), pool_explicit=1, seq=1021)

    assert service.claim(rid_a) is None
    assert _task_status(tid) == "queued"


def test_claim_skips_empty_pool_when_disabled(env, monkeypatch):
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    nonempty_tid = _mk_task(pool_engine_ids=json.dumps([rid_a]), pool_explicit=0, seq=1031)
    empty_tid = _mk_task(pool_agent_type="issue", pool_engine_ids="", pool_explicit=0, seq=1032)

    got = service.claim(rid_a)
    assert got and got["id"] == nonempty_tid, "集合非空时（含 explicit=0）应可认领（Issue #6719）"
    assert _task_status(empty_tid) == "queued"


def test_claim_skips_explicit_marker_without_engine_set(env, monkeypatch):
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    empty_tid = _mk_task(pool_engine_ids="", pool_explicit=1, seq=1035)
    null_tid = _mk_task(pool_engine_ids="", pool_explicit=1, seq=1036)
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET pool_engine_ids=NULL WHERE id=?",
                            (null_tid,))
        db.commit()

    assert service.claim(rid_a) is None
    assert _task_status(empty_tid) == "queued", "空串集合的显式标记不得被认领"
    assert _task_status(null_tid) == "queued", "NULL 集合与空串同判（COALESCE）"


def test_claim_claims_explicit_marker_with_engine_set(env, monkeypatch):
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_engine_ids=json.dumps([rid_a]), pool_explicit=1, seq=1037)

    got = service.claim(rid_a)
    assert got and got["id"] == tid
    assert _task_status(tid) == "running"


def test_claim_broadcast_enabled_keeps_all_paths(env, monkeypatch):
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    explicit_tid = _mk_task(pool_engine_ids=json.dumps([rid_a]), pool_explicit=1, seq=1041)
    assert service.claim(rid_a) and _task_status(explicit_tid) == "running"

    broadcast_tid = _mk_task(pool_agent_type="issue", pool_engine_ids="", pool_explicit=0, seq=1042)
    got = service.claim(rid_a)
    assert got and got["id"] == broadcast_tid
    assert _task_status(broadcast_tid) == "running"



def test_claim_by_tag_explicit_set_when_disabled(env):
    rid_a, rid_b = env
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_tag="issue", pool_engine_ids=json.dumps([rid_a, rid_b]),
                   pool_explicit=1, seq=1101)

    got = service.claim_by_tag("issue", rid_a)
    assert got and got["id"] == tid
    assert _task_status(tid) == "running"


def test_claim_by_tag_skips_explicit_set_not_containing_engine(env):
    rid_a, rid_b = env
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_tag="issue", pool_engine_ids=json.dumps([rid_b]),
                   pool_explicit=1, seq=1111)

    assert service.claim_by_tag("issue", rid_a) is None
    assert _task_status(tid) == "queued"


def test_claim_by_tag_skips_pure_broadcast_when_disabled(env):
    rid_a, _ = env
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_tag="issue", pool_engine_ids="", pool_explicit=0, seq=1121)

    assert service.claim_by_tag("issue", rid_a) is None
    assert _task_status(tid) == "queued"


def test_claim_by_tag_skips_explicit_marker_without_engine_set(env):
    rid_a, _ = env
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_tag="issue", pool_engine_ids="", pool_explicit=1, seq=1125)

    assert service.claim_by_tag("issue", rid_a) is None
    assert _task_status(tid) == "queued"


def test_claim_by_tag_enabled_claims_explicit_and_broadcast(env):
    rid_a, _ = env
    explicit_tid = _mk_task(pool_tag="issue", pool_engine_ids=json.dumps([rid_a]),
                            pool_explicit=1, seq=1131)
    assert service.claim_by_tag("issue", rid_a) and _task_status(explicit_tid) == "running"

    broadcast_tid = _mk_task(pool_tag="issue", pool_engine_ids="", pool_explicit=0, seq=1132)
    got = service.claim_by_tag("issue", rid_a)
    assert got and got["id"] == broadcast_tid
    assert _task_status(broadcast_tid) == "running"



def _read_task(tid: str) -> dict:
    with db_lock:
        c = db.cursor()
        c.row_factory = None
        row = c.execute("SELECT pool_explicit, pool_engine_ids, runtime_id FROM agent_tasks "
                        "WHERE id=?", (tid,)).fetchone()
    return {"pool_explicit": row[0], "pool_engine_ids": row[1], "runtime_id": row[2]}


def _enqueue(*, pool_engine_ids, pool_engine_source, runtime_id=0, pool_agent_type="issue"):
    return service.enqueue_task(
        agent_session_id=f"sess-{uuid.uuid4().hex[:8]}",
        runtime_id=runtime_id, pool_agent_type=pool_agent_type,
        prompt="p", cwd="", repo_key="gitcode:bk5978/repo", agent_type="issue",
        issue_id="#1", pool_engine_ids=pool_engine_ids,
        pool_engine_source=pool_engine_source,
    )


def test_enqueue_marks_scene_binding_explicit(env):
    rid_a, rid_b = env
    tid1 = _enqueue(pool_engine_ids=json.dumps([rid_a]), pool_engine_source="scene")
    tid2 = _enqueue(pool_engine_ids=json.dumps([rid_a, rid_b]), pool_engine_source="scene")
    assert _read_task(tid1)["pool_explicit"] == 1
    assert _read_task(tid2)["pool_explicit"] == 1


def test_enqueue_marks_broadcast_and_auto_not_explicit(env):
    rid_a, _ = env
    tid_b = _enqueue(pool_engine_ids="", pool_engine_source="")
    tid_a = _enqueue(pool_engine_ids=json.dumps([rid_a]), pool_engine_source="auto")
    assert _read_task(tid_b)["pool_explicit"] == 0
    assert _read_task(tid_a)["pool_explicit"] == 0



def test_redispatch_kwargs_carry_pool_explicit():
    from src.domains.runtime.routes.events import _build_enqueue_kwargs

    old = {"agent_session_id": "s", "event_seq": 1, "issue_id": "#1",
           "repo_key": "gitcode:bk5978/repo", "agent_type": "issue",
           "pool_engine_source": "scene", "pool_explicit": 1}
    kw = _build_enqueue_kwargs(old, runtime_id=0, cwd="", env_extra=None,
                               issue_session_id="is", plugin=False,
                               pool_engine_ids=json.dumps([3]),
                               pool_selector="")
    assert kw["pool_explicit"] == 1

    old_broadcast = dict(old, pool_explicit=0)
    kw2 = _build_enqueue_kwargs(old_broadcast, runtime_id=0, cwd="", env_extra=None,
                                issue_session_id="is", plugin=False,
                                pool_engine_ids="", pool_selector="")
    assert kw2["pool_explicit"] == 0



def test_unreachable_reason_uses_explicit_set_wording():
    calls = {}

    class _C:
        def __init__(self):
            self.rows = []

        def execute(self, sql, params=None):
            if "SELECT status" in sql or "UPDATE agent_tasks" in sql:
                self.rows.append(sql)
            return self

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    import src.domains.runtime.engine.service as svc

    def _fake_with_reason(c, task_id, reason, now, log_msg="", **kwargs):
        calls["reason"] = reason

    orig = svc._fail_task_with_reason
    svc._fail_task_with_reason = _fake_with_reason
    try:
        svc._fail_task_pool_unreachable(_C(), "t_x", [1, 2], explicit=True)
    finally:
        svc._fail_task_with_reason = orig
    assert "指定引擎集合" in calls["reason"]
    assert "绑定的" not in calls["reason"]



def _run_redispatch_vod(gate_result, *, scene=("scene-5978", 7)):
    from unittest.mock import patch

    import src.domains.runtime.event_store as ev_store
    import src.domains.runtime.issues_center as issues_center
    import src.api.session_store as sess_store
    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.engine.engine_select as engine_select
    import src.domains.runtime.pipeline.event_pipeline as ep

    captured: dict = {}
    with patch.object(ev_store, "append_event", return_value=9001), \
         patch.object(sess_store, "get_issue_scene", return_value=scene), \
         patch.object(issues_center, "_get_issue_title", return_value="t"), \
         patch.object(mgmt_public, "resolve_skill_id", return_value=0), \
         patch.object(engine_select, "pick_engine", return_value=42), \
         patch.object(engine_select, "engine_name", return_value="opencode"), \
         patch.object(engine_select, "_repo_user_id", return_value=7), \
         patch.object(ep, "is_plugin_mode", return_value=True), \
         patch.object(ep, "_scene_pool_gate", return_value=gate_result), \
         patch.object(ep, "_enqueue_pipeline_task",
                      side_effect=lambda *a, **kw: captured.update(kw)):
        ep._redispatch_vod_after_recommend("gitcode:bk5978/repo", "#7", "vod",
                                           {"repository": "owner/repo"}, 0)
    return captured


def test_redispatch_vod_entry_carries_explicit_marker():
    rid = 52
    gate = ("pool", {"pool_engine_ids": json.dumps([rid]),
                     "pool_engine_source": "", "pool_explicit": 1}, None)

    kw = _run_redispatch_vod(gate)

    assert kw["pool_engine_ids"] == json.dumps([rid])
    assert kw["scene_id"] == "scene-5978", "入口须透传已解析场景（payload 回填/推导兜底）"
    assert kw["pool_explicit"] == 1, "门禁显式标记必须随池透传"
    from src.domains.runtime.pipeline.event_pipeline import _resolve_pool_engine_source
    _src = _resolve_pool_engine_source(kw["pool_engine_ids"], kw["pool_engine_source"], {})
    assert _src == "auto", "前提复现：该入口 evt 无场景上下文 → 来源推成 auto"
    assert resolve_pool_explicit(json.dumps([rid]), _src, scene_id="", hint=None) == 0
    assert resolve_pool_explicit(kw["pool_engine_ids"], _src,
                                 scene_id=kw["scene_id"], hint=kw["pool_explicit"]) == 1


def test_redispatch_vod_entry_selector_branch_defers_marker():
    gate = ("selector", {"pool_engine_ids": "",
                         "pool_selector": json.dumps({"tags": ["gpu"]}),
                         "pool_engine_source": "", "pool_explicit": 0}, None)

    kw = _run_redispatch_vod(gate)

    assert kw["pool_selector"] == json.dumps({"tags": ["gpu"]})
    assert kw["pool_explicit"] is None, "无显式语义时不得传 0（会把 directed 集合压成广播）"



def _run_autopilot_remote(task, *, healthy_ids):
    from unittest.mock import patch

    import src.api.session_store as sess_store
    import src.domains.runtime.engine.scheduler as sched
    import src.kernel.prompt_builder as prompt_builder

    captured: dict = {}
    _real_enqueue = service.enqueue_task

    def _spy_enqueue(**kw):
        captured.update(kw)
        return _real_enqueue(**kw)

    probe = {"mode": "ids", "uids": [], "ids": [],
             "members": [{"runtime_id": r} for r in healthy_ids],
             "healthy": [{"runtime_id": r} for r in healthy_ids],
             "engine_ids": list(healthy_ids), "tmp_blocked": [], "error": ""}
    if not healthy_ids:
        probe.update({"mode": "", "members": [], "healthy": [], "engine_ids": []})

    with patch.object(sched, "_probe_task_binding", return_value=probe), \
         patch.object(sched, "_skip_autopilot_for_takeover", return_value=False), \
         patch.object(sched, "_update_execution_result"), \
         patch.object(sess_store, "get_or_create_agent_session",
                      return_value={"id": "sess-f6"}), \
         patch.object(sess_store, "get_or_create_issue_session",
                      return_value={"id": ""}), \
         patch.object(prompt_builder, "_resolve_server_url", return_value=""), \
         patch.object(service, "enqueue_task", side_effect=_spy_enqueue):
        sched._execute_autopilot_remote(
            "gitcode:bk5978/repo", task, 9901, "issue", "", 0, "opencode", "opencode",
            "", "p", "", "", {}, "owner/repo", {})
    return captured, captured.get("_task_id", "")


def _enqueue_autopilot(**overrides):
    task = {"id": "f6task", "created_by": 0, "task_name": "t"}
    task.update(overrides)
    return task


_AUTOPILOT_EXEC_ID = 9901
_AUTOPILOT_EVENT_SEQ = 900_000_000 + _AUTOPILOT_EXEC_ID


def _clear_tasks() -> None:
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:bk5978/%'")
        db.commit()


def test_autopilot_enqueue_marks_task_binding_explicit(env, monkeypatch):
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    _clear_tasks()

    captured, _ = _run_autopilot_remote(
        _enqueue_autopilot(engine_runtime_ids=json.dumps([rid_a])), healthy_ids=[rid_a])

    assert captured["pool_engine_ids"] == json.dumps([rid_a])
    assert captured["pool_engine_source"] == "directed", "任务级绑定是显式定向来源"
    assert captured["pool_explicit"] == 1, "显式集合必须落标记 1"

    with db_lock:
        row = db.cursor().execute(
            "SELECT id, pool_explicit, pool_engine_ids FROM agent_tasks "
            "WHERE repo_key='gitcode:bk5978/repo' AND event_seq=?",
            (_AUTOPILOT_EVENT_SEQ,)).fetchone()
    assert row is not None, "自动化任务应已真实入队"
    assert row[1] == 1 and row[2] == json.dumps([rid_a])

    got = service.claim(rid_a)
    assert got and got["id"] == row[0], "关闭广播的引擎应认领任务级显式绑定的自动化任务"


def test_autopilot_enqueue_without_binding_stays_broadcast(env, monkeypatch):
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    _clear_tasks()

    captured, _ = _run_autopilot_remote(_enqueue_autopilot(), healthy_ids=[])

    assert captured["pool_engine_ids"] == ""
    assert captured["pool_explicit"] == 0, "无约束广播不得被标成显式"
    assert captured["pool_engine_source"] == ""

    with db_lock:
        row = db.cursor().execute(
            "SELECT id, pool_explicit FROM agent_tasks "
            "WHERE repo_key='gitcode:bk5978/repo' AND event_seq=?",
            (_AUTOPILOT_EVENT_SEQ,)).fetchone()
    assert row is not None and row[1] == 0
    assert service.claim(rid_a) is None, "纯广播任务关闭广播后仍不认领（#5326 零回归）"

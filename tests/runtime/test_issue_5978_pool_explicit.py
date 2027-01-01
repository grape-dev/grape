"""Issue #5978：关闭「参与广播」后，显式圈定引擎集合仍可被集合内引擎认领。

覆盖 Spec 验收项：
- AC1/AC2：broadcast_enabled=0 的引擎 + 显式单实例/多实例集合（pool_explicit=1，
  本引擎 ∈ pool_engine_ids）→ claim / claim_by_tag 均可认领；
- AC3：无集合任务（pool_engine_ids 为空）→ 关闭广播的引擎仍不认领；Issue #6719 起
  非空集合不再依赖 pool_explicit 标记，集合内引擎可认领
  （#5326 零回归）；
- AC4：broadcast_enabled=1 → 显式集合与纯广播三类任务均可认领；
- 派发侧标记：场景绑定（source=scene，单选/多选）→ pool_explicit=1；无绑定广播 /
  source=auto → 0；
- redispatch：_build_enqueue_kwargs 沿用旧任务 pool_explicit，不回落为广播；
- 判死归因（#5935 口径）：显式集合不可用文案指向「指定引擎集合」。

用真实测试库（schema_ddl 建表），直接落任务行，避免 enqueue 的队列饿死闸门/派发
租约干扰认领口径。
"""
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
    """种子两台本机直连引擎（同一测试库），并清理本次用例数据。"""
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
    """claim 池分支仅在 legacy 模式生效（默认 plugin 模式跳过）；测试显式置 legacy。"""
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)


# ── 派发侧标记推导（单点 resolve_pool_explicit）──────────────────────────────

def test_resolve_pool_explicit_marks(public_repo_privacy):
    """显式单实例 / 显式多实例 → 1；纯广播 / auto → 0。"""
    assert resolve_pool_explicit(json.dumps([5]), "scene") == 1, "显式单选 = 单元素集合"
    assert resolve_pool_explicit(json.dumps([5, 6]), "scene") == 1, "显式多选"
    assert resolve_pool_explicit(json.dumps([5]), "directed") == 1, "定向锁定"
    assert resolve_pool_explicit(json.dumps([5]), "auto") == 0, "系统自动选择不是显式"
    assert resolve_pool_explicit("", "scene") == 0, "空池 = 无约束广播"
    assert resolve_pool_explicit("[]", "scene") == 0, "空数组 = 无约束广播"
    assert resolve_pool_explicit(json.dumps([5]), "", scene_id="s1") == 1, \
        "门禁未标来源但带场景上下文 → 场景绑定仍是显式集合"
    assert resolve_pool_explicit(json.dumps([5]), "", hint=0) == 0, "hint 优先"


def test_resolve_pool_explicit_source_priority(public_repo_privacy):
    """复审 F4：来源优先——非显式来源（auto/scene_missing）不被 scene_id 兜底改判。

    scene_id 只是「门禁未标来源」时的兼容兜底；来源已明确非显式时不得翻回 1，
    否则自动选择的池会被放给关闭广播的引擎。
    """
    for _src in ("auto", "scene_missing", "degraded"):
        assert resolve_pool_explicit(json.dumps([5]), _src, scene_id="s1") == 0, \
            f"来源 {_src} 非显式 → 0（scene_id 不得翻盘）"
    # 显式来源带 scene_id 仍为 1（来源判定不依赖 scene_id）
    assert resolve_pool_explicit(json.dumps([5]), "scene", scene_id="s1") == 1
    assert resolve_pool_explicit(json.dumps([5]), "directed", scene_id="s1") == 1
    # 空池对任何来源都是 0（无约束广播）
    assert resolve_pool_explicit("", "directed", scene_id="s1") == 0


# ── 认领侧准入（claim）──────────────────────────────────────────────────────

def test_claim_explicit_multi_set_when_broadcast_disabled(env, monkeypatch, public_repo_privacy):
    """AC2：关闭广播 + 显式多实例集合（含本引擎）→ 集合内引擎可认领。"""
    rid_a, rid_b = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_engine_ids=json.dumps([rid_a, rid_b]), pool_explicit=1, seq=1001)

    got = service.claim(rid_a)
    assert got and got["id"] == tid, "显式集合包含本引擎 → 关闭广播后仍应认领"
    assert _task_status(tid) == "running"


def test_claim_explicit_single_set_when_broadcast_disabled(env, monkeypatch, public_repo_privacy):
    """AC1：关闭广播 + 显式单实例集合 → 该引擎可认领。"""
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_engine_ids=json.dumps([rid_a]), pool_explicit=1, seq=1011)

    got = service.claim(rid_a)
    assert got and got["id"] == tid
    assert _task_status(tid) == "running"


def test_claim_skips_explicit_set_not_containing_engine(env, monkeypatch, public_repo_privacy):
    """显式集合不含本引擎 → 不得认领（圈池语义不退化）。"""
    rid_a, rid_b = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_engine_ids=json.dumps([rid_b]), pool_explicit=1, seq=1021)

    assert service.claim(rid_a) is None
    assert _task_status(tid) == "queued"


def test_claim_skips_empty_pool_when_disabled(env, monkeypatch, public_repo_privacy):
    """AC3（#5326 零回归）：无集合任务不被关闭广播的引擎认领。

    Issue #6719：认领放行判据改为 `pool_engine_ids` 非空（不再依赖 pool_explicit 标记），
    非空集合即便标记为 0 也可被集合内引擎认领；空集合仍是无约束广播，不得认领。
    """
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    nonempty_tid = _mk_task(pool_engine_ids=json.dumps([rid_a]), pool_explicit=0, seq=1031)
    empty_tid = _mk_task(pool_agent_type="issue", pool_engine_ids="", pool_explicit=0, seq=1032)

    got = service.claim(rid_a)
    assert got and got["id"] == nonempty_tid, "集合非空时（含 explicit=0）应可认领（Issue #6719）"
    assert _task_status(empty_tid) == "queued"


def test_claim_skips_explicit_marker_without_engine_set(env, monkeypatch, public_repo_privacy):
    """复审 F1：pool_explicit=1 但集合为空 → 关闭广播下不得认领（空集合 = 无约束广播）。

    缺陷形态来源：a2a 定向远端入队只落 pool_explicit 不落 pool_engine_ids；该任务被
    dispatched 超时回收（runtime_id 归零 + 回填 pool_tag/pool_agent_type）后就是
    「显式但无集合」，成员校验对空集合直接跳过 → 若不校验集合非空，关闭广播的引擎
    会拿到比 #5326 更宽的认领面。
    """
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


def test_claim_claims_explicit_marker_with_engine_set(env, monkeypatch, public_repo_privacy):
    """对照：同一台关闭广播的引擎，集合非空的显式标记仍可认领（F1 修复未误杀）。"""
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_engine_ids=json.dumps([rid_a]), pool_explicit=1, seq=1037)

    got = service.claim(rid_a)
    assert got and got["id"] == tid
    assert _task_status(tid) == "running"


def test_claim_broadcast_enabled_keeps_all_paths(env, monkeypatch, public_repo_privacy):
    """AC4：broadcast_enabled=1 → 显式集合与纯广播任务均可认领。"""
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    explicit_tid = _mk_task(pool_engine_ids=json.dumps([rid_a]), pool_explicit=1, seq=1041)
    assert service.claim(rid_a) and _task_status(explicit_tid) == "running"

    broadcast_tid = _mk_task(pool_agent_type="issue", pool_engine_ids="", pool_explicit=0, seq=1042)
    got = service.claim(rid_a)
    assert got and got["id"] == broadcast_tid
    assert _task_status(broadcast_tid) == "running"


# ── 认领侧准入（claim_by_tag）────────────────────────────────────────────────

def test_claim_by_tag_explicit_set_when_disabled(env, public_repo_privacy):
    """AC2（标签通道）：关闭广播 + 显式集合（含本引擎）→ claim_by_tag 可认领。"""
    rid_a, rid_b = env
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_tag="issue", pool_engine_ids=json.dumps([rid_a, rid_b]),
                   pool_explicit=1, seq=1101)

    got = service.claim_by_tag("issue", rid_a)
    assert got and got["id"] == tid
    assert _task_status(tid) == "running"


def test_claim_by_tag_skips_explicit_set_not_containing_engine(env, public_repo_privacy):
    rid_a, rid_b = env
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_tag="issue", pool_engine_ids=json.dumps([rid_b]),
                   pool_explicit=1, seq=1111)

    assert service.claim_by_tag("issue", rid_a) is None
    assert _task_status(tid) == "queued"


def test_claim_by_tag_skips_pure_broadcast_when_disabled(env, public_repo_privacy):
    """AC3（标签通道）：纯广播 / selector 类任务关闭广播后仍不认领。"""
    rid_a, _ = env
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_tag="issue", pool_engine_ids="", pool_explicit=0, seq=1121)

    assert service.claim_by_tag("issue", rid_a) is None
    assert _task_status(tid) == "queued"


def test_claim_by_tag_skips_explicit_marker_without_engine_set(env, public_repo_privacy):
    """复审 F1（标签通道）：显式标记 + 空集合 → 关闭广播下不认领（与 claim 同一把尺子）。"""
    rid_a, _ = env
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_tag="issue", pool_engine_ids="", pool_explicit=1, seq=1125)

    assert service.claim_by_tag("issue", rid_a) is None
    assert _task_status(tid) == "queued"


def test_claim_by_tag_enabled_claims_explicit_and_broadcast(env, public_repo_privacy):
    """AC4（标签通道）：开关开启时显式集合与纯广播均可认领。"""
    rid_a, _ = env
    explicit_tid = _mk_task(pool_tag="issue", pool_engine_ids=json.dumps([rid_a]),
                            pool_explicit=1, seq=1131)
    assert service.claim_by_tag("issue", rid_a) and _task_status(explicit_tid) == "running"

    broadcast_tid = _mk_task(pool_tag="issue", pool_engine_ids="", pool_explicit=0, seq=1132)
    got = service.claim_by_tag("issue", rid_a)
    assert got and got["id"] == broadcast_tid
    assert _task_status(broadcast_tid) == "running"


# ── 入队落库（enqueue_task 派生标记）─────────────────────────────────────────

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


def test_enqueue_marks_scene_binding_explicit(env, public_repo_privacy):
    """场景绑定（单选/多选）→ pool_explicit=1。"""
    rid_a, rid_b = env
    tid1 = _enqueue(pool_engine_ids=json.dumps([rid_a]), pool_engine_source="scene")
    tid2 = _enqueue(pool_engine_ids=json.dumps([rid_a, rid_b]), pool_engine_source="scene")
    assert _read_task(tid1)["pool_explicit"] == 1
    assert _read_task(tid2)["pool_explicit"] == 1


def test_enqueue_marks_broadcast_and_auto_not_explicit(env, public_repo_privacy):
    """无约束广播 / 系统自动选择 → pool_explicit=0。"""
    rid_a, _ = env
    tid_b = _enqueue(pool_engine_ids="", pool_engine_source="")
    tid_a = _enqueue(pool_engine_ids=json.dumps([rid_a]), pool_engine_source="auto")
    assert _read_task(tid_b)["pool_explicit"] == 0
    assert _read_task(tid_a)["pool_explicit"] == 0


# ── 重派沿用标记 ─────────────────────────────────────────────────────────────

def test_redispatch_kwargs_carry_pool_explicit(public_repo_privacy):
    """AC6：重派沿用旧任务 pool_explicit，不回落为广播。"""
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


# ── 判死归因文案（#5935 口径）───────────────────────────────────────────────

def test_unreachable_reason_uses_explicit_set_wording(public_repo_privacy):
    """显式集合失败文案指向「指定引擎集合」，不表述为池内广播无 claimer。"""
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
        # 不查 agent_runtimes → 未归类，但文案前缀由 explicit 决定
        svc._fail_task_pool_unreachable(_C(), "t_x", [1, 2], explicit=True)
    finally:
        svc._fail_task_with_reason = orig
    assert "指定引擎集合" in calls["reason"]
    assert "绑定的" not in calls["reason"]


# ── 智能推荐重派入口透传（复审 F5）──────────────────────────────────────────

def _run_redispatch_vod(gate_result, *, scene=("scene-5978", 7)):
    """执行 `_redispatch_vod_after_recommend` 并取回入队 kwargs（依赖全桩）。

    该入口是「智能推荐完成 → VOD」的平台代交棒路径：evt 只有 payload/repository，
    不带 scene_id/_scene_id，因此池来源判定没有场景上下文。
    """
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


def test_redispatch_vod_entry_carries_explicit_marker(public_repo_privacy):
    """复审 F5：场景绑定池在该入口必须带 pool_explicit=1，否则落成广播形态。

    缺陷形态：入口只传 pool_engine_ids（evt 无场景上下文 → 来源推成 auto）→
    resolve_pool_explicit 回落 0 → 任务行成「runtime_id=0 + pool_engine_ids=[...] +
    pool_explicit=0」，关闭广播的引擎不认领，900s 后按广播文案判死，#5978 在该路径残留。
    """
    rid = 52
    gate = ("pool", {"pool_engine_ids": json.dumps([rid]),
                     "pool_engine_source": "", "pool_explicit": 1}, None)

    kw = _run_redispatch_vod(gate)

    assert kw["pool_engine_ids"] == json.dumps([rid])
    assert kw["scene_id"] == "scene-5978", "入口须透传已解析场景（payload 回填/推导兜底）"
    assert kw["pool_explicit"] == 1, "门禁显式标记必须随池透传"
    # 与入队侧推导口径对齐：该入口来源被推成 auto，不靠 hint 就会被判成广播
    from src.domains.runtime.pipeline.event_pipeline import _resolve_pool_engine_source
    _src = _resolve_pool_engine_source(kw["pool_engine_ids"], kw["pool_engine_source"], {})
    assert _src == "auto", "前提复现：该入口 evt 无场景上下文 → 来源推成 auto"
    assert resolve_pool_explicit(json.dumps([rid]), _src, scene_id="", hint=None) == 0
    assert resolve_pool_explicit(kw["pool_engine_ids"], _src,
                                 scene_id=kw["scene_id"], hint=kw["pool_explicit"]) == 1


def test_redispatch_vod_entry_selector_branch_defers_marker(public_repo_privacy):
    """对照（F5 修复不越界）：selector 分支无显式集合语义 → 不表态，交入队侧推导成 0。"""
    gate = ("selector", {"pool_engine_ids": "",
                         "pool_selector": json.dumps({"tags": ["gpu"]}),
                         "pool_engine_source": "", "pool_explicit": 0}, None)

    kw = _run_redispatch_vod(gate)

    assert kw["pool_selector"] == json.dumps({"tags": ["gpu"]})
    assert kw["pool_explicit"] is None, "无显式语义时不得传 0（会把 directed 集合压成广播）"


# ── 自动化任务派发入口（复审 F6）─────────────────────────────────────────────

def _run_autopilot_remote(task, *, healthy_ids):
    """执行自动化远端入队 `_execute_autopilot_remote`，返回 (入队 kwargs, task_id)。

    只桩接会话/探测/执行记录回写，`service.enqueue_task` 走真实实现——断言的
    是「入队 kwargs → 任务行」的真实链路，而不是调用方自报。
    """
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
    """清空本套件的任务行，保证「认领到的就是本次入队那一行」可确定断言。"""
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:bk5978/%'")
        db.commit()


def test_autopilot_enqueue_marks_task_binding_explicit(env, monkeypatch, public_repo_privacy):
    """复审 F6：任务级 engine_runtime_ids 绑定 → 入队落 pool_explicit=1（directed）。

    缺陷形态：`_execute_autopilot_remote` 只传 pool_engine_ids、不传来源/标记 →
    enqueue 侧推导成 0 → broadcast_enabled=0 的引擎在 claim 显式分支（explicit=1 +
    集合非空）认领不到，自动化任务在关闭广播的引擎上恒 queued 直至判死。
    """
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    _clear_tasks()

    captured, _ = _run_autopilot_remote(
        _enqueue_autopilot(engine_runtime_ids=json.dumps([rid_a])), healthy_ids=[rid_a])

    assert captured["pool_engine_ids"] == json.dumps([rid_a])
    assert captured["pool_engine_source"] == "directed", "任务级绑定是显式定向来源"
    assert captured["pool_explicit"] == 1, "显式集合必须落标记 1"

    # 行内容与认领口径：同一台关闭广播的引擎可认领该 automation 任务
    with db_lock:
        row = db.cursor().execute(
            "SELECT id, pool_explicit, pool_engine_ids FROM agent_tasks "
            "WHERE repo_key='gitcode:bk5978/repo' AND event_seq=?",
            (_AUTOPILOT_EVENT_SEQ,)).fetchone()
    assert row is not None, "自动化任务应已真实入队"
    assert row[1] == 1 and row[2] == json.dumps([rid_a])

    got = service.claim(rid_a)
    assert got and got["id"] == row[0], "关闭广播的引擎应认领任务级显式绑定的自动化任务"


def test_autopilot_enqueue_without_binding_stays_broadcast(env, monkeypatch, public_repo_privacy):
    """对照（F6 修复不越界）：无任务级绑定 → pool_explicit=0，关闭广播的引擎不认领。"""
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

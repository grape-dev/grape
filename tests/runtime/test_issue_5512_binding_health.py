"""Issue #5512：场景引擎绑定失效 —— unbound 显式化 / 快速失败 / 连续 unclaimed 降级。

覆盖 Spec 验收：
1. 绑定声明 vs 实例解析三态分类（no_binding/bound/partial/unbound）；
2. 场景绑定全部解析不到 → engine-status 归入 unbound_nodes 且 all_offline 一致；
3. 派发后绑定失效 → 120s 窗口内快速失败（`[unbound]` 原因，不再空等 900s）；
4. 同场景连续 N 次 unclaimed → 只留证，不释放绑定（Issue #6990 起不兜底广播）；
5. 快速失败窗口可配置且有边界。
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock  # noqa: E402

SID = "is5512"
EVT_BASE = 55120
SCENE = "scene-5512-unbound"


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_i5512%'")
            c.execute("DELETE FROM events WHERE seq >= ? AND seq < ?", (EVT_BASE, EVT_BASE + 100))
            c.execute("DELETE FROM agent_runtimes WHERE id >= 55120 AND id < 55140")
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id >= 55120 AND runtime_id < 55140")
            c.execute("DELETE FROM runtime_credentials WHERE id >= 55120 AND id < 55140")
            c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_i5512%'")
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _mk_task(tid: str, status: str, *, seq=None, ago=0, pool=None, tag="qa",
             source="scene", scene=SCENE, isid=SID, runtime_id=0, errors=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, status, runtime_id, pool_tag, "
            "pool_engine_ids, pool_engine_source, agent_session_id, issue_session_id, "
            "created_at, agent_type, pool_agent_type, repo_key, event_seq, pending_since, "
            "started_at, errors, attempts, runtime_session_id, prompt, skill_files, "
            "serial_wait_since, no_session_redispatch_count, completed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, status, runtime_id, tag, json.dumps(pool) if pool else "",
             source, tid + "-sess", isid, _iso(ago), tag, tag,
             "gitcode:x/5512", seq, None,
             _iso(0) if status in ("running", "dispatched") else None,
             errors, 0, "", "test prompt", "{}", None, 0,
             _iso(ago) if status in ("failed", "completed") else None))
        if seq:
            c.execute(
                "INSERT OR REPLACE INTO events (seq, repo_key, event_type, status, scene_id) "
                "VALUES (?, 'gitcode:x/5512', 'a2a_event', 'running', ?)", (seq, scene or ""))
        db.commit()


def _row(tid: str):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result_text, errors, pool_engine_ids, pool_engine_source "
            "FROM agent_tasks WHERE id=?", (tid,)).fetchone()


# ===== 1. 三态分类 =====

class TestClassifyBinding:
    def test_no_binding(self):
        from src.domains.runtime.engine.binding_health import classify_binding, NO_BINDING
        assert classify_binding(0, 0) == NO_BINDING

    def test_bound(self):
        from src.domains.runtime.engine.binding_health import classify_binding, BOUND
        assert classify_binding(3, 3) == BOUND

    def test_partial(self):
        from src.domains.runtime.engine.binding_health import classify_binding, PARTIAL
        assert classify_binding(3, 1) == PARTIAL
        assert classify_binding(3, 2) == PARTIAL

    def test_unbound(self):
        from src.domains.runtime.engine.binding_health import classify_binding, UNBOUND
        assert classify_binding(3, 0) == UNBOUND


# ===== 2. 快速失败窗口配置 =====

def test_fast_fail_seconds_default_and_clamp(monkeypatch):
    from src.domains.runtime.engine import binding_health as bh
    monkeypatch.delenv("BINDING_FAST_FAIL_SECONDS", raising=False)
    assert 60 <= bh.fast_fail_seconds() <= 120
    monkeypatch.setenv("BINDING_FAST_FAIL_SECONDS", "90")
    assert bh.fast_fail_seconds() == 90
    monkeypatch.setenv("BINDING_FAST_FAIL_SECONDS", "abc")
    assert 60 <= bh.fast_fail_seconds() <= 120  # 非法回落默认，不抛
    monkeypatch.setenv("BINDING_FAST_FAIL_SECONDS", "5")
    assert bh.fast_fail_seconds() >= 60  # 越界收敛


# ===== 2b. 快速失败窗口真实接线（判龄门槛，非仅文案） =====

def test_fast_fail_window_gates_unbound_task_age_short(monkeypatch):
    """配置 <120s 时，年轻 unbound 任务按配置窗口快速失败（SP1 接线断言）。"""
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.engine import binding_health as bh

    monkeypatch.setenv("BINDING_FAST_FAIL_SECONDS", "90")
    _mk_task("t_i5512_ff_short", "queued", ago=100, pool=[55120],
             seq=EVT_BASE + 11, tag="qa")
    monkeypatch.setattr(bh, "scene_binding_state", lambda *a, **kw: {
        "scene_id": SCENE, "agent_type": "qa", "status": bh.UNBOUND,
        "declared_count": 2, "resolved_count": 0,
        "declared_uids": ["u1", "u2"], "unresolved_uids": ["u1", "u2"]}, raising=True)
    monkeypatch.setattr(bh, "alert_binding_unbound",
                        lambda *a, **kw: {"emitted": False}, raising=True)

    svc._check_stale_queued_tasks()

    status, _rt, errors, _pool, _src = _row("t_i5512_ff_short")
    assert status == "failed", f"90s 窗口下 100s unbound 任务应快速失败，实际 {status}"
    assert "[unbound]" in (errors or "")


def test_fast_fail_window_gates_unbound_task_age_long(monkeypatch):
    """配置 >120s 时，未达窗口的 unbound 任务不应在 120s 提前失败（SP1 接线断言）。"""
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.engine import binding_health as bh

    monkeypatch.setenv("BINDING_FAST_FAIL_SECONDS", "180")
    _mk_task("t_i5512_ff_long", "queued",
             ago=svc._STALE_QUEUED_THRESHOLD + 10, pool=[55123],
             seq=EVT_BASE + 12, tag="qa")
    monkeypatch.setattr(bh, "scene_binding_state", lambda *a, **kw: {
        "scene_id": SCENE, "agent_type": "qa", "status": bh.UNBOUND,
        "declared_count": 2, "resolved_count": 0,
        "declared_uids": ["u1", "u2"], "unresolved_uids": ["u1", "u2"]}, raising=True)
    monkeypatch.setattr(bh, "alert_binding_unbound",
                        lambda *a, **kw: {"emitted": False}, raising=True)

    svc._check_stale_queued_tasks()

    status, _rt, _errors, _pool, _src = _row("t_i5512_ff_long")
    assert status == "queued", f"180s 窗口下 130s unbound 任务不应提前失败，实际 {status}"


# ===== 3. scene_binding_state 显式 unbound =====

def test_scene_binding_state_unbound_when_all_uids_missing(monkeypatch):
    import src.domains.mgmt.pipeline_config as pc
    import src.domains.runtime.engine.engine_select as es
    from src.domains.runtime.engine import binding_health as bh

    monkeypatch.setattr(pc, "get_scene_engine_binding", lambda *a, **kw: {
        "status": "bound", "engine_ids": [],
        "engine_uids": ["79cf577f-0000-4000-8000-000000000001",
                        "3d37b12e-0000-4000-8000-000000000002"],
        "engine_priorities": {}}, raising=True)
    monkeypatch.setattr(es, "_engines_by_uids", lambda *a, **kw: [], raising=True)
    monkeypatch.setattr(es, "load_engine_selection", lambda *a, **kw: {}, raising=True)
    monkeypatch.setattr(es, "_norm_repo", lambda r: r, raising=True)

    st = bh.scene_binding_state(SCENE, "qa", repo_key="gitcode:x/5512")
    assert st["status"] == bh.UNBOUND
    assert st["declared_count"] == 2 and st["resolved_count"] == 0
    assert len(st["unresolved_uids"]) == 2
    reason = bh.unbound_fast_fail_reason(st, repo_key="gitcode:x/5512")
    assert "[unbound]" in reason


def test_scene_binding_state_bound_when_all_resolved(monkeypatch):
    import src.domains.mgmt.pipeline_config as pc
    import src.domains.runtime.engine.engine_select as es
    from src.domains.runtime.engine import binding_health as bh

    monkeypatch.setattr(pc, "get_scene_engine_binding", lambda *a, **kw: {
        "status": "bound", "engine_ids": [7], "engine_uids": [],
        "engine_priorities": {}}, raising=True)
    monkeypatch.setattr(es, "_engines_by_ids", lambda *a, **kw: [
        {"runtime_id": 7, "name": "opencode"}], raising=True)
    monkeypatch.setattr(es, "load_engine_selection", lambda *a, **kw: {}, raising=True)
    monkeypatch.setattr(es, "_norm_repo", lambda r: r, raising=True)

    st = bh.scene_binding_state(SCENE, "qa", repo_key="gitcode:x/5512")
    assert st["status"] == bh.BOUND
    assert st["declared_count"] == 1 and st["resolved_count"] == 1


# ===== 4. 派发后绑定失效 → 快速失败（[unbound]） =====

def test_stale_queued_task_unbound_fast_fails(monkeypatch):
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.engine import binding_health as bh

    _mk_task("t_i5512_unbound", "queued", ago=svc._STALE_QUEUED_THRESHOLD + 10,
             pool=[55120], seq=EVT_BASE + 1, scene=SCENE, tag="qa")

    monkeypatch.setattr(bh, "scene_binding_state", lambda *a, **kw: {
        "scene_id": SCENE, "agent_type": "qa", "status": bh.UNBOUND,
        "declared_count": 3, "resolved_count": 0,
        "declared_uids": ["u1", "u2", "u3"], "unresolved_uids": ["u1", "u2", "u3"],
    }, raising=True)
    monkeypatch.setattr(bh, "alert_binding_unbound", lambda *a, **kw: {"emitted": True},
                        raising=True)

    svc._check_stale_queued_tasks()

    status, _rt, errors, _pool, _src = _row("t_i5512_unbound")
    assert status == "failed", f"绑定全失效应快速失败，实际 {status}"
    assert "[unbound]" in (errors or ""), f"失败原因须显式 unbound，实际 {errors!r}"
    assert "Issue #5512" in (errors or "")


def test_fast_fail_alert_runs_after_task_failure_commit(monkeypatch):
    """告警落共享 meta 在判死提交之后：独立连接应已看到 failed，而非未提交的 queued。"""
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.engine import binding_health as bh
    from src.kernel.session_manager import new_sqlite_connection

    tid = "t_i5512_ff_order"
    _mk_task(tid, "queued", ago=svc._STALE_QUEUED_THRESHOLD + 10,
             pool=[55120], seq=EVT_BASE + 14, scene=SCENE, tag="qa")
    monkeypatch.setattr(bh, "scene_binding_state", lambda *a, **kw: {
        "scene_id": SCENE, "agent_type": "qa", "status": bh.UNBOUND,
        "declared_count": 2, "resolved_count": 0,
        "declared_uids": ["u1", "u2"], "unresolved_uids": ["u1", "u2"],
    }, raising=True)
    seen = {}

    def _alert(*a, **kw):
        conn = new_sqlite_connection()
        try:
            c = conn.cursor()
            c.execute("SELECT status FROM agent_tasks WHERE id=?", (tid,))
            row = c.fetchone()
            seen["status"] = row[0] if row else ""
        finally:
            conn.close()
        return {"emitted": False}

    monkeypatch.setattr(bh, "alert_binding_unbound", _alert, raising=True)

    svc._check_stale_queued_tasks()

    assert seen.get("status") == "failed", (
        f"告警必须发生在判死提交之后，独立连接所见状态应为 failed，实际 {seen.get('status')!r}")


def test_binding_usable_but_never_claimed_keeps_binding(monkeypatch):
    """第二态：绑定可用但永不 claim（任务级绑定、非场景节点 uid）→ 达阈值只留证。

    历史失败行按未排序的引擎顺序写入（[55125, 55124] / [55124, 55125] 混排），
    走真实 SQL 聚合同一绑定集合，证明顺序无关（SP2/SP3）。不 monkeypatch streak。
    """
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.engine import binding_health as bh

    monkeypatch.setenv("BINDING_UNCLAIMED_DEGRADE_THRESHOLD", "3")
    _mk_task("t_i5512_h1", "failed", ago=50, pool=[55125, 55124],
             errors="在 900s 内未被认领，原因=池内引擎空闲但无 claimer 认领（unclaimed）")
    _mk_task("t_i5512_h2", "failed", ago=40, pool=[55124, 55125],
             errors="在 900s 内未被认领，原因=池内引擎空闲但无 claimer 认领（unclaimed）")
    _mk_task("t_i5512_h3", "failed", ago=30, pool=[55125, 55124],
             errors="在 900s 内未被认领，原因=池内引擎空闲但无 claimer 认领（unclaimed）")
    _mk_task("t_i5512_never", "queued",
             ago=svc._STALE_QUEUED_THRESHOLD + 10, pool=[55124, 55125],
             seq=EVT_BASE + 13, tag="qa")
    monkeypatch.setattr(bh, "scene_binding_state", lambda *a, **kw: {
        "scene_id": SCENE, "agent_type": "qa", "status": bh.BOUND,
        "declared_count": 2, "resolved_count": 2,
        "declared_uids": [], "unresolved_uids": []}, raising=True)
    monkeypatch.setattr(svc, "_classify_unclaimed_reason",
                        lambda *a, **kw: "unclaimed", raising=True)

    svc._check_stale_queued_tasks()

    status, result_text, _e, pool, source = _row("t_i5512_never")
    # Issue #6990：连续无人认领不再释放池绑定改派全局池——绑定保持，source 不变。
    assert sorted(json.loads(pool)) == [55124, 55125], f"绑定不得被撕掉，实际 pool={pool!r}"
    assert source == "scene", f"来源不得被改写成 degraded，实际 {source!r}"
    assert "degraded" not in (result_text or ""), f"不得写降级文案，实际 {result_text!r}"


# ===== 5. 连续 N 次 unclaimed → 只留证，不解绑 =====

def test_consecutive_unclaimed_keeps_binding(monkeypatch):
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.engine import binding_health as bh

    _mk_task("t_i5512_deg", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[55121], seq=EVT_BASE + 2, scene=SCENE, tag="qa")
    # 绑定仍有效（避免走 unbound 快速失败分支）
    monkeypatch.setattr(bh, "scene_binding_state", lambda *a, **kw: {
        "scene_id": SCENE, "agent_type": "qa", "status": bh.BOUND,
        "declared_count": 1, "resolved_count": 1,
        "declared_uids": [], "unresolved_uids": [],
    }, raising=True)
    monkeypatch.setattr(svc, "_session_serial_holder", lambda *a, **kw: "", raising=True)
    monkeypatch.setattr(svc, "_check_pool_has_healthy", lambda *a, **kw: True, raising=True)
    monkeypatch.setattr(svc, "_check_pool_engines_reachable", lambda *a, **kw: True, raising=True)
    monkeypatch.setattr(svc, "_classify_unclaimed_reason", lambda *a, **kw: "unclaimed", raising=True)
    monkeypatch.setattr(svc, "_unclaimed_grace_decision", lambda *a, **kw: "exhausted", raising=True)
    monkeypatch.setattr(svc, "_consecutive_unclaimed_streak", lambda *a, **kw: 3, raising=True)

    svc._check_stale_queued_tasks()

    status, result_text, errors, pool, source = _row("t_i5512_deg")
    # Issue #6990：达阈值只留证，不释放绑定、不改派全局池；任务按归因口径收敛。
    assert json.loads(pool) == [55121], f"绑定不得被撕掉，实际 pool={pool!r}"
    assert source == "scene", f"来源不得被改写成 degraded，实际 {source!r}"
    assert "degraded" not in (result_text or ""), f"不得写降级文案，实际 {result_text!r}"
    assert status == "failed", f"宽限用尽应按归因诚实失败，实际 {status}"


def test_below_threshold_unclaimed_still_fails(monkeypatch):
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.engine import binding_health as bh

    _mk_task("t_i5512_no_deg", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[55122], seq=EVT_BASE + 3, scene=SCENE, tag="qa")
    monkeypatch.setattr(bh, "scene_binding_state", lambda *a, **kw: {
        "scene_id": SCENE, "agent_type": "qa", "status": bh.BOUND,
        "declared_count": 1, "resolved_count": 1,
        "declared_uids": [], "unresolved_uids": [],
    }, raising=True)
    monkeypatch.setattr(svc, "_session_serial_holder", lambda *a, **kw: "", raising=True)
    monkeypatch.setattr(svc, "_check_pool_has_healthy", lambda *a, **kw: True, raising=True)
    monkeypatch.setattr(svc, "_check_pool_engines_reachable", lambda *a, **kw: True, raising=True)
    monkeypatch.setattr(svc, "_classify_unclaimed_reason", lambda *a, **kw: "unclaimed", raising=True)
    monkeypatch.setattr(svc, "_unclaimed_grace_decision", lambda *a, **kw: "exhausted", raising=True)
    monkeypatch.setattr(svc, "_consecutive_unclaimed_streak", lambda *a, **kw: 1, raising=True)
    monkeypatch.setattr(svc, "_fail_task_pool_unclaimed", lambda *a, **kw: None, raising=True)

    svc._check_stale_queued_tasks()

    status, _rt, _e, pool, source = _row("t_i5512_no_deg")
    assert status == "queued", "未达阈值的 unclaimed 不应降级"
    assert pool and pool != "" and source == "scene"

# ===== 6. engine-status：绑定全解析不到 → unbound_nodes 与 all_offline 一致 =====

def test_engine_status_unbound_node_no_contradiction(monkeypatch):
    import src.domains.runtime.public as rp
    from src.domains.mgmt.routes.scenes import _scene_engine_status

    monkeypatch.setattr(rp, "runtime_ids_by_engine_uids",
                        lambda uids: [0 for _ in uids], raising=True)
    nodes = [{"id": "qa", "tag": "qa", "enabled": True,
              "engine_runtime_uids": ["u1", "u2", "u3"]}]
    st = _scene_engine_status(SCENE, nodes)
    assert st["unbound_nodes"] == ["qa"]
    assert st["engines"] == []
    assert st["all_offline"] is True, (
        "engines=[] 时 all_offline 必须为真，消除三态矛盾")


def test_engine_status_partial_not_unbound(monkeypatch):
    """partial（仍有在线实例）不得记 unbound_nodes，与派发/巡检同一尺子（S4）。"""
    import src.domains.mgmt.routes.scenes as scenes_mod
    import src.domains.runtime.public as rp
    from src.domains.mgmt.routes.scenes import _scene_engine_status

    monkeypatch.setattr(rp, "runtime_ids_by_engine_uids",
                        lambda uids: [0, 0, 7], raising=True)
    monkeypatch.setattr(
        scenes_mod, "_engine_health_entry",
        lambda rid, tag: {"id": rid, "name": "eng", "node": tag,
                          "health_score": 1.0, "reachability": "reachable",
                          "health_degraded": False, "query_failed": False,
                          "health_abnormal": False}, raising=True)
    nodes = [{"id": "qa", "tag": "qa", "enabled": True,
              "engine_runtime_uids": ["u1", "u2", "u3"]}]
    st = _scene_engine_status(SCENE, nodes)
    assert st["unbound_nodes"] == [], "仍有在线实例的 partial 不应记 unbound"
    assert 7 in [e["id"] for e in st["engines"]]
    assert st["all_offline"] is False


def test_engine_status_dangling_uids_do_not_fall_back_to_ids(monkeypatch):
    """uids 非空但解析为空 → unbound，不得回落 ids（与派发 uid 路径同口径，S5）。"""
    import src.domains.runtime.public as rp
    from src.domains.mgmt.routes.scenes import _scene_engine_status

    monkeypatch.setattr(rp, "runtime_ids_by_engine_uids",
                        lambda uids: [0 for _ in uids], raising=True)
    nodes = [{"id": "qa", "tag": "qa", "enabled": True,
              "engine_runtime_uids": ["u1", "u2"],
              "engine_runtime_ids": [55124, 55125]}]
    st = _scene_engine_status(SCENE, nodes)
    assert st["unbound_nodes"] == ["qa"], "uids 悬空须判 unbound，不回落 ids"
    assert st["engines"] == []
    assert st["all_offline"] is True


# ===== 7. 周期巡检：active 场景 unbound 即产出可观测告警 =====

def test_sweep_scene_binding_health_emits_unbound_alert(monkeypatch):
    import src.domains.mgmt.public as mp
    from src.domains.runtime.engine import binding_health as bh

    nodes = json.dumps([{"id": "qa", "tag": "qa", "enabled": True,
                         "engine_runtime_uids": ["u1", "u2"]}])
    monkeypatch.setattr(mp, "list_active_scene_bindings",
                        lambda: [(1, "gitcode:x/5512", SCENE, nodes)],
                        raising=True)
    monkeypatch.setattr(bh, "_sweep_last_at", 0.0, raising=False)
    monkeypatch.setattr(bh, "scene_binding_state", lambda *a, **kw: {
        "scene_id": SCENE, "agent_type": "qa", "status": bh.UNBOUND,
        "declared_count": 2, "resolved_count": 0, "declared_uids": ["u1", "u2"],
        "unresolved_uids": ["u1", "u2"]}, raising=True)
    _calls = []
    monkeypatch.setattr(bh, "alert_binding_unbound",
                        lambda *a, **kw: _calls.append(1) or {"emitted": True},
                        raising=True)

    stats = bh.sweep_scene_binding_health(force=True)
    assert stats["unbound"] == 1
    assert stats["alerts"] == 1
    assert _calls, "unbound 场景必须产出告警"


# ===== 8. Issue #6683：边沿触发 + 24h 同键静默 + 每轮一行汇总 =====

_UNBOUND_STATE = {
    "scene_id": SCENE, "agent_type": "qa", "status": "unbound",
    "declared_count": 2, "resolved_count": 0,
    "declared_uids": ["u1", "u2"], "unresolved_uids": ["u1", "u2"],
    "unresolved_ids": [],
}


def _reset_bh_state(monkeypatch):
    from src.domains.runtime.engine import binding_health as bh
    from src.domains.runtime import public as rt
    rt.set_meta_values_any([(bh._SHARED_STATE_META_KEY, "")])
    monkeypatch.setattr(bh, "_sweep_state", {}, raising=False)
    monkeypatch.setattr(bh, "_sweep_evicted", {}, raising=False)
    monkeypatch.setattr(bh, "_sweep_last_at", 0.0, raising=False)
    return bh


class _FakeClock:
    def __init__(self, start: float):
        self.now = start

    def time(self) -> float:
        return self.now


def test_sweep_alert_ttl_anchored_to_silence(monkeypatch):
    """TTL 取值须锚定静默期（业务要求 24h），不得是无出处的 604800 上界。

    回归 B2 数值闸门：TTL 只承担静默驻留，若重新引入可放大的上界占位，
    淘汰前驻留时长会脱离验收口径。
    """
    bh = _reset_bh_state(monkeypatch)
    monkeypatch.delenv("BINDING_SWEEP_ALERT_TTL", raising=False)
    assert bh.sweep_alert_ttl() == bh._silence_seconds() == 86400
    monkeypatch.setenv("BINDING_SWEEP_ALERT_TTL", "604800")
    assert bh.sweep_alert_ttl() == bh._silence_seconds()


def test_same_key_emits_once_within_24h(monkeypatch):
    """6 轮稳态同一键：首见 emit 1 次，其余全部静默累计 suppressed。"""
    bh = _reset_bh_state(monkeypatch)
    clock = _FakeClock(1_000_000.0)
    monkeypatch.setattr(bh, "time", clock, raising=False)

    results = [bh.alert_binding_unbound("gitcode:x/5512", SCENE, "qa",
                                        dict(_UNBOUND_STATE)) for _ in range(6)]
    assert sum(1 for r in results if r["emitted"]) == 1, (
        "6 轮内同键 emit 必须恰好 1 次（首见）")
    for i, r in enumerate(results[1:], start=1):
        assert r["emitted"] is False and r["suppressed"] == i


def test_reemit_only_after_silence_expiry(monkeypatch):
    """静默期满（≥24h）后才允许再次 emit。"""
    bh = _reset_bh_state(monkeypatch)
    clock = _FakeClock(1_000_000.0)
    monkeypatch.setattr(bh, "time", clock, raising=False)
    st = dict(_UNBOUND_STATE)

    assert bh.alert_binding_unbound("gitcode:x/5512", SCENE, "qa", st)["emitted"]
    clock.now += 3600
    assert not bh.alert_binding_unbound("gitcode:x/5512", SCENE, "qa", st)["emitted"]
    clock.now += 82800  # 累计 86400+：静默期满
    assert bh.alert_binding_unbound("gitcode:x/5512", SCENE, "qa", st)["emitted"]


def test_recovered_edge_and_reentry(monkeypatch):
    """unbound→bound 输出 `-` 边沿；恢复后再现按新边沿 emit，重复恢复不重发。"""
    bh = _reset_bh_state(monkeypatch)
    clock = _FakeClock(1_000_000.0)
    monkeypatch.setattr(bh, "time", clock, raising=False)
    st = dict(_UNBOUND_STATE)

    assert bh.alert_binding_unbound("gitcode:x/5512", SCENE, "qa", st)["emitted"]
    rec = bh.alert_binding_recovered("gitcode:x/5512", SCENE, "qa")
    assert rec["emitted"] is True, "恢复边沿必须产出 `-` diff"
    assert not bh.alert_binding_recovered("gitcode:x/5512", SCENE, "qa")["emitted"]
    # 恢复后再现（1 轮内）：边沿翻转 → emit
    assert bh.alert_binding_unbound("gitcode:x/5512", SCENE, "qa", st)["emitted"]


def test_sweep_recovered_edge_when_key_stays_in_rows(monkeypatch, caplog):
    """节点恢复绑定后仍留在 rows：巡检必须识别为恢复并输出 `-`，不能因 seen 漏判。"""
    import logging
    import src.domains.mgmt.public as mp
    bh = _reset_bh_state(monkeypatch)
    nodes = json.dumps([{"id": "qa", "tag": "qa", "enabled": True,
                         "engine_runtime_uids": ["u1"]}])
    monkeypatch.setattr(mp, "list_active_scene_bindings",
                        lambda: [(1, "gitcode:x/5512", SCENE, nodes)], raising=True)
    status = {"v": bh.UNBOUND}
    monkeypatch.setattr(bh, "scene_binding_state",
                        lambda *a, **kw: dict(_UNBOUND_STATE, status=status["v"]),
                        raising=True)
    caplog.set_level(logging.WARNING, logger="devops-bot")

    first = bh.sweep_scene_binding_health(force=True)
    assert first["unbound"] == 1 and first["alerts"] == 1
    status["v"] = bh.BOUND
    second = bh.sweep_scene_binding_health(force=True)
    assert second["unbound"] == 0 and second["recovered"] == 1, (
        "仍留在 rows 但已恢复的键必须输出恢复边沿")
    rec = [r.getMessage() for r in caplog.records
           if r.levelno == logging.WARNING and "recovered -" in r.getMessage()]
    assert len(rec) == 1, f"恢复边沿应恰好 1 行，实际 {len(rec)}"


def test_evicted_key_stays_silent_within_silence(monkeypatch):
    """容量淘汰后重建的键沿用影子 last_emit 续算静默，连续两轮均不重发。"""
    bh = _reset_bh_state(monkeypatch)
    clock = _FakeClock(1_000_000.0)
    monkeypatch.setattr(bh, "time", clock, raising=False)
    monkeypatch.setenv("BINDING_SWEEP_MAX_KEYS", "32")
    st = dict(_UNBOUND_STATE)

    assert bh.alert_binding_unbound("gitcode:x/5512", SCENE, "qa", st)["emitted"]
    t0 = clock.now
    # 以更“新”的 last_emit 填满容量，使目标键成为最旧而被淘汰
    from src.domains.runtime import public as rt
    seeded = {("gitcode:x/5512", SCENE, "qa"): {
        "phase": "unbound", "first_seen": t0, "last_emit": t0,
        "count": 1, "suppressed": 0}}
    for i in range(40):
        seeded[(f"repo-{i}", f"scene-{i}", "qa")] = {
            "phase": "unbound", "first_seen": t0 + 100, "last_emit": t0 + 100,
            "count": 1, "suppressed": 0}
    rt.set_meta_values_any([(bh._SHARED_STATE_META_KEY, json.dumps(bh._encode_state(seeded, {})))])
    clock.now = t0 + 120
    res = bh.alert_binding_unbound("gitcode:x/5512", SCENE, "qa", st)
    assert res["emitted"] is False, "淘汰重建仍处于静默期内，不得按首见重发"
    clock.now = t0 + 240
    res = bh.alert_binding_unbound("gitcode:x/5512", SCENE, "qa", st)
    assert res["emitted"] is False, "淘汰重建后的下一轮也不得因影子被判 stale 而重发"


def test_cross_replica_single_emit_4x6_rounds(monkeypatch, caplog):
    """4 副本 × 6 轮（模拟 GET_LOCK 竞争）：同键仅持锁副本 emit 1 次明细，
    每轮 1 行汇总；未持锁副本静默跳过。"""
    import logging
    from src.domains.runtime.engine import cleanup as _cleanup
    bh = _reset_bh_state(monkeypatch)
    nodes = json.dumps([{"id": "qa", "tag": "qa", "enabled": True,
                        "engine_runtime_uids": ["u1", "u2"]}])
    import src.domains.mgmt.public as mp
    monkeypatch.setattr(mp, "list_active_scene_bindings",
                        lambda: [(1, "gitcode:x/5512", SCENE, nodes)], raising=True)
    monkeypatch.setattr(bh, "scene_binding_state",
                        lambda *a, **kw: dict(_UNBOUND_STATE), raising=True)
    holder = {"flag": True}

    class _FakeLock:
        def __init__(self, key: str):
            self.key = key

        def acquire(self) -> bool:
            return holder["flag"]

        def release(self) -> None:
            pass

    monkeypatch.setattr(_cleanup, "_ReplicaLock", _FakeLock, raising=True)
    caplog.set_level(logging.WARNING, logger="devops-bot")

    for replica in range(4):
        holder["flag"] = (replica == 0)
        for _round in range(6):
            stats = bh.sweep_scene_binding_health(force=True)
            if replica == 0:
                assert stats["held"] is True and not stats["skipped"]
            else:
                assert stats["skipped"] is True, "未持锁副本必须静默跳过"

    detail = [r.getMessage() for r in caplog.records
              if r.levelno == logging.WARNING and "unbound +" in r.getMessage()]
    summary = [r.getMessage() for r in caplog.records
               if r.levelno == logging.WARNING and "binding_health sweep:" in r.getMessage()]
    assert len(detail) == 1, f"4 副本 × 6 轮同键只允许 1 次明细，实际 {len(detail)}"
    assert len(summary) == 6, f"每轮恰好 1 行汇总（仅持锁副本），实际 {len(summary)}"
    assert any("stable=1" in m and "suppressed=1" in m for m in summary), (
        "稳态轮次汇总行必须可观察到 suppressed>0")


def test_suppression_survives_replica_rotation(monkeypatch):
    """持锁副本轮换/重启：新副本读回 meta 里的 last_emit，不得按「首见」重发。"""
    bh = _reset_bh_state(monkeypatch)
    clock = _FakeClock(1_000_000.0)
    monkeypatch.setattr(bh, "time", clock, raising=False)
    st = dict(_UNBOUND_STATE)

    assert bh.alert_binding_unbound("gitcode:x/5512", SCENE, "qa", st)["emitted"]
    # 模拟新副本进程：清空进程内状态，共享存储保留
    monkeypatch.setattr(bh, "_sweep_state", {}, raising=False)
    monkeypatch.setattr(bh, "_sweep_evicted", {}, raising=False)
    clock.now += 60
    res = bh.alert_binding_unbound("gitcode:x/5512", SCENE, "qa", st)
    assert res["emitted"] is False, "新持有者必须继承共享存储中的 24h 静默基线"


def test_unbound_alert_non_holder_is_observable(monkeypatch, caplog):
    """非持锁副本跳过 emit 时必须留痕 + 计数，不得静默丢失快速失败告警。"""
    import logging
    from src.domains.runtime.engine import cleanup as _cleanup

    bh = _reset_bh_state(monkeypatch)

    class _RejectLock:
        def __init__(self, key: str):
            self.key = key

        def acquire(self) -> bool:
            return False

        def release(self) -> None:
            pass

    monkeypatch.setattr(_cleanup, "_ReplicaLock", _RejectLock, raising=True)
    outcomes = []
    monkeypatch.setattr(bh, "metrics_binding_inc",
                        lambda outcome: outcomes.append(outcome), raising=False)
    caplog.set_level(logging.WARNING, logger="devops-bot")

    res = bh.alert_binding_unbound("gitcode:x/5512", SCENE, "qa",
                                   dict(_UNBOUND_STATE))

    assert res["kind"] == "not_holder" and res["emitted"] is False
    assert "unbound_not_holder" in outcomes, "非持锁分支必须计入可见 outcome"
    assert any("deferred to lock holder" in r.getMessage()
               for r in caplog.records if r.levelno == logging.WARNING), (
        "非持锁分支必须输出 WARNING 留痕")


def test_replica_lock_legacy_and_own_modes(monkeypatch):
    """legacy 恒放行；own 模式下被他人持有时 acquire=False（跨副本互斥生效前提）。"""
    from src.domains.runtime.engine import cleanup

    monkeypatch.setattr(cleanup, "_use_own_sweeper_conn", lambda: False, raising=True)
    assert cleanup.replica_lock("k").acquire() is True

    class _Cur:
        def execute(self, *a, **kw):
            return self

        def fetchone(self):
            return (0,)

    class _Conn:
        def cursor(self):
            return _Cur()

        def close(self):
            pass

    monkeypatch.setattr(cleanup, "_use_own_sweeper_conn", lambda: True, raising=True)
    monkeypatch.setattr(cleanup.db_registry, "new_connection",
                        lambda *a, **kw: _Conn(), raising=True)
    assert cleanup.replica_lock("k").acquire() is False

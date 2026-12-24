"""Issue #6864 回流：健康度批量 session 读 + 手动触发入口单飞判据。

- session_guard.session_states 一次 IN 取回，返回口径与 session_state 完全一致；
- health_scorer.get_health_scores 批量路径不再逐台读 session（口径同单条）；
- scheduler.trigger_task_now 在派发前探测未收口执行并给出占用方文案。
"""
import asyncio
import uuid
from datetime import datetime, timezone

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import health_scorer, scheduler, session_guard


def _mk_runtime(name, **extra):
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_name, status, last_seen_at) VALUES (?, ?, ?, 'global', '', 'active', ?)",
            (f"h-{name}-{uuid.uuid4().hex[:6]}", name, f"dev-{name}", now))
        cid = c.lastrowid
        cols = ["credential_id", "name", "status", "healthy", "installed",
                "scope", "last_seen_at"]
        vals = [cid, name, "online", 1, 1, "global", now]
    cols += list(extra.keys())
    vals += list(extra.values())
    with db_lock:
        c = db.cursor()
        c.execute(
            f"INSERT INTO agent_runtimes ({', '.join(cols)}) VALUES "
            f"({', '.join('?' * len(vals))})", tuple(vals))
        rid = c.lastrowid
        db.commit()
    return cid, rid


def _cleanup(cid, rid):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def test_session_states_matches_single():
    """批量与单条逐项相等；不存在的 id 不返回（由调用方回落单条）。"""
    c1, r1 = _mk_runtime("s1", session_fail_streak=2, session_fail_total=7,
                          session_last_error_code="SESSION_CREATE_BLOCKED",
                          llm_provider_ok=1, llm_provider_reason="")
    c2, r2 = _mk_runtime("s2", session_fail_streak=5, session_fail_total=5,
                          session_last_error_code="ENGINE_UNREACHABLE",
                          llm_provider_ok=0, llm_provider_reason="no provider")
    try:
        bulk = session_guard.session_states([r1, r2, 999999999])
        assert set(bulk) == {r1, r2}
        for rid in (r1, r2):
            assert bulk[rid] == session_guard.session_state(rid)
        assert bulk[r1]["session_timeout_streak"] == 2
        assert bulk[r2]["llm_provider_ok"] is False
        assert session_guard.session_states([]) == {}
        # 调用方传字符串 id 时同样命中（归一化后键是 int）
        assert session_guard.session_states([str(r1)]) == {r1: session_guard.session_state(r1)}
    finally:
        _cleanup(c1, r1)
        _cleanup(c2, r2)


def test_session_state_default_is_fresh_copy():
    """默认 dict 不得被调用方就地改成跨调用脏共享（新增 _SESSION_DEFAULT 单例风险）。"""
    a = session_guard.session_state(0)
    a["session_timeout_streak"] = 99
    assert session_guard.session_state(0)["session_timeout_streak"] == 0


def test_health_scores_bulk_equals_single():
    """批量读档路径结果与逐台调用一致（含无读档 id 回落单条现算）。"""
    c1, r1 = _mk_runtime("h1", session_fail_streak=1, session_fail_total=2)
    c2, r2 = _mk_runtime("h2", session_fail_streak=0, session_fail_total=0)
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_health_scores (runtime_id, health_score, total_tasks, "
                "failed_tasks, completed_tasks, consecutive_failures, failure_rate, "
                "last_status, window_days, updated_at) "
                "VALUES (?, 87.5, 8, 1, 7, 1, 0.125, 'success', 7, ?)",
                (r1, datetime.now(timezone.utc).isoformat()))
            db.commit()
        bulk = health_scorer.get_health_scores([r1, r2])
        assert set(bulk) == {r1, r2}
        single1 = health_scorer.get_health_score(r1)
        assert bulk[r1]["health_score"] == single1["health_score"] == 87.5
        assert bulk[r1]["session_timeout_streak"] == single1["session_timeout_streak"] == 1
        assert bulk[r1] == single1
        assert bulk[r2]["runtime_id"] == r2
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM runtime_health_scores WHERE runtime_id=?", (r1,))
            db.commit()
        _cleanup(c1, r1)
        _cleanup(c2, r2)


def test_triggers_refuses_when_active_run_exists(monkeypatch):
    """触发入口在派发前就拒绝未收口运行，并把占用方写进 message。"""
    active = {"kind": "execution", "id": 12, "status": "running",
              "since": "2026-12-19T01:02:03"}
    row = (7001, "t", "r", "agent", "do something", "", "", 0, 1,
           "", "", "", "", 0, "", "", "", 0, "")
    monkeypatch.setattr(
        "src.domains.mgmt.public.autopilot_task_row_any", lambda tid: row)
    monkeypatch.setattr(scheduler, "_payload_scan_state", lambda t: (None, None))
    monkeypatch.setattr(scheduler, "_active_autopilot_run", lambda tid: active)
    res = asyncio.run(scheduler.trigger_task_now(7001))
    assert res["ok"] is False
    assert "未结束的运行" in res["message"]
    assert "执行记录 12" in res["message"]
    assert "running" in res["message"]


def test_get_all_health_scores_matches_single():
    """列表/概览入口 get_all_health_scores 走批量路径，结果与单条一致。"""
    c1, r1 = _mk_runtime("all1", session_fail_streak=1, session_fail_total=3)
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_health_scores (runtime_id, health_score, total_tasks, "
                "failed_tasks, completed_tasks, consecutive_failures, failure_rate, "
                "last_status, window_days, updated_at) "
                "VALUES (?, 91.0, 5, 0, 5, 0, 0.0, 'success', 7, ?)",
                (r1, datetime.now(timezone.utc).isoformat()))
            db.commit()
        rows = health_scorer.get_all_health_scores()
        mine = [x for x in rows if x.get("runtime_id") == r1]
        assert len(mine) == 1
        assert mine[0] == health_scorer.get_health_score(r1)
        assert mine[0]["health_score"] == 91.0
        assert mine[0]["session_timeout_streak"] == 1
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM runtime_health_scores WHERE runtime_id=?", (r1,))
            db.commit()
        _cleanup(c1, r1)


def test_active_autopilot_run_reads_agent_task_row():
    """agent_tasks 分支：runtime 域活动任务同样探到并拦触发。"""
    task_id = 777002
    at_id = f"at-6864-{task_id}"
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, issue_id, "
            "status, prompt, created_at, started_at) VALUES (?, 's-6864', 1, ?, "
            "'running', 'p', ?, ?)",
            (at_id, f"{scheduler._AUTOPILOT_ISSUE_ID_PREFIX}{task_id}", now, now))
        db.commit()
    try:
        active = scheduler._active_autopilot_run(task_id)
        assert active["kind"] == "agent_task"
        assert active["id"] == at_id
        assert active["status"] == "running"
        msg = scheduler._active_run_message(active)
        assert "agent 任务" in msg and at_id in msg
        assert "开始于" in msg
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (at_id,))
            db.commit()


def test_active_autopilot_run_degrades_on_probe_error(monkeypatch):
    """探测异常 fail-open 返回空（交回派发侧库级单飞，不阻断触发）。"""
    def _boom(*args, **kwargs):
        raise RuntimeError("runtime dsn unavailable")
    monkeypatch.setattr(scheduler, "_rt_cursor_for", _boom)
    assert scheduler._active_autopilot_run(777003) == {}


def test_active_autopilot_run_reads_execution_row():
    """库级判据：未终态执行行会被探到，终态行不拦。"""
    task_id = 777001
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO autopilot_executions (task_id, status, started_at, created_at, agent_type) "
            "VALUES (?, 'running', ?, ?, 'agent')", (task_id, now, now))
        eid = c.lastrowid
        db.commit()
    try:
        active = scheduler._active_autopilot_run(task_id)
        assert active["kind"] == "execution"
        assert active["id"] == eid
        assert active["status"] == "running"
        assert "执行记录" in scheduler._active_run_message(active)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE autopilot_executions SET status='success' WHERE id=?", (eid,))
            db.commit()
        assert scheduler._active_autopilot_run(task_id) == {}
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM autopilot_executions WHERE id=?", (eid,))
            db.commit()
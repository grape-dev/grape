"""Issue #7159：心跳存活零有效进展的执法闭环。

覆盖验收：
- 心跳存活但零有效进展到**时间下限**（enforce_max）后任务侧自动回收重派，重派用尽收口
  failed(no_progress)；巡查次数不构成提前执法的加速器（长构建/长工具在窗口内不被误杀）；
- 回收重派保留 pool_tag/pool_agent_type（场景节点引擎绑定不丢），并发重复调用不重复重派；
- 事件侧与任务侧共用同一执法到期判据，心跳存活只在未到期时豁免；
- 引擎无关：codearts/opencode/atomcode 同一场景同一结论。

全部用例走真实 sweeper（scheduler._sweep_no_progress_tasks / cleanup 的活跃探针）+ 真实
测试库，不桩判据；时间用 now_epoch 推进，心跳按巡查时刻重写（等价 worker 的周期心跳）。
"""
import json
import os
import sys
import time
from datetime import datetime, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from src.domains.runtime.engine import liveness as lv  # noqa: E402
from src.domains.runtime.engine import scheduler  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

_RK = "gitcode:issue7159/stall-enforcement"
_RT = 71591
_SEQ = 97159
_ENGINES = ("codearts", "opencode", "atomcode")

_ENV_KEYS = (
    "RUNTIME_NO_PROGRESS_TIMEOUT", "RUNTIME_NO_PROGRESS_RETRIES",
    "RUNTIME_NO_PROGRESS_ENABLED", "RUNTIME_NO_PROGRESS_REPEAT_STEPS",
    "NO_PROGRESS_ENFORCE_MAX_SECONDS", "NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS",
    "NO_PROGRESS_TOOL_IN_FLIGHT_MAX_SECONDS", "RUNTIME_STALE_WINDOW",
    "RUNTIME_HEARTBEAT_INTERVAL", "LIVENESS_PROGRESS_STALL_SECONDS",
    "LIVENESS_HEARTBEAT_STALL_SECONDS", "HEARTBEAT_ENFORCE_AFTER",
)


def _wipe():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM task_messages WHERE task_id LIKE 't_i7159_%'", ()),
            ("DELETE FROM agent_tasks WHERE id LIKE 't_i7159_%'", ()),
            ("DELETE FROM events WHERE seq >= ? AND seq < ?", (_SEQ, _SEQ + 100)),
            ("DELETE FROM agent_runtimes WHERE id=?", (_RT,)),
        ):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        db.commit()


@pytest.fixture(autouse=True)
def _clean_7159(monkeypatch):
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    _wipe()
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "600")
    yield
    _wipe()


def _iso_at(epoch):
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat()


def _seed_runtime(busy=1, last_seen_at=None, engine="codearts"):
    with db_lock:
        c = db.cursor()
        cols = [r[1] for r in c.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
        for col, ddl in (("busy_slots", "INTEGER DEFAULT 0"),
                         ("max_concurrent", "INTEGER DEFAULT 4"),
                         ("worker_version", "TEXT DEFAULT ''")):
            if col not in cols:
                c.execute(f"ALTER TABLE agent_runtimes ADD COLUMN {col} {ddl}")
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (_RT,))
        c.execute(
            "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, installed, "
            "busy_slots, max_concurrent, last_seen_at, worker_version) "
            "VALUES (?,?,?, 'online',1,1,?,4,?,'')",
            (_RT, f"{engine}-worker-ecs-grape-wo-0003", 0, busy,
             _iso_at(last_seen_at if last_seen_at is not None else time.time())))
        db.commit()


def _seed_task(tid, seq, *, started_at, engine="codearts", pool_tag="pool-a",
               pool_agent_type="coding", agent_type="coding", errors=None):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, event_seq, skill, "
            "pool_tag, pool_agent_type, engine_name_snapshot, started_at, errors) "
            "VALUES (?,?,?,?,?, 'autopilot_event','running','x','','{}','{}',?, 'coding',?,?,?,?,?)",
            (tid, "sess-" + tid, _RT, _RK, agent_type, seq, pool_tag, pool_agent_type,
             engine, _iso_at(started_at),
             json.dumps(errors) if errors is not None else None))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?, 'autopilot_event','coding','running','A2A: → coding','')", (seq, _RK))
        db.commit()


def _append_msg(tid, typ, at, tool="", input_json="{}"):
    """追加一条执行流消息（不清历史）——按巡查时刻重写心跳即模拟 worker 周期心跳。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO task_messages (task_id, seq, type, tool, input_json, content, created_at) "
            "VALUES (?, (SELECT COALESCE(MAX(seq),0)+1 FROM task_messages WHERE task_id=?), "
            "?, ?, ?, 'x', ?)",
            (tid, tid, typ, tool, input_json, _iso_at(at)))
        db.commit()


def _task_row(tid):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, started_at, errors, pool_tag, pool_agent_type, attempts "
            "FROM agent_tasks WHERE id=?", (tid,)).fetchone()


def _event_status(seq):
    with db_lock:
        row = db.cursor().execute("SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
    return row[0] if row else None


def _codes(raw):
    try:
        return [e.get("error_code") for e in json.loads(raw or "[]") if isinstance(e, dict)]
    except Exception:
        return []


def _diag(raw, code):
    try:
        for e in json.loads(raw or "[]"):
            if isinstance(e, dict) and e.get("error_code") == code:
                return e
    except Exception:
        pass
    return None


def _sweep(now):
    return scheduler._sweep_no_progress_tasks(now_epoch=float(now))


# ── 判据：时间下限，不是巡查次数 ───────────────────────────────────────

def test_enforcement_is_time_bound_not_stall_count():
    """QA 实测的回归点：阈值 600、有效进展已冻结 720s 的判据不得到期——下限是 1800s。"""
    now = 1_000_000.0
    r = lv.enforcement_due(now_epoch=now, since_epoch=now - 900, threshold=600,
                           last_effective_progress_at=now - 720)
    assert r["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
    assert r["due"] is False

    r = lv.enforcement_due(now_epoch=now, since_epoch=now - 2400, threshold=600,
                           last_effective_progress_at=now - 1799)
    assert r["due"] is False

    r = lv.enforcement_due(now_epoch=now, since_epoch=now - 2400, threshold=600,
                           last_effective_progress_at=now - 1800)
    assert r["due"] is True
    assert r["trigger"] == lv.ENFORCE_TRIGGER_MAX_SECONDS
    assert r["enforce_max_sec"] == 1800


def test_enforce_max_env_is_floored_at_threshold(monkeypatch):
    """env 覆盖不得把下限压到阈值以下（压到阈值以下等于阈值一到就执法）。"""
    assert lv.enforcement_max_seconds(600) == 1800
    monkeypatch.setenv("NO_PROGRESS_ENFORCE_MAX_SECONDS", "300")
    assert lv.enforcement_max_seconds(600) == 600
    monkeypatch.setenv("NO_PROGRESS_ENFORCE_MAX_SECONDS", "5000")
    assert lv.enforcement_max_seconds(600) == 5000


def test_enforce_max_floor_is_configured_threshold_not_the_stale_window():
    """心跳 stale 窗收紧的是判据窗口，不是执法下限：阈值 3600 时下限仍是 3600。

    以 stale（~90s）为基数会把下限压回 1800：阈值本身在 1800 以上的任务会在自己的合法
    静默里被执法，等于阈值一到就判死。
    """
    now = 1_000_000.0
    r = lv.enforcement_due(now_epoch=now, since_epoch=now - 4000, threshold=90,
                           enforce_floor_seconds=3600,
                           last_effective_progress_at=now - 2000)
    assert r["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
    assert r["enforce_max_sec"] == 3600
    assert r["due"] is False


def test_tool_in_flight_is_not_due_even_beyond_its_progress_window():
    """工具有回执前引擎在等命令：在飞上限内不算 stalled，更不到期（长命令不误杀）。"""
    now = 1_000_000.0
    r = lv.enforcement_due(now_epoch=now, since_epoch=now - 2400, threshold=600,
                           last_activity_at=now - 5,
                           last_effective_progress_at=now - 2000,
                           tool_open_since=now - 2000)
    assert r["progress_verdict"] == lv.PROGRESS_VERDICT_TOOL_RUNNING
    assert r["due"] is False


# ── 任务侧：下限之前不打扰，下限之后重派 ──────────────────────────────

def test_long_build_heartbeat_alive_not_reclaimed_before_enforce_max(monkeypatch):
    """15 分钟长构建（心跳存活、零有效进展）在时间下限前必须保持 running。

    阈值 600 远早于下限 1800：判据早在 900s 就判 stalled，执法仍不得进场。
    """
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
    t0 = time.time()
    tid, seq = "t_i7159_long_build", _SEQ + 1
    _seed_runtime(last_seen_at=t0)
    _seed_task(tid, seq, started_at=t0 - 1100)
    _append_msg(tid, "tool_use", t0 - 900, tool="Bash")   # 长命令在飞，此后无任何产出

    # 有效进展 900s→1790s：阈值早已越过，下限未到 → 一轮都不执法
    for delta in (0, 360, 890):
        _append_msg(tid, "heartbeat", t0 + delta - 5)
        assert _sweep(t0 + delta) == 0
        assert _task_row(tid)[0] == "running"
    assert "NO_PROGRESS_REQUEUE" not in _codes(_task_row(tid)[2])
    assert "NO_PROGRESS_FAILED" not in _codes(_task_row(tid)[2])

    # 越过下限 1800s：确认轮次先行，下一轮才真正回炉
    _append_msg(tid, "heartbeat", t0 + 910 - 5)
    assert _sweep(t0 + 910) == 0
    row = _task_row(tid)
    assert row[0] == "running"
    assert _diag(row[2], "NO_PROGRESS_HEARTBEAT_ALIVE") is not None

    _append_msg(tid, "heartbeat", t0 + 970 - 5)
    assert _sweep(t0 + 970) == 1
    assert _task_row(tid)[0] == "queued"


def test_heartbeat_alive_zero_progress_requeued_at_enforce_max(monkeypatch):
    """心跳存活、有效进展超下限 → 回收重派，引擎绑定保留、事件同事务回炉。"""
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
    t0 = time.time()
    tid, seq = "t_i7159_ceiling", _SEQ + 2
    _seed_runtime(last_seen_at=t0)
    _seed_task(tid, seq, started_at=t0 - 2400, pool_tag="pool-codearts-a",
               pool_agent_type="codearts")
    _append_msg(tid, "tool_use", t0 - 1900, tool="Bash")
    _append_msg(tid, "heartbeat", t0 - 5)

    assert _sweep(t0) == 0                       # 确认轮次（diagnostic only）
    _append_msg(tid, "heartbeat", t0 + 60 - 5)
    assert _sweep(t0 + 60) == 1

    row = _task_row(tid)
    assert row[0] == "queued"
    assert row[1] is None                        # 旧执行代次被 superseded
    assert row[3] == "pool-codearts-a"           # 引擎绑定不丢
    assert row[4] == "codearts"
    diag = _diag(row[2], "NO_PROGRESS_REQUEUE")
    assert diag is not None
    assert diag.get("enforce_trigger") == lv.ENFORCE_TRIGGER_MAX_SECONDS
    assert diag.get("heartbeat_alive") is True   # 回收依据是「心跳在、进展没了」
    assert diag.get("task_heartbeat_age") is not None
    assert _event_status(seq) == "pending"


def test_requeue_is_cas_idempotent(monkeypatch):
    """同一旧执行代次重复调用只重派一次（并发/重复扫描不产生重复任务）。"""
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
    t0 = time.time()
    tid, seq = "t_i7159_cas", _SEQ + 3
    _seed_runtime(last_seen_at=t0)
    _seed_task(tid, seq, started_at=t0 - 2400)
    _append_msg(tid, "tool_use", t0 - 1900, tool="Bash")
    _append_msg(tid, "heartbeat", t0 - 5)
    with db_lock:
        old_started = db.cursor().execute(
            "SELECT started_at FROM agent_tasks WHERE id=?", (tid,)).fetchone()[0]

    assert _sweep(t0) == 0
    _append_msg(tid, "heartbeat", t0 + 60 - 5)
    assert _sweep(t0 + 60) == 1
    first = _task_row(tid)
    assert first[0] == "queued"

    assert scheduler._requeue_no_progress(
        tid, old_started, {"error_code": "NO_PROGRESS_REQUEUE"}) is False
    second = _task_row(tid)
    assert second[0] == "queued"
    assert second[5] == first[5]                 # attempts 未被重复累加


def test_finalize_after_requeue_budget_exhausted(monkeypatch):
    """重派预算用尽 → 收口 failed(reason=heartbeat_alive_no_progress)，事件同事务收敛。"""
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "0")
    t0 = time.time()
    tid, seq = "t_i7159_finalize", _SEQ + 4
    _seed_runtime(last_seen_at=t0)
    _seed_task(tid, seq, started_at=t0 - 2400)
    _append_msg(tid, "text", t0 - 1900)
    _append_msg(tid, "heartbeat", t0 - 5)

    assert _sweep(t0) == 0
    _append_msg(tid, "heartbeat", t0 + 60 - 5)
    assert _sweep(t0 + 60) == 0

    row = _task_row(tid)
    assert row[0] == "failed"
    final = _diag(row[2], "NO_PROGRESS_FAILED")
    assert final is not None
    assert final.get("root_cause") == "no_progress_heartbeat_alive"
    assert final.get("reason") == "heartbeat_alive_no_progress"
    assert _event_status(seq) in ("failed", "completed")


def test_heartbeat_stale_window_does_not_lower_enforce_floor(monkeypatch):
    """阈值 3600（长任务）时下限也是 3600：心跳 stale 窗（~90s）不得把下限压回 1800。"""
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "3600")
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
    t0 = time.time()
    tid, seq = "t_i7159_floor_cfg", _SEQ + 6
    _seed_runtime(last_seen_at=t0)
    _seed_task(tid, seq, started_at=t0 - 4000)
    _append_msg(tid, "text", t0 - 2000)          # 有效进展冻结 2000s
    _append_msg(tid, "heartbeat", t0 - 5)

    assert _sweep(t0) == 0
    row = _task_row(tid)
    assert row[0] == "running"
    assert "NO_PROGRESS_HEARTBEAT_ALIVE" not in _codes(row[2])
    assert "NO_PROGRESS_REQUEUE" not in _codes(row[2])


def test_repeated_steps_final_reason_stays_repeated_step_while_heartbeat_alive(monkeypatch):
    """心跳存活时指纹重复步（8×同 tool+同入参）的终态 reason 仍是 repeated_step。

    同一条件在重派诊断里已经是 repeated_step；终态若按「心跳存活」改写为
    heartbeat_alive_no_progress，同一任务的收口依据会出现两套口径。
    """
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "0")
    t0 = time.time()
    tid, seq = "t_i7159_repeated", _SEQ + 7
    _seed_runtime(last_seen_at=t0)
    _seed_task(tid, seq, started_at=t0 - 1200)
    for i in range(8):
        _append_msg(tid, "tool_use", t0 - (7 - i) * 60 - 30, tool="Bash",
                    input_json='{"cmd": "pytest -q"}')
    _append_msg(tid, "heartbeat", t0 - 5)

    assert _sweep(t0) == 0
    row = _task_row(tid)
    assert row[0] == "failed"
    final = _diag(row[2], "NO_PROGRESS_FAILED")
    assert final is not None
    assert final.get("reason") == "repeated_step"
    assert final.get("repeats") == 8


def test_disabled_does_not_enforce(monkeypatch):
    """no_progress 关闭时只留诊断：不重派、不收口。"""
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_ENABLED", "false")
    t0 = time.time()
    tid, seq = "t_i7159_disabled", _SEQ + 5
    _seed_runtime(last_seen_at=t0)
    _seed_task(tid, seq, started_at=t0 - 2400)
    _append_msg(tid, "text", t0 - 1900)
    for delta in (0, 60, 120):
        _append_msg(tid, "heartbeat", t0 + delta - 5)
        assert _sweep(t0 + delta) == 0
    row = _task_row(tid)
    assert row[0] == "running"
    assert "NO_PROGRESS_DISABLED" in _codes(row[2])
    assert "NO_PROGRESS_REQUEUE" not in _codes(row[2])


@pytest.mark.parametrize("engine", _ENGINES)
def test_enforcement_is_engine_agnostic(monkeypatch, engine):
    """codearts/opencode/atomcode 同一场景同一结论：判据不看引擎名。"""
    monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
    t0 = time.time()
    tid, seq = f"t_i7159_engine_{engine}", _SEQ + 30 + _ENGINES.index(engine)
    _seed_runtime(last_seen_at=t0, engine=engine)
    _seed_task(tid, seq, started_at=t0 - 2400, engine=engine)
    _append_msg(tid, "tool_use", t0 - 1900, tool="Bash")
    _append_msg(tid, "heartbeat", t0 - 5)

    assert _sweep(t0) == 0
    _append_msg(tid, "heartbeat", t0 + 60 - 5)
    assert _sweep(t0 + 60) == 1
    row = _task_row(tid)
    assert row[0] == "queued"
    assert _diag(row[2], "NO_PROGRESS_REQUEUE").get("enforce_trigger") == \
        lv.ENFORCE_TRIGGER_MAX_SECONDS


# ── 事件侧：同一判据 ──────────────────────────────────────────────────

def _seed_pending_task(tid, seq, started_at, msgs):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, event_seq, skill, "
            "started_at) VALUES (?,?,?,?, 'issue', 'a2a_event', 'pending_self_report', "
            "'x', '', '{}', '{}', ?, 'issue', ?)",
            (tid, "sess-" + tid, _RT, _RK, seq, _iso_at(started_at)))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?,?,'issue','running','A2A: → issue','')", (seq, _RK, "a2a_event"))
        db.commit()
    for typ, at in msgs:
        _append_msg(tid, typ, at)


def _live(seq):
    from src.domains.runtime.engine.cleanup import _pending_self_report_live_seqs
    with db_lock:
        return _pending_self_report_live_seqs(db.cursor(), [seq])


def test_event_side_within_enforce_window_is_live():
    """未到下限 → 心跳存活照旧算活跃（与任务侧豁免窗一致）。"""
    t0 = time.time()
    seq = _SEQ + 20
    _seed_runtime(last_seen_at=t0)
    _seed_pending_task("t_i7159_ev_within", seq, t0 - 900,
                       [("text", t0 - 900), ("heartbeat", t0 - 30)])
    assert _live(seq) == {seq}


def test_event_side_beyond_enforce_window_is_not_live():
    """心跳存活但零有效进展超下限 → 不再无限期豁免。"""
    t0 = time.time()
    seq = _SEQ + 21
    _seed_runtime(last_seen_at=t0)
    _seed_pending_task("t_i7159_ev_ceiling", seq, t0 - 2400,
                       [("text", t0 - 1900), ("heartbeat", t0 - 30)])
    assert _live(seq) == set()


def test_event_side_tool_in_flight_is_live():
    """工具在飞（长命令）到在飞上限前仍算活跃：不能只按无效进展时长判死。"""
    t0 = time.time()
    seq = _SEQ + 22
    _seed_runtime(last_seen_at=t0)
    _seed_pending_task("t_i7159_ev_tool", seq, t0 - 2400,
                       [("tool_use", t0 - 2000), ("heartbeat", t0 - 30)])
    assert _live(seq) == {seq}
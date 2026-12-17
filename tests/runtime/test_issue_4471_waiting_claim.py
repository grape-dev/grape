"""Issue #4471：等待段扫描、串行留痕、判死开关、事件时长校正、排队体检原语。

事故形状：任务创建后 65.9 分钟未被认领，900s/600s 两条超时口径都没有触发、
事件层零进展信号。本用例覆盖新增扫描器的四条路径：
  * 只告警（默认）：WARN 标记 + 幂等（同一任务只发一次）；
  * 阈值分支：waiting_claim 900s / claimed_no_session 600s；
  * 同会话串行占槽：只留痕、不告警、不判死（#3635 合法形态）；
  * 判死开关：WAITING_CLAIM_FAIL_ENABLED=1 时收敛 failed + 事件终态。
另覆盖终态收口把 events.started_at 校正为任务启动时刻（与 duration 同源）。
"""
from datetime import datetime, timedelta, timezone
import contextlib

import pytest

from src.kernel.session_manager import db, db_lock
from src.kernel.task_states import ACTIVE_TASK_STATUSES, SLOT_OCCUPYING_TASK_STATUSES
from src.domains.runtime.engine import waiting_claim as wc
from src.domains.runtime import public as rt_public

REPO = "gitcode:grape-dev/grape"
REPO_ALERT = "gitcode:grape-dev/grape-alert-4471"
SEQ_BASE = 447101


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_4471%'")
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_4471%'")
        c.execute(f"DELETE FROM events WHERE seq BETWEEN {SEQ_BASE} AND {SEQ_BASE + 20}")
        c.execute("DELETE FROM agent_runtimes WHERE id IN (447101, 447102, 447103, "
                  "447201, 447202)")
        c.execute("DELETE FROM runtime_credentials WHERE id IN (447201, 447202)")
        db.commit()


def _mk_task(tid: str, *, status: str = "queued", seconds_ago: float = 1000,
             started_at: str = "", runtime_session_id: str = "",
             issue_session_id: str = "", runtime_id: int = 0,
             event_seq: int = 0, repo_key: str = REPO,
             serial_wait_since: str = "", agent_session_id: str = ""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, agent_session_id, runtime_id, "
            "event_seq, repo_key, agent_type, pool_tag, pool_agent_type, event_type, "
            "status, prompt, cwd, created_at, started_at, runtime_session_id, "
            "issue_session_id, serial_wait_since, errors) "
            "VALUES (?,?,?,?,?,?,?,?,'a2a_event',?,'x','',?,?,?,?,?,'')",
            (tid, agent_session_id or f"sess-{tid}", runtime_id, event_seq, repo_key,
             "coding", "coding", "coding", status, _iso(seconds_ago),
             started_at or None, runtime_session_id, issue_session_id,
             serial_wait_since or None))
        db.commit()


def _mk_event(seq: int, *, created_seconds_ago: float = 1000, status: str = "running"):
    with db_lock:
        c = db.cursor()
        _created = _iso(created_seconds_ago)
        c.execute(
            "INSERT OR REPLACE INTO events (seq, repo_key, issue_id, event_type, "
            "agent_type, status, created_at, started_at, duration) "
            "VALUES (?,?,?,?,?,?,?,?,NULL)",
            (seq, REPO, "#4471", "a2a_event", "coding", status, _created, _created))
        db.commit()


def _task_row(tid: str):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, errors, completed_at, exit_code FROM agent_tasks "
                  "WHERE id=?", (tid,))
        return c.fetchone()


def _event_row(seq: int):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, started_at, duration, exit_code FROM events WHERE seq=?",
                  (seq,))
        return c.fetchone()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _sweep(tids, **kw):
    kw.setdefault("min_age_seconds", 120)
    return wc.sweep_waiting_claim_once(task_ids=list(tids), **kw)


# ── 1. 默认只告警 + 幂等 ───────────────────────────────────────────────────────

def test_sweep_emits_signal_once_and_keeps_task_queued():
    _mk_task("t_4471_a", status="queued", seconds_ago=1000)
    assert _sweep(["t_4471_a"]) == 1
    row = _task_row("t_4471_a")
    assert row[0] == "queued"                      # 默认不判死
    assert wc.SIGNAL_MARKER + "waiting_claim" in (row[1] or "")
    assert "waited_seconds=1000" in row[1]
    # 第二轮：幂等标记存在 → 不再发信号
    assert _sweep(["t_4471_a"]) == 0


def test_sweep_below_threshold_no_signal():
    _mk_task("t_4471_b", status="queued", seconds_ago=500)
    assert _sweep(["t_4471_b"]) == 0
    assert wc.SIGNAL_MARKER not in (_task_row("t_4471_b")[1] or "")


def test_sweep_skips_started_tasks():
    _mk_task("t_4471_c", status="running", seconds_ago=5000, started_at=_iso(4000))
    assert _sweep(["t_4471_c"]) == 0


# ── 2. claimed_no_session 600s 口径 ───────────────────────────────────────────

def test_claimed_without_session_breaches_at_600s():
    _mk_task("t_4471_d", status="dispatched", seconds_ago=700,
             runtime_session_id="", runtime_id=447101)
    assert _sweep(["t_4471_d"]) == 1
    assert (wc.SIGNAL_MARKER + "claimed_no_session") in (_task_row("t_4471_d")[1] or "")


def test_claimed_without_session_under_600s_no_signal():
    _mk_task("t_4471_e", status="dispatched", seconds_ago=500, runtime_session_id="")
    assert _sweep(["t_4471_e"]) == 0


# ── 3. 同会话串行占槽：只留痕，不告警 ────────────────────────────────────────

def test_serial_session_holder_is_annotated_not_alerted():
    _mk_task("t_4471_holder", status="running", seconds_ago=9000,
             started_at=_iso(8000), issue_session_id="iss-4471")
    _mk_task("t_4471_waiter", status="queued", seconds_ago=6000,
             issue_session_id="iss-4471")
    assert _sweep(["t_4471_waiter"]) == 0
    errors = _task_row("t_4471_waiter")[1] or ""
    assert wc.SERIAL_MARKER in errors
    assert wc.SIGNAL_MARKER not in errors


def test_serial_marker_not_rewritten_when_holder_unchanged():
    """CS4-02 回归：同一占槽者的后续扫描轮跳过重复 UPDATE（写放大治理）。

    机制：候选 SQL 排除已带 SERIAL/SIGNAL marker 的行（SIGNAL_MARKER_COND）——已留痕
    任务第二轮起不再进候选集，零读零写；串行留痕的「换 holder 重写」由认领路径
    service._mark_waiting_serialized_session 负责，扫描侧不再重复维护。
    注：首轮留痕会把 serial_wait_since 刷新到墙钟；本用例显式 min_age=0 让每轮都进
    候选判定，验证「已留痕行不进候选集」这一治理本身。
    """
    _mk_task("t_4471_holder", status="running", seconds_ago=9000,
             started_at=_iso(8000), issue_session_id="iss-4471")
    _mk_task("t_4471_waiter", status="queued", seconds_ago=6000,
             issue_session_id="iss-4471")
    assert _sweep(["t_4471_waiter"], min_age_seconds=0) == 0
    before = _task_row("t_4471_waiter")[1] or ""
    assert wc.SERIAL_MARKER in before
    # 第二轮（holder 未变）：已留痕行不进候选集 → errors 逐字不变, 证明零重复读+写
    assert _sweep(["t_4471_waiter"], min_age_seconds=0) == 0
    assert _task_row("t_4471_waiter")[1] == before
    # 已留痕的行即使换占槽者也不再被扫描侧重写（认领路径负责）
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='completed' WHERE id='t_4471_holder'")
        db.commit()
    _mk_task("t_4471_holder2", status="running", seconds_ago=3000,
             started_at=_iso(2000), issue_session_id="iss-4471")
    assert _sweep(["t_4471_waiter"], min_age_seconds=0) == 0
    assert _task_row("t_4471_waiter")[1] == before


def test_sweep_scan_respects_limit():
    """单轮候选行数上限回归（db_lock 持有时长封顶）。

    机制：扫描 SQL 带 ORDER BY created_at LIMIT sweep_limit()；超过上限的任务
    留到下一轮。默认 200, env WAITING_CLAIM_SWEEP_LIMIT 可覆盖。
    """
    import os
    old = os.environ.get("WAITING_CLAIM_SWEEP_LIMIT")
    os.environ["WAITING_CLAIM_SWEEP_LIMIT"] = "2"
    try:
        for i in range(4):
            _mk_task(f"t_4471_lim{i}", status="queued", seconds_ago=3600 + i)
        rows = wc.sweep_waiting_claim_once(task_ids=[], min_age_seconds=120)
        # LIMIT=2 → 本轮只扫 2 行（无兄弟占槽, 4 行都会越阈值发信号, 但只前 2 行）
        assert rows == 2
        left = [f"t_4471_lim{i}" for i in range(4)
                if wc.SIGNAL_MARKER in (_task_row(f"t_4471_lim{i}")[1] or "")]
        assert len(left) == 2
        # 下一轮把剩余行扫完
        os.environ["WAITING_CLAIM_SWEEP_LIMIT"] = "200"
        rows2 = wc.sweep_waiting_claim_once(task_ids=[], min_age_seconds=120)
        assert rows2 == 2
    finally:
        if old is None:
            os.environ.pop("WAITING_CLAIM_SWEEP_LIMIT", None)
        else:
            os.environ["WAITING_CLAIM_SWEEP_LIMIT"] = old


def test_sweep_scan_excludes_already_marked_rows():
    """已信号/已留痕的行不再进候选集, 不占 LIMIT 窗口(旧任务不饿死新任务)。

    机制: 候选 SQL 带 SIGNAL_MARKER_COND 谓词——第二轮同批任务(已全部出信号)
    不会再被扫到; 新任务照常命中。
    """
    for i in range(3):
        _mk_task(f"t_4471_old{i}", status="queued", seconds_ago=3600)
    assert wc.sweep_waiting_claim_once(task_ids=[], min_age_seconds=120) == 3
    # 第二轮: 三行全部已带信号 marker → 候选集为空, 零往返零写
    assert wc.sweep_waiting_claim_once(task_ids=[], min_age_seconds=120) == 0
    # 新任务进来照常被扫到(旧行不占窗口)
    _mk_task("t_4471_new", status="queued", seconds_ago=3600)
    assert wc.sweep_waiting_claim_once(task_ids=[], min_age_seconds=120) == 1
    assert wc.SIGNAL_MARKER in (_task_row("t_4471_new")[1] or "")


def test_serial_holder_falls_back_to_agent_session_id():
    """issue_session_id 为空的任务按 agent_session_id 判串行占槽（#3635 同一把尺子）。"""
    _mk_task("t_4471_ag_holder", status="running", seconds_ago=9000,
             started_at=_iso(8000), agent_session_id="sess-shared-4471")
    _mk_task("t_4471_ag_waiter", status="queued", seconds_ago=6000,
             agent_session_id="sess-shared-4471")
    assert _sweep(["t_4471_ag_waiter"]) == 0
    errors = _task_row("t_4471_ag_waiter")[1] or ""
    assert wc.SERIAL_MARKER in errors
    assert wc.SIGNAL_MARKER not in errors


class _BrokenSerialCursor:
    """占槽兄弟查询（``agent_tasks h`` 自连接）抛错的游标包装：模拟瞬时 DB 错误。"""

    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql, params=()):
        if "FROM agent_tasks h" in sql:
            raise RuntimeError("database is locked")
        return self._cur.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._cur, name)


@contextlib.contextmanager
def _broken_serial_cursor_factory():
    with db_lock:
        yield _BrokenSerialCursor(db.cursor())


def test_serial_probe_error_skips_round_instead_of_failing_task():
    """占槽判定异常 → 本轮跳过（不告警、不判死），而非当作「无兄弟」误报越界。"""
    _mk_task("t_4471_dbdown", status="queued", seconds_ago=1000)
    assert wc.sweep_waiting_claim_once(
        task_ids=["t_4471_dbdown"], cursor_factory=_broken_serial_cursor_factory,
        fail_enabled_override=True, min_age_seconds=120) == 0
    row = _task_row("t_4471_dbdown")
    assert row[0] == "queued"
    assert wc.SIGNAL_MARKER not in (row[1] or "")


# ── 4. 判死开关（默认关，显式打开才收敛）──────────────────────────────────────

def test_fail_switch_converges_task_and_event():
    _mk_event(SEQ_BASE + 1, created_seconds_ago=1000)
    _mk_task("t_4471_f", status="queued", seconds_ago=1000, event_seq=SEQ_BASE + 1)
    assert _sweep(["t_4471_f"], fail_enabled_override=True) == 1
    row = _task_row("t_4471_f")
    assert row[0] == "failed"
    assert "Issue #4471" in (row[1] or "")
    ev = _event_row(SEQ_BASE + 1)
    assert ev[0] == "failed"
    assert ev[3] == 1


def test_fail_switch_default_off(monkeypatch):
    monkeypatch.delenv("WAITING_CLAIM_FAIL_ENABLED", raising=False)
    assert wc.fail_enabled() is False
    _mk_task("t_4471_g", status="queued", seconds_ago=1000)
    assert _sweep(["t_4471_g"]) == 1
    assert _task_row("t_4471_g")[0] == "queued"


# ── 5. 事件 started_at 校正（duration 同源）────────────────────────────────────

def test_terminal_complete_corrects_event_started_at_to_task_started():
    started = _iso(900)
    _mk_event(SEQ_BASE + 2, created_seconds_ago=1000)
    _mk_task("t_4471_h", status="running", seconds_ago=1000, started_at=started,
             event_seq=SEQ_BASE + 2)
    from src.domains.runtime.event_store import update_event_complete
    update_event_complete(SEQ_BASE + 2, "completed", exit_code=0, duration=900,
                          completed_at=_iso(0), result="done", task_id="t_4471_h")
    ev = _event_row(SEQ_BASE + 2)
    assert ev[0] == "completed"
    assert ev[1] == started                     # 校正为任务启动时刻，不再等于 created_at
    assert ev[2] == 900


def test_terminal_complete_corrects_dispatch_started_at_in_production_formats():
    # 生产写入形态：created_at 走 DDL 默认值（无时区、空格分隔），started_at 走
    # datetime.now(utc).isoformat()（带 +00:00）。两列原串永不相等，校正必须
    # 归一后按时间比较，否则派发时已写入非空的 started_at 不会被校正。
    dispatch_naive = (datetime.now(timezone.utc) - timedelta(seconds=1000)
                      ).strftime("%Y-%m-%d %H:%M:%S")
    dispatch_iso = _iso(1000)
    task_started = _iso(900)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO events (seq, repo_key, issue_id, event_type, "
            "agent_type, status, created_at, started_at, duration) "
            "VALUES (?,?,?,?,?,?,?,?,NULL)",
            (SEQ_BASE + 4, REPO, "#4471", "a2a_event", "coding", "running",
             dispatch_naive, dispatch_iso))
        db.commit()
    _mk_task("t_4471_j", status="running", seconds_ago=1000, started_at=task_started,
             event_seq=SEQ_BASE + 4)
    from src.domains.runtime.event_store import update_event_complete
    update_event_complete(SEQ_BASE + 4, "completed", exit_code=0, duration=900,
                          completed_at=_iso(0), result="done", task_id="t_4471_j")
    ev = _event_row(SEQ_BASE + 4)
    assert ev[1] == task_started                 # 派发时刻被校正为任务真实启动时刻
    assert ev[2] == 900


def test_terminal_complete_keeps_existing_started_at_when_already_distinct():
    task_started = _iso(500)
    event_started = _iso(900)                   # 事件侧已有独立起点（旧实现写入）
    _mk_event(SEQ_BASE + 3, created_seconds_ago=1000)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET started_at=? WHERE seq=?", (event_started, SEQ_BASE + 3))
        db.commit()
    _mk_task("t_4471_i", status="running", seconds_ago=1000, started_at=task_started,
             event_seq=SEQ_BASE + 3)
    from src.domains.runtime.event_store import update_event_complete
    update_event_complete(SEQ_BASE + 3, "completed", exit_code=0, duration=500,
                          completed_at=_iso(0), result="done", task_id="t_4471_i")
    assert _event_row(SEQ_BASE + 3)[1] == event_started


# ── 6. 排队体检原语（等待任务 + 空闲引擎）──────────────────────────────────────

def test_queue_triage_reports_waiting_and_idle_runtime():
    now = datetime.now(timezone.utc).timestamp()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes (id, name, display_name, credential_id, "
            "status, healthy, repo_key) VALUES (447101, 'eng-4471', 'eng-4471', 0, "
            "'online', 1, '')")
        db.commit()
    # 引擎最近一次终态任务完成于 2h 前（空闲），等待任务已排队 20 分钟
    _mk_task("t_4471_done", status="completed", seconds_ago=7200, runtime_id=447101)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET completed_at=? WHERE id='t_4471_done'",
                  (_iso(7200),))
        db.commit()
    _mk_task("t_4471_wait", status="queued", seconds_ago=1200, runtime_id=447101)

    out = rt_public.queue_triage(repo_keys=[REPO], now=now,
                                 wait_threshold_seconds=900, idle_threshold_seconds=900)
    assert out["summary"]["waiting_total"] >= 1
    ids = {w["task_id"] for w in out["waiting"]}
    assert "t_4471_wait" in ids
    wait = next(w for w in out["waiting"] if w["task_id"] == "t_4471_wait")
    assert wait["breached"] is True
    assert wait["queue_wait_seconds"] >= 1100
    assert out["summary"]["idle_runtimes"] >= 1
    assert "t_4471_wait" in out["waiting_while_idle"]


def test_queue_triage_idle_threshold_defaults_to_env_sourced_value():
    """复审 F1/B2 回归：idle 阈值不再写死 900，缺省走同源 env。

    机制：不传 idle_threshold_seconds 时 queue_triage 经 idle_engine_threshold()
    读 WAITING_CLAIM_IDLE_THRESHOLD_SECONDS；env 调低后面板口径必须跟随，显式
    参数仍可覆盖。
    """
    import src.domains.runtime.engine.waiting_claim as wc

    # 未设 env → 缺省 900（与 #3635/#5360 同量级）
    assert wc.idle_threshold_seconds() == 900
    assert rt_public.idle_engine_threshold() == 900

    out = rt_public.queue_triage(repo_keys=[], now=1.0)
    assert out["idle_threshold_seconds"] == 900

    # env 覆盖后面板缺省口径跟随（monkeypatch env 由本函数作用域隔离）
    import os
    old = os.environ.get("WAITING_CLAIM_IDLE_THRESHOLD_SECONDS")
    os.environ["WAITING_CLAIM_IDLE_THRESHOLD_SECONDS"] = "45"
    try:
        assert wc.idle_threshold_seconds() == 45
        out2 = rt_public.queue_triage(repo_keys=[], now=1.0)
        assert out2["idle_threshold_seconds"] == 45
    finally:
        if old is None:
            os.environ.pop("WAITING_CLAIM_IDLE_THRESHOLD_SECONDS", None)
        else:
            os.environ["WAITING_CLAIM_IDLE_THRESHOLD_SECONDS"] = old


@pytest.mark.parametrize("terminal_status", ["timeout_failed", "blocked"])
def test_queue_triage_counts_terminal_vocabulary_for_idle(terminal_status):
    """REQ-D14 回归：最近终态为 timeout_failed/blocked 时引擎仍判空闲。

    kernel 词表的终态含这两项；手写集合漏掉会让 MAX(completed_at) 只落在更早的
    completed 上，或整台引擎被跳过，导致 waiting_while_idle 反向漏报。
    """
    now = datetime.now(timezone.utc).timestamp()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes (id, name, display_name, credential_id, "
            "status, healthy, repo_key) VALUES (447102, 'eng-4471-t', 'eng-4471-t', 0, "
            "'online', 1, '')")
        db.commit()
    _mk_task(f"t_4471_{terminal_status}_done", status=terminal_status,
             seconds_ago=7200, runtime_id=447102)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET completed_at=? WHERE id=?",
                  (_iso(7200), f"t_4471_{terminal_status}_done"))
        db.commit()
    _mk_task(f"t_4471_{terminal_status}_wait", status="queued",
             seconds_ago=1200, runtime_id=447102)

    out = rt_public.queue_triage(repo_keys=[REPO], now=now,
                                 wait_threshold_seconds=900, idle_threshold_seconds=900)
    assert 447102 in {r["runtime_id"] for r in out["idle_runtimes"]}
    assert f"t_4471_{terminal_status}_wait" in out["waiting_while_idle"]


@pytest.mark.parametrize("active_status", list(ACTIVE_TASK_STATUSES))
def test_queue_triage_inflight_follows_shared_slot_vocabulary(active_status):
    """REQ-D14 回归：面板在飞计数与认领侧空槽判定同源（kernel 的占槽集合）。

    queued 尚未占槽，其余活动态都算占槽。面板若另起一套派生（或把 queued 计入），
    有在飞任务的引擎就会被画成空闲，waiting_while_idle 随之误报；本用例按活动态
    词表逐项钉住面板口径。
    """
    now = datetime.now(timezone.utc).timestamp()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes (id, name, display_name, credential_id, "
            "status, healthy, repo_key) VALUES (447103, 'eng-4471-slot', 'eng-4471-slot', 0, "
            "'online', 1, '')")
        db.commit()
    _mk_task("t_4471_slot_done", status="completed", seconds_ago=7200, runtime_id=447103)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET completed_at=? WHERE id='t_4471_slot_done'",
                  (_iso(7200),))
        db.commit()
    _mk_task(f"t_4471_slot_{active_status}", status=active_status,
             seconds_ago=600, runtime_id=447103)

    out = rt_public.queue_triage(repo_keys=[REPO], now=now,
                                 wait_threshold_seconds=900, idle_threshold_seconds=900)
    _idle = {r["runtime_id"] for r in out["idle_runtimes"]}
    if active_status in SLOT_OCCUPYING_TASK_STATUSES:
        assert 447103 not in _idle
    else:
        assert 447103 in _idle


def test_queue_triage_empty_repo_keys_returns_empty():
    out = rt_public.queue_triage(repo_keys=[])
    assert out["waiting"] == [] and out["idle_runtimes"] == []
    assert out["summary"]["waiting_total"] == 0


def test_obs_queue_triage_route_echoes_repo_keys_truncation(monkeypatch):
    """路由层截断可见回归(复审 F1/B2): 可见仓库超过 REPO_KEYS_CAP 时回显标记。

    机制: obs_queue_triage 对超限 keys 截断到 REPO_KEYS_CAP 后调用原语, 响应带
    repo_keys_truncated=True 与 repo_keys_total=原量; 未超限时 False。分页默认值
    与上界同源于 waiting_claim.TRIAGE_LIMIT_{DEFAULT,MAX}。
    """
    from fastapi.testclient import TestClient
    from src.api.deps import require_org_member
    from src.api.main import app
    from src.domains.insight.observability import overview as ovw
    from src.domains.insight.observability.overview import _scope_keys
    from src.domains.runtime.engine import waiting_claim as wc

    user = {"id": "u-4471", "username": "u", "org_id": 0, "org_role": "owner"}
    many = [f"gitcode:org/repo-{i}" for i in range(wc.REPO_KEYS_CAP + 3)]
    app.dependency_overrides[require_org_member] = lambda: user
    try:
        # 路由在函数体内 from-import _scope_keys, 每次 call 时取 overview 模块属性
        monkeypatch.setattr(ovw, "_scope_keys", lambda u, r: many)
        with TestClient(app) as cli:
            resp = cli.get("/api/obs/queue-triage")
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["repo_keys_truncated"] is True
            assert body["repo_keys_total"] == wc.REPO_KEYS_CAP + 3
        monkeypatch.setattr(ovw, "_scope_keys",
                            lambda u, r: many[: wc.REPO_KEYS_CAP])
        with TestClient(app) as cli:
            body = cli.get("/api/obs/queue-triage").json()
            assert body["repo_keys_truncated"] is False
            assert body["repo_keys_total"] == wc.REPO_KEYS_CAP
    finally:
        app.dependency_overrides.pop(require_org_member, None)
        monkeypatch.setattr(ovw, "_scope_keys", _scope_keys)


def test_queue_triage_idle_runtime_visible_only_within_caller_credentials():
    """跨租户可见性：空 repo_key 的引擎只在凭据属于调用者时进入 idle_runtimes。"""
    now = datetime.now(timezone.utc).timestamp()
    with db_lock:
        c = db.cursor()
        for cid, owner in ((447201, "other-user-4471"), (447202, "me-4471")):
            c.execute(
                "INSERT OR REPLACE INTO runtime_credentials (id, token_hash, name, "
                "device_name, scope, owner_name, status) VALUES (?,?,?,?,'user',?,'active')",
                (cid, f"tok-{cid}", f"eng-{cid}", f"eng-{cid}", owner))
            c.execute(
                "INSERT OR REPLACE INTO agent_runtimes (id, name, display_name, credential_id, "
                "status, healthy, repo_key, last_seen_at) VALUES (?,?,?,?,'online',1,'',?)",
                (cid, f"eng-{cid}", f"eng-{cid}", cid, _iso(0)))
        db.commit()
    for cid in (447201, 447202):
        _mk_task(f"t_4471_done_{cid}", status="completed", seconds_ago=7200, runtime_id=cid)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_tasks SET completed_at=? WHERE id=?",
                      (_iso(7200), f"t_4471_done_{cid}"))
            db.commit()

    out = rt_public.queue_triage(repo_keys=[REPO], now=now, uname="me-4471",
                                 personal_org=True, wait_threshold_seconds=900,
                                 idle_threshold_seconds=900)
    ids = {r["runtime_id"] for r in out["idle_runtimes"]}
    assert 447201 not in ids      # 他人凭据下的引擎不因空 repo_key 泄漏
    assert 447202 in ids          # 本人凭据下的引擎照常可见


# ── 7. 告警聚合与 sweeper 同一判据（基线刷新 + 串行豁免 + 阶段分支）─────────────

def _alert_counts(wait_seconds: int = 900, no_session_seconds: int = 600) -> dict:
    return dict(rt_public.alerts_task_waiting_claim(
        _iso(wait_seconds), _iso(no_session_seconds)))


def test_alert_counts_genuine_waiting_claim_breach():
    _mk_task("t_4471_al1", status="queued", seconds_ago=1000, repo_key=REPO_ALERT)
    assert _alert_counts().get(REPO_ALERT) == 1


def test_alert_exempts_serial_session_sibling():
    # 兄弟 running 占槽 → sweeper 判 serial_session（永不告警），告警侧不得误报
    _mk_task("t_4471_alh", status="running", seconds_ago=9000,
             started_at=_iso(8000), issue_session_id="iss-al-4471", repo_key=REPO_ALERT)
    _mk_task("t_4471_alw", status="queued", seconds_ago=6000,
             issue_session_id="iss-al-4471", repo_key=REPO_ALERT)
    assert _alert_counts().get(REPO_ALERT) is None


def test_alert_uses_refreshed_serial_baseline_not_created_at():
    # created_at 很早但 serial_wait_since 刚刷新（回炉/重派/兄弟终态重新计时）
    _mk_task("t_4471_alr", status="queued", seconds_ago=6000,
             serial_wait_since=_iso(100), repo_key=REPO_ALERT)
    assert _alert_counts().get(REPO_ALERT) is None


def test_alert_claimed_no_session_uses_600s_branch_only():
    # dispatched 且无 runtime_session_id → 600s 分支；queued 同等待时长仍在 900s 下界内
    _mk_task("t_4471_ald", status="dispatched", seconds_ago=700,
             runtime_session_id="", repo_key=REPO_ALERT)
    _mk_task("t_4471_alq", status="queued", seconds_ago=700, repo_key=REPO_ALERT)
    assert _alert_counts().get(REPO_ALERT) == 1


def test_waiting_claim_thresholds_share_sweeper_env(monkeypatch):
    monkeypatch.setenv("WAITING_CLAIM_TIMEOUT_SECONDS", "300")
    monkeypatch.setenv("WAITING_CLAIM_NO_SESSION_TIMEOUT_SECONDS", "200")
    assert rt_public.waiting_claim_thresholds() == (300, 200)
    monkeypatch.delenv("WAITING_CLAIM_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("WAITING_CLAIM_NO_SESSION_TIMEOUT_SECONDS", raising=False)
    assert rt_public.waiting_claim_thresholds() == (900, 600)


def test_alert_metric_follows_sweeper_env(monkeypatch):
    # 告警求值必须与 sweeper 同源 env：默认 900s 下 400s 不计，调到 300s 后立即计 1
    from src.domains.insight.observability import alerts as al
    _mk_task("t_4471_alm", status="queued", seconds_ago=400, repo_key=REPO_ALERT)
    monkeypatch.delenv("WAITING_CLAIM_TIMEOUT_SECONDS", raising=False)
    assert al._repo_metrics().get(REPO_ALERT, {}).get("task_waiting_claim", 0.0) == 0.0
    monkeypatch.setenv("WAITING_CLAIM_TIMEOUT_SECONDS", "300")
    assert al._repo_metrics().get(REPO_ALERT, {}).get("task_waiting_claim", 0.0) == 1.0
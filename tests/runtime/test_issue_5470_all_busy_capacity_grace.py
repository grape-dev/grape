"""Issue #5470：all_busy 桶容量宽限。

all_busy（可用引擎全部满载）判死前区分「满载但即将释放」与「容量真不足」：
近 N 秒有终态释放 → 授予一次容量宽限继续等待；否则维持判死并输出容量告警/扩池建议。

覆盖 Spec 验收：
1. 满载但一槽在窗口内释放 → 宽限后成功认领。
2. 真满载且无可释放迹象 → failed 且 reason=all_busy，并输出容量告警/扩池建议。
3. 释放速率读取失败 → 保守回落原判死逻辑。
4. 宽限只授予一次（多轮决策仅一方 claim 标记）。
5. 宽限 marker 未落库 → 拒绝授予并立即判死（fail-closed）。
6. selector 轨与 id 轨复用同一容量宽限决策。
"""
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock  # noqa: E402

SID = "is5470"
EVT_BASE = 54700


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_i5470%'")
            c.execute("DELETE FROM events WHERE seq >= ? AND seq < ?", (EVT_BASE, EVT_BASE + 100))
            c.execute("DELETE FROM agent_runtimes WHERE id >= 54700 AND id < 54800")
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id >= 54700 AND runtime_id < 54800")
            c.execute("DELETE FROM runtime_credentials WHERE id >= 54700 AND id < 54800")
            c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_i5470%'")
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _mk_engine(rid: int, *, tag="all", name=None, cred=0, status="online",
               healthy=1, installed=1, seen=None, max_concurrent=4):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO agent_runtimes "
                  "(id, name, status, healthy, installed, credential_id, last_seen_at, "
                  "busy_slots, max_concurrent, probe_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (rid, name or f"eng-{rid}", status, healthy, installed, cred,
                   seen or _iso(0), 0, max_concurrent, "ok"))
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) "
                  "VALUES (?,?,4,1)", (rid, tag))
        db.commit()


def _mk_task(tid: str, status: str, *, seq=None, ago=0, pool=None, tag="coding",
             source="scene", isid=SID, runtime_id=0):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, status, runtime_id, pool_tag, "
            "pool_engine_ids, pool_engine_source, agent_session_id, issue_session_id, "
            "created_at, agent_type, pool_agent_type, repo_key, event_seq, pending_since, "
            "started_at, errors, attempts, runtime_session_id, prompt, skill_files, "
            "serial_wait_since, no_session_redispatch_count) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, status, runtime_id, tag, json.dumps(pool) if pool else "",
             source, tid + "-sess", isid, _iso(ago), "coding", tag,
             "gitcode:x/5470", seq, None,
             _iso(0) if status in ("running", "dispatched") else None,
             "", 0, "", "test prompt", "{}", None, 0))
        if seq:
            c.execute("INSERT OR REPLACE INTO events (seq, repo_key, event_type, status) "
                      "VALUES (?, 'gitcode:x/5470', 'a2a_event', 'running')", (seq,))
        db.commit()


def _mark_released(tid: str, seconds_ago: float = 5):
    """把占槽任务标记为 completed 并写近窗口 completed_at（模拟一次释放）。"""
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET status='completed', completed_at=? WHERE id=?",
            (_iso(seconds_ago), tid))
        db.commit()


def _row(tid: str):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result_text, errors, runtime_id FROM agent_tasks WHERE id=?",
            (tid,)).fetchone()


def _set_selector(tid: str, tags):
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET pool_selector=? WHERE id=?",
            (json.dumps({"tags": tags}), tid))
        db.commit()


def _healthy(monkeypatch):
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)


# ===== 1. 满载但近窗口有释放 → 一次宽限 → 释放后成功认领 =====

def test_all_busy_with_recent_release_gets_grace_then_claim_succeeds(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.local_claimer as lc

    _healthy(monkeypatch)
    _mk_engine(54701, tag="coding", max_concurrent=1)
    # 近窗口内该引擎刚释放过一个终态任务 → 判为「满载但即将释放」。
    _mk_task("t_i5470_released", "completed", ago=200, tag="coding",
             isid=SID + "-released", runtime_id=54701)
    _mark_released("t_i5470_released", 5)
    _mk_task("t_i5470_hold", "running", ago=5, tag="coding",
             isid=SID + "-hold", runtime_id=54701)
    _mk_task("t_i5470_busy", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[54701], tag="coding", seq=EVT_BASE + 1, isid=SID + "-busy")

    _wake_calls = []
    monkeypatch.setattr(lc, "request_claim_now",
                        lambda: _wake_calls.append(1) or True, raising=False)

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid = _row("t_i5470_busy")
    assert status == "queued", f"满载但近窗口有释放应先给一次容量宽限，实际 {status}"
    assert svc._ALL_BUSY_GRACE_MARKER in (errors or ""), (
        f"必须持久化 all_busy 宽限标记，实际 errors={errors!r}")
    assert _wake_calls, "授予容量宽限时应主动触发 claim 拉取"

    # 槽位释放后应能正常认领。
    _mark_released("t_i5470_hold", 0)
    got = svc.claim_by_tag("coding", 54701)
    assert got and got["id"] == "t_i5470_busy", f"宽限后释放应能认领，实际 {got!r}"
    assert _row("t_i5470_busy")[0] == "running"


# ===== 2. 真满载且无释放迹象 → failed + 容量告警 =====

def test_all_busy_without_release_fails_with_capacity_alert(monkeypatch, caplog):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    _mk_engine(54702, tag="coding", max_concurrent=1)
    _mk_task("t_i5470_hold2", "running", ago=5, tag="coding",
             isid=SID + "-hold2", runtime_id=54702)
    _mk_task("t_i5470_short", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[54702], tag="coding", seq=EVT_BASE + 2, isid=SID + "-short")

    with caplog.at_level(logging.WARNING):
        svc._check_stale_queued_tasks()

    status, _rt, errors, _rid = _row("t_i5470_short")
    assert status == "failed", f"真容量不足应判死，实际 {status}"
    assert "all_busy" in (errors or ""), f"原因应保留 all_busy，实际 {errors!r}"
    assert svc._ALL_BUSY_GRACE_MARKER not in (errors or ""), (
        "无释放迹象不得授予宽限标记")
    assert "capacity exhausted" in caplog.text and "扩池" in caplog.text, (
        f"真容量不足应输出容量告警/扩池建议，日志={caplog.text[-400:]!r}")
    # 告警需含池 tag、引擎实占/max、近窗口释放计数（不只文案）。
    assert "pool_tag=coding" in caplog.text, f"告警缺池 tag，日志={caplog.text[-400:]!r}"
    assert "active=1/max=1" in caplog.text, f"告警缺实占/max，日志={caplog.text[-400:]!r}"
    assert "recent_release(30s)=0" in caplog.text, (
        f"告警缺释放计数，日志={caplog.text[-400:]!r}")


# ===== 3. 释放速率读取失败 → 保守回落既有判死逻辑 =====

def test_release_rate_read_failure_falls_back_to_fail(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    monkeypatch.setattr(svc, "_recent_release_count", lambda *a, **kw: None)
    _mk_engine(54703, tag="coding", max_concurrent=1)
    _mk_task("t_i5470_hold3", "running", ago=5, tag="coding",
             isid=SID + "-hold3", runtime_id=54703)
    _mk_task("t_i5470_rd", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[54703], tag="coding", seq=EVT_BASE + 3, isid=SID + "-rd")

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid = _row("t_i5470_rd")
    assert status == "failed", f"释放速率读取失败应保守判死，实际 {status}"
    assert "all_busy" in (errors or ""), f"原因应保留 all_busy，实际 {errors!r}"
    assert svc._ALL_BUSY_GRACE_MARKER not in (errors or ""), "读失败不得授予宽限"


# ===== 4. 宽限只授予一次（多轮决策仅一次 mark） =====

def test_grace_granted_only_once_across_decisions(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _mk_engine(54704, tag="coding", max_concurrent=1)
    _mk_task("t_i5470_released4", "completed", ago=200, tag="coding",
             isid=SID + "-released4", runtime_id=54704)
    _mark_released("t_i5470_released4", 5)
    _mk_task("t_i5470_once", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[54704], tag="coding", seq=EVT_BASE + 4, isid=SID + "-once")

    with db_lock:
        c = db.cursor()
        r1, _ = svc._all_busy_grace_decision(c, "t_i5470_once", [54704], "id")
        r2, _ = svc._all_busy_grace_decision(c, "t_i5470_once", [54704], "id")

    assert r1 == "granted", f"首次命中应授予宽限，实际 {r1}"
    assert r2 == "waiting", f"已授予后应等待而非重复授予，实际 {r2}"
    errors = _row("t_i5470_once")[2] or ""
    assert errors.count(svc._ALL_BUSY_GRACE_MARKER) == 1, (
        f"宽限标记只应写一次，实际 errors={errors!r}")


# ===== 5. marker 未落库 → 拒绝授予并立即判死（fail-closed） =====

def test_marker_not_persisted_refuses_grant_and_fails(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.queue_starve as qs

    _healthy(monkeypatch)
    monkeypatch.setattr(qs, "append_diag", lambda raw, diag: raw or "")
    _mk_engine(54705, tag="coding", max_concurrent=1)
    _mk_task("t_i5470_released5", "completed", ago=200, tag="coding",
             isid=SID + "-released5", runtime_id=54705)
    _mark_released("t_i5470_released5", 5)
    _mk_task("t_i5470_hold5", "running", ago=5, tag="coding",
             isid=SID + "-hold5", runtime_id=54705)
    _mk_task("t_i5470_np", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[54705], tag="coding", seq=EVT_BASE + 5, isid=SID + "-np")

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid = _row("t_i5470_np")
    assert status == "failed", f"marker 未落库应 fail-closed 立即判死，实际 {status}"
    assert svc._ALL_BUSY_GRACE_MARKER not in (errors or ""), "拒绝授予不得写标记"


# ===== 6. selector 轨复用同一容量宽限决策 =====

def test_selector_track_all_busy_gets_capacity_grace(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.engine_select as es

    _healthy(monkeypatch)
    monkeypatch.setattr(es, "selector_enqueue_failure_reason", lambda *a, **kw: "")
    monkeypatch.setattr(svc, "_check_pool_selector_reachable", lambda *a, **kw: True)
    _mk_engine(54706, tag="coding", max_concurrent=1)
    _mk_task("t_i5470_sel_released", "completed", ago=200, tag="coding",
             isid=SID + "-sel-released", runtime_id=54706)
    _mark_released("t_i5470_sel_released", 5)
    _mk_task("t_i5470_sel_hold", "running", ago=5, tag="coding",
             isid=SID + "-sel-hold", runtime_id=54706)
    _mk_task("t_i5470_sel", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=None, isid=SID + "-sel")
    _set_selector("t_i5470_sel", ["coding"])

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid = _row("t_i5470_sel")
    assert status == "queued", f"selector 轨满载但近窗口有释放应先宽限，实际 {status}"
    assert svc._ALL_BUSY_GRACE_MARKER in (errors or ""), (
        f"selector 容量宽限必须留标记，实际 errors={errors!r}")

# ===== 7. 终态集合复用单源 TASK_TERMINAL_STATUSES（timeout_failed / blocked 也算释放） =====

def _mark_terminal(tid: str, status: str, seconds_ago: float = 5):
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET status=?, completed_at=? WHERE id=?",
            (status, _iso(seconds_ago), tid))
        db.commit()


@pytest.mark.parametrize("terminal_status", ["timeout_failed", "blocked"])
def test_terminal_statuses_timeout_failed_and_blocked_count_as_release(monkeypatch, terminal_status):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    _mk_engine(54707, tag="coding", max_concurrent=1)
    _mk_task("t_i5470_term_released", "running", ago=200, tag="coding",
             isid=SID + "-term-released", runtime_id=54707)
    _mark_terminal("t_i5470_term_released", terminal_status, 5)
    _mk_task("t_i5470_term_hold", "running", ago=5, tag="coding",
             isid=SID + "-term-hold", runtime_id=54707)
    _mk_task("t_i5470_term_busy", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[54707], tag="coding", seq=EVT_BASE + 7, isid=SID + "-term-busy")

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid = _row("t_i5470_term_busy")
    assert status == "queued", (
        f"{terminal_status} 释放也在终态单源内，应授予宽限而非判死，实际 {status}")
    assert svc._ALL_BUSY_GRACE_MARKER in (errors or ""), (
        f"{terminal_status} 释放应算入释放速率并授予宽限，errors={errors!r}")


# ===== 8. 宽限到期仍满载 → 判死 + 容量告警（exhausted） =====

def _set_errors(tid: str, errors: str):
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET errors=? WHERE id=?", (errors, tid))
        db.commit()


def test_grace_exhausted_fails_with_capacity_alert(monkeypatch, caplog):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    _mk_engine(54708, tag="coding", max_concurrent=1)
    _mk_task("t_i5470_hold8", "running", ago=5, tag="coding",
             isid=SID + "-hold8", runtime_id=54708)
    _mk_task("t_i5470_exh", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[54708], tag="coding", seq=EVT_BASE + 8, isid=SID + "-exh")
    # 已授予宽限，但授予时间已超过宽限窗口 → exhausted。
    _old = (datetime.now(timezone.utc)
            - timedelta(seconds=svc._ALL_BUSY_GRACE_SECONDS + 5)).isoformat()
    _set_errors("t_i5470_exh", f"{svc._ALL_BUSY_GRACE_MARKER}{_old} [all_busy_grace] id")

    with caplog.at_level(logging.WARNING):
        svc._check_stale_queued_tasks()

    status, _rt, errors, _rid = _row("t_i5470_exh")
    assert status == "failed", f"宽限到期仍满载应判死，实际 {status}"
    assert svc._ALL_BUSY_GRACE_EXHAUSTED_NOTE in (errors or ""), (
        f"判死原因应写明宽限用尽，errors={errors!r}")
    assert "capacity exhausted" in caplog.text, f"宽限用尽也应输出容量告警，{caplog.text[-400:]!r}"


# ===== 9. selector 轨真容量不足 → 判死 + 容量告警 =====

def test_selector_track_no_release_fails_with_capacity_alert(monkeypatch, caplog):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.engine_select as es

    _healthy(monkeypatch)
    monkeypatch.setattr(es, "selector_enqueue_failure_reason", lambda *a, **kw: "")
    monkeypatch.setattr(svc, "_check_pool_selector_reachable", lambda *a, **kw: True)
    _mk_engine(54709, tag="coding", max_concurrent=1)
    _mk_task("t_i5470_sel_hold2", "running", ago=5, tag="coding",
             isid=SID + "-sel-hold2", runtime_id=54709)
    _mk_task("t_i5470_sel_dead", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60, pool=None, isid=SID + "-sel-dead")
    _set_selector("t_i5470_sel_dead", ["coding"])

    with caplog.at_level(logging.WARNING):
        svc._check_stale_queued_tasks()

    status, _rt, errors, _rid = _row("t_i5470_sel_dead")
    assert status == "failed", f"selector 轨真容量不足应判死，实际 {status}"
    assert svc._ALL_BUSY_CAPACITY_SHORTAGE_NOTE in (errors or ""), (
        f"selector 轨判死应写容量不足说明，errors={errors!r}")
    assert "capacity exhausted" in caplog.text and "pool_tag=coding" in caplog.text, (
        f"selector 轨应输出含池 tag 的容量告警，{caplog.text[-400:]!r}")


# ===== 10. selector 轨释放速率读失败 → 保守回落判死 =====

def test_selector_track_read_failure_falls_back(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.engine_select as es

    _healthy(monkeypatch)
    monkeypatch.setattr(es, "selector_enqueue_failure_reason", lambda *a, **kw: "")
    monkeypatch.setattr(svc, "_check_pool_selector_reachable", lambda *a, **kw: True)
    monkeypatch.setattr(svc, "_recent_release_count", lambda *a, **kw: None)
    _mk_engine(54710, tag="coding", max_concurrent=1)
    _mk_task("t_i5470_sel_hold3", "running", ago=5, tag="coding",
             isid=SID + "-sel-hold3", runtime_id=54710)
    _mk_task("t_i5470_sel_rd", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60, pool=None, isid=SID + "-sel-rd")
    _set_selector("t_i5470_sel_rd", ["coding"])

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid = _row("t_i5470_sel_rd")
    assert status == "failed", f"selector 释放速率读失败应保守判死，实际 {status}"
    assert svc._ALL_BUSY_GRACE_MARKER not in (errors or ""), "读失败不得授予宽限"


# ===== 11. 并发双主控：marker 缺省谓词保证只有一方写入成功 =====

def test_concurrent_double_grant_only_one_wins(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _mk_engine(54711, tag="coding", max_concurrent=1)
    _mk_task("t_i5470_conc", "queued", ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[54711], tag="coding", seq=EVT_BASE + 11, isid=SID + "-conc")

    with db_lock:
        c1 = db.cursor()
        c2 = db.cursor()
        # 模拟两个主控在写入前都读到「无 marker」的旧 errors。
        stale = svc._read_task_errors(c1, "t_i5470_conc")
        r1 = svc._grant_all_busy_grace(c1, "t_i5470_conc", "id", stale, 3)
        r2 = svc._grant_all_busy_grace(c2, "t_i5470_conc", "id", stale, 3)
        assert r1 is True, "先写者应成功授予"
        assert r2 is False, "后写者应被 marker 缺省谓词挡住，不得重复授予"
        # 落败主控复判应得 waiting（而非误判死）。
        d, _ = svc._all_busy_grace_decision(c2, "t_i5470_conc", [54711], "id")
        assert d == "waiting", f"并发落败方应等待，实际 {d}"
    errors = _row("t_i5470_conc")[2] or ""
    assert errors.count(svc._ALL_BUSY_GRACE_MARKER) == 1, (
        f"并发只应留下一个 marker，实际 {errors!r}")


# ===== 12. 回炉后新排队 episode：旧 marker 过期，可再获一轮宽限 =====

def test_stale_marker_from_previous_episode_allows_new_grace(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _mk_engine(54712, tag="coding", max_concurrent=1)
    _mk_task("t_i5470_released12", "completed", ago=200, tag="coding",
             isid=SID + "-released12", runtime_id=54712)
    _mark_released("t_i5470_released12", 5)
    _mk_task("t_i5470_ep", "queued", ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[54712], tag="coding", seq=EVT_BASE + 12, isid=SID + "-ep")
    _set_errors("t_i5470_ep", f"{svc._ALL_BUSY_GRACE_MARKER}{_iso(600)} [all_busy_grace] id")
    # serial_wait_since 晚于旧 marker → 视为上一轮排队遗留，本轮应可重新授予。
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET serial_wait_since=? WHERE id=?", (_iso(10), "t_i5470_ep"))
        db.commit()

    with db_lock:
        d, _ = svc._all_busy_grace_decision(c=db.cursor(), task_id="t_i5470_ep",
                                            engine_ids=[54712], track="id")
    assert d == "granted", f"新排队 episode 应可再获一轮宽限，实际 {d}"
    errors = _row("t_i5470_ep")[2] or ""
    assert errors.count(svc._ALL_BUSY_GRACE_MARKER) == 1, (
        f"授予新宽限时应清理旧 marker，仅留一个，实际 {errors!r}")

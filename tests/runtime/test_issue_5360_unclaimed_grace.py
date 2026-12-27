"""Issue #5360：900s 排队超时误判（池内引擎空闲但 claimer 暂未拉取）。

覆盖 Spec 验收：
1. 空闲但 claimer 暂未拉取 → 硬窗口命中 unclaimed 先给一次宽限并主动触发 claim
   拉取，宽限内可被正常认领。
2. 真无 claimer → 宽限用尽后 failed，原因明确（已复查/宽限次数）。
3. all_busy 等非 unclaimed 判死不宽限、不覆盖既有口径。
4. selector 轨与 id 轨同语义（unclaimed 宽限一次，广播池用尽后回队/挑单；all_busy 不宽限）。
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock

SID = "is5360"
EVT_BASE = 53600


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_i5360%'")
            c.execute("DELETE FROM events WHERE seq >= ? AND seq < ?", (EVT_BASE, EVT_BASE + 100))
            c.execute("DELETE FROM agent_runtimes WHERE id >= 53600 AND id < 53700")
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id >= 53600 AND runtime_id < 53700")
            c.execute("DELETE FROM runtime_credentials WHERE id >= 53600 AND id < 53700")
            c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_i5360%'")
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
             "gitcode:x/5360", seq, None,
             _iso(0) if status in ("running", "dispatched") else None,
             "", 0, "", "test prompt", "{}", None, 0))
        if seq:
            c.execute("INSERT OR REPLACE INTO events (seq, repo_key, event_type, status) "
                      "VALUES (?, 'gitcode:x/5360', 'a2a_event', 'running')", (seq,))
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



def test_idle_engine_unclaimed_gets_one_grace_then_claim_succeeds(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.local_claimer as lc

    _healthy(monkeypatch)
    _mk_engine(53601, tag="coding")
    _mk_task("t_i5360_claim", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[53601], tag="coding", seq=EVT_BASE + 1)

    _wake_calls = []
    monkeypatch.setattr(lc, "request_claim_now",
                        lambda: _wake_calls.append(1) or True, raising=False)

    svc._check_stale_queued_tasks()

    status, _rt, errors, rid = _row("t_i5360_claim")
    assert status == "queued", f"补偿投递阶段任务应保持 queued，实际 {status}"
    assert int(rid or 0) == 0
    assert _wake_calls, "补偿投递时必须定向唤醒目标引擎"
    _wakes = lc.take_directed_wake([53601])
    assert _wakes and _wakes[0]["task_id"] == "t_i5360_claim", (
        f"应向目标引擎投递 bound claim 身份，实际 {_wakes!r}")
    got = svc.claim_by_tag("coding", 53601,
                           expected_task_id=_wakes[0]["task_id"],
                           expected_event_seq=_wakes[0]["event_seq"])
    assert got and got["id"] == "t_i5360_claim", f"目标引擎应能按身份认领，实际 {got!r}"
    assert _row("t_i5360_claim")[0] == "running", "认领后应转 running 进入执行通道"


# ===== 2. 定向池真无 claimer → 宽限用尽后 failed 且原因明确 =====
# 广播池 unclaimed 宽限用尽由回队退避/服务端挑单接管；定向池（runtime_id>0）维持
# 宽限一次用尽即判死的口径。

def test_grace_exhausted_without_claimer_fails_with_clear_reason(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    monkeypatch.setattr(svc, "_SERVER_CLAIM_COMPENSATION_ENABLED", False, raising=False)
    _mk_engine(53602, tag="coding")
    _mk_task("t_i5360_dead", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[53602], tag="coding", seq=EVT_BASE + 2, runtime_id=53602)

    svc._check_stale_queued_tasks()
    assert _row("t_i5360_dead")[0] == "queued", "首次硬窗口命中应授予一次宽限"

    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid = _row("t_i5360_dead")
    assert status == "failed", f"宽限用尽仍无人认领应判死，实际 {status}"
    assert "未被认领" in (errors or ""), f"文案应为未被认领，实际 {errors!r}"
    assert "Issue #5360" in (errors or ""), (
        f"判死原因必须说明已复查/宽限，实际 {errors!r}")
    assert "[unclaimed_grace]" in (errors or "") and "exhausted" in (errors or ""), (
        f"用尽态必须保留两态可辨标记，实际 {errors!r}")



def test_all_busy_not_graced_and_fails_immediately(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    _mk_engine(53603, tag="coding", max_concurrent=1)
    _mk_task("t_i5360_hold", "running", ago=5, tag="coding",
             isid=SID + "-busy-holder", runtime_id=53603)
    _mk_task("t_i5360_busy", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[53603], tag="coding", seq=EVT_BASE + 3, isid=SID + "-busy")

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid = _row("t_i5360_busy")
    assert status == "failed", f"all_busy 不得宽限，应直接判死，实际 {status}"
    assert "all_busy" in (errors or ""), f"原因应保留 all_busy 分类，实际 {errors!r}"
    assert svc._UNCLAIMED_GRACE_MARKER not in (errors or ""), (
        "all_busy 不适用宽限，不得写宽限标记")


# ===== 4. selector 轨同语义：可达先宽限，广播池用尽后回队 =====

def test_selector_track_gets_one_grace_then_requeues(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.engine_select as es

    _healthy(monkeypatch)
    monkeypatch.setattr(svc, "_SERVER_CLAIM_COMPENSATION_ENABLED", False, raising=False)
    monkeypatch.setattr(es, "selector_enqueue_failure_reason", lambda *a, **kw: "")
    monkeypatch.setattr(svc, "_check_pool_selector_reachable", lambda *a, **kw: True)
    _mk_engine(53604, tag="coding")

    _mk_task("t_i5360_sel", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=None, isid=SID + "-sel")
    _set_selector("t_i5360_sel", ["coding"])

    svc._check_stale_queued_tasks()
    status, _rt, errors, _rid = _row("t_i5360_sel")
    assert status == "queued", f"selector 可达时应先宽限一次，实际 {status}"
    assert svc._UNCLAIMED_GRACE_MARKER in (errors or ""), (
        f"selector 宽限必须留标记，实际 errors={errors!r}")

    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    svc._check_stale_queued_tasks()
    status, _rt, errors, _rid = _row("t_i5360_sel")
    assert status == "queued", f"selector 广播池宽限用尽应回队而非判死，实际 {status}"
    assert "unclaimed_requeue=1;" in (errors or ""), (
        f"selector 回队必须记录计数，实际 errors={errors!r}")
    assert "[unclaimed_grace]" in (errors or ""), (
        f"selector 回队必须记录 trace，实际 errors={errors!r}")


# ===== 4b. 定向 selector 池宽限用尽仍按既有口径判死 =====

def test_directed_selector_track_still_fails_when_grace_exhausted(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.engine_select as es

    _healthy(monkeypatch)
    monkeypatch.setattr(es, "selector_enqueue_failure_reason", lambda *a, **kw: "")
    monkeypatch.setattr(svc, "_check_pool_selector_reachable", lambda *a, **kw: True)
    _mk_engine(53606, tag="coding")

    _mk_task("t_i5360_sel_dead", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=None, isid=SID + "-sel-dead", runtime_id=53606)
    _set_selector("t_i5360_sel_dead", ["coding"])

    svc._check_stale_queued_tasks()
    assert _row("t_i5360_sel_dead")[0] == "queued"

    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    svc._check_stale_queued_tasks()
    status, _rt, errors, _rid = _row("t_i5360_sel_dead")
    assert status == "failed", f"定向 selector 池宽限用尽应判死，实际 {status}"
    assert "SELECTOR_UNCLAIMED" in (errors or ""), (
        f"selector 安全网文案缺失，实际 errors={errors!r}")
    assert "Issue #5360" in (errors or ""), (
        f"selector 判死原因必须说明已复查/宽限，实际 errors={errors!r}")



def test_selector_track_all_busy_not_graced_and_fails_immediately(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.engine_select as es

    _healthy(monkeypatch)
    monkeypatch.setattr(es, "selector_enqueue_failure_reason", lambda *a, **kw: "")
    monkeypatch.setattr(svc, "_check_pool_selector_reachable", lambda *a, **kw: True)
    _mk_engine(53605, tag="coding", max_concurrent=1)
    _mk_task("t_i5360_sel_busy_hold", "running", ago=5, tag="coding",
             isid=SID + "-sel-busy-holder", runtime_id=53605)
    _mk_task("t_i5360_sel_busy", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=None, isid=SID + "-sel-busy")
    _set_selector("t_i5360_sel_busy", ["coding"])

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid = _row("t_i5360_sel_busy")
    assert status == "failed", f"selector all_busy 不得宽限，应直接判死，实际 {status}"
    assert svc._UNCLAIMED_GRACE_MARKER not in (errors or ""), (
        "selector all_busy 不适用宽限，不得写宽限标记")


def test_append_diag_keeps_marker_when_plain_text_near_limit():
    from src.domains.runtime.engine import queue_starve as qs

    raw = "x" * (qs._MAX_ERRORS_TEXT - 10)
    diag = "unclaimed_grace_at=2026-12-03T15:00:00+00:00 [unclaimed_grace] id 轨"
    out = qs.append_diag(raw, diag)

    assert len(out) <= qs._MAX_ERRORS_TEXT
    assert "unclaimed_grace_at=" in out, f"新 marker 被截断丢弃，out 尾部={out[-80:]!r}"


def test_request_claim_now_reports_delivery(monkeypatch):
    import src.domains.runtime.engine.local_claimer as lc

    monkeypatch.setattr(lc, "_WAKE_LOOP", None)
    monkeypatch.setattr(lc, "_WAKE_EVENT", None)
    assert lc.request_claim_now() is False, "无循环时不得谎报已投递"

    class _Loop:
        def __init__(self):
            self.called = 0

        def call_soon_threadsafe(self, fn):
            self.called += 1
            fn()

    loop = _Loop()
    monkeypatch.setattr(lc, "_WAKE_LOOP", loop)
    monkeypatch.setattr(lc, "_WAKE_EVENT", type("E", (), {"set": lambda self: None})())
    assert lc.request_claim_now() is True, "投递成功应返回 True"
    assert loop.called == 1

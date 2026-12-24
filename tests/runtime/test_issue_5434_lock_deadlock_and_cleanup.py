"""Issue #5434：worker 持锁派发跨线程自死锁 + 90 天清理全表扫冻结。

覆盖验收项：
- `_dispatch_emit` 在调用方已持 db_lock 时同线程执行（tid 一致），未持锁才进线程池；
- handoff 同步投递总超时兜底抛 `A2ADispatchTimeout`（不回退 legacy 二次派发）；
- 排队事件派发超时回滚为 queued（`_requeue_queued_event`）；
- 调用方持锁时终态 drain 卸载到后台线程（不在持锁线程内联派发）；
- task_messages 90 天清理默认停用，可经环境变量恢复。
"""
import asyncio
import threading
import time

import pytest

import src.api.pipeline_executor as px
import src.domains.runtime.a2a_dispatch as a2a
from src.domains.runtime.engine import table_maintenance as tm


def test_enqueue_lock_aware_runs_same_thread_when_lock_held(monkeypatch):
    """调用方持 db_lock → 同线程执行，避免线程池跨线程回取同一把 RLock。"""
    from src.kernel.session_manager import db_lock

    seen = []

    def _fake_enqueue(*a, **kw):
        seen.append(threading.get_ident())
        return {"task_id": "t1"}

    monkeypatch.setattr(px, "_enqueue_via_pipeline", _fake_enqueue)

    with db_lock:
        threading_ident = threading.get_ident()
        result = asyncio.run(px._enqueue_lock_aware("repo", 1))
    assert result == {"task_id": "t1"}
    assert seen == [threading_ident], "持锁时必须同线程执行，不得下沉线程池"


def test_enqueue_lock_aware_uses_threadpool_when_no_lock(monkeypatch):
    """未持锁 → 维持线程池执行（不阻塞事件循环）。"""
    seen = []

    def _fake_enqueue(*a, **kw):
        seen.append(threading.get_ident())
        return {"task_id": "t2"}

    monkeypatch.setattr(px, "_enqueue_via_pipeline", _fake_enqueue)
    main_ident = threading.get_ident()
    result = asyncio.run(px._enqueue_lock_aware("repo", 2))
    assert result == {"task_id": "t2"}
    assert seen and seen[0] != main_ident


def test_run_handoff_emit_bounded_raises_on_timeout(monkeypatch):
    monkeypatch.setenv("GRAPE_A2A_DISPATCH_TIMEOUT", "0.05")

    class _SlowBus:
        async def emit(self, event):
            await asyncio.sleep(0.5)

    with pytest.raises(a2a.A2ADispatchTimeout):
        a2a._run_handoff_emit_bounded(_SlowBus(), object())


def test_run_a2a_dispatch_propagates_timeout_not_fallback(monkeypatch):
    """超时是「未确认派发」，必须抛出而非回退 legacy 再派一次。"""
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline.is_plugin_mode", lambda: True)
    monkeypatch.setattr(
        "src.domains.runtime.engine.service.get_execution_mode", lambda: "remote")

    def _boom(*a, **kw):
        raise a2a.A2ADispatchTimeout("boom")

    monkeypatch.setattr(a2a, "_run_handoff_emit_bounded", _boom)
    with pytest.raises(a2a.A2ADispatchTimeout):
        a2a.run_a2a_dispatch("gitcode:owner/repo", 0, "coding", {}, issue_number="")


def test_requeue_queued_event_rolls_running_back_to_queued():
    import json

    from src.domains.runtime.event_store import append_event
    from src.domains.runtime.pipeline.event_pipeline import _requeue_queued_event
    from src.kernel.session_manager import db, db_lock

    repo = "gitcode:owner/repo"
    seq = append_event(
        repo_key=repo, event_type="a2a_event", title="A2A: coding",
        issue_id="#5434", source="a2a", agent_type="coding",
        summary="requeue-test", payload={"issue_number": "5434"},
        status="running")
    assert seq > 0

    assert _requeue_queued_event(seq, "dispatch timeout", backoff_seconds=1) is True

    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, payload FROM events WHERE seq=?", (seq,))
        status, payload_raw = c.fetchone()
    assert status == "queued"
    payload = json.loads(payload_raw or "{}")
    assert payload.get("_requeue_reason") == "dispatch timeout"
    assert payload.get("_not_before")


def test_drain_hook_defers_when_caller_holds_lock(monkeypatch):
    """终态 drain 在调用方持锁时不得内联执行（会压在锁内/自死锁）。"""
    import src.domains.runtime.event_store as es
    from src.kernel.session_manager import db_lock

    seen = []
    done = threading.Event()

    def _fake_drain(seq):
        seen.append((seq, threading.get_ident(), threading.current_thread().name))
        done.set()

    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline.drain_queued_a2a", _fake_drain)

    with db_lock:
        main_ident = threading.get_ident()
        es._drain_a2a_queue_after_terminal(5434)

    assert done.wait(timeout=5), "后台 drain 未被调度"
    assert seen[0][1] != main_ident, "持锁时 drain 必须卸载到后台线程，不得内联"
    assert seen[0][2].startswith("a2a-drain")


def test_task_messages_cleanup_disabled_by_default(monkeypatch):
    monkeypatch.delenv("GRAPE_TASK_MESSAGES_CLEANUP_ENABLED", raising=False)

    def _boom():
        raise AssertionError("disabled 时不得触碰数据库")

    monkeypatch.setattr(tm, "_db_pair", lambda _d: _boom())
    assert tm.task_messages_cleanup_enabled() is False
    assert tm.cleanup_old_task_messages() == 0


def test_task_messages_cleanup_env_enables(monkeypatch):
    monkeypatch.setenv("GRAPE_TASK_MESSAGES_CLEANUP_ENABLED", "1")
    assert tm.task_messages_cleanup_enabled() is True

# ---------------------------------------------------------------------------
# Issue #5434 复审：_not_before 退避统一校验 / 幂等判据 / deferred 失败回滚
# ---------------------------------------------------------------------------

def _clean_repo(repo: str) -> None:
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        for _sql in (
            "DELETE FROM agent_tasks WHERE repo_key=?",
            "DELETE FROM events WHERE repo_key=?",
            "DELETE FROM event_active_guard WHERE repo_key=?",
        ):
            try:
                c.execute(_sql, (repo,))
            except Exception:
                pass
        db.commit()


def _insert_materialized_task(repo: str, seq: int, agent: str = "coding") -> None:
    """写入一条以 queued 事件 seq 为 event_seq 的 agent_tasks（模拟派发已开始）。"""
    import uuid

    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "repo_key, agent_type, prompt, status) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("task-" + uuid.uuid4().hex, "sess-5434", 1, int(seq),
             repo, agent, "test", "queued"))
        db.commit()


def _event_row(seq: int):
    import json as _json

    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT status, payload FROM events WHERE seq=?", (int(seq),)).fetchone()
    if not row:
        return None, {}
    try:
        payload = _json.loads(row[1] or "{}")
    except Exception:
        payload = {}
    return row[0], payload


def _make_due(seq: int) -> None:
    import json as _json
    from datetime import datetime, timedelta, timezone

    from src.kernel.session_manager import db, db_lock

    status, payload = _event_row(seq)
    payload["_not_before"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET payload=? WHERE seq=?",
                  (_json.dumps(payload, ensure_ascii=False), int(seq)))
        db.commit()


def test_claim_respects_not_before_backoff_then_dispatches(monkeypatch):
    """带 blocking_seqs 的普通排队事件也必须等 `_not_before` 到期才可 claim。"""
    from datetime import datetime, timedelta, timezone

    from src.domains.runtime.event_store import append_event
    from src.domains.runtime.pipeline.event_pipeline import drain_queued_a2a

    repo = "gitcode:owner/backoff-5434"
    _clean_repo(repo)
    prior = append_event(
        repo_key=repo, event_type="issue_updated", title="prior", issue_id="#5434",
        status="completed")
    future = (datetime.now(timezone.utc) + timedelta(seconds=300)).isoformat()
    qseq = append_event(
        repo_key=repo, event_type="a2a_event", title="A2A: coding", issue_id="#5434",
        source="a2a", agent_type="coding", status="queued",
        payload={"issue_number": "5434", "_not_before": future,
                 "_a2a_queue": {"blocking_seqs": [prior],
                                "evt": {"issue_number": "5434"}}})

    seen = []

    def _fake_dispatch(repo_key, seq, agent, evt, **kw):
        seen.append(seq)
        return {"status": "ok", "seq": seq, "agent": agent}

    monkeypatch.setattr("src.domains.runtime.a2a_dispatch.run_a2a_dispatch", _fake_dispatch)

    assert drain_queued_a2a(prior) == [], "未到期的 _not_before 不得被 drain 派发"
    assert seen == []
    status, payload = _event_row(qseq)
    assert status == "queued", "未到期事件应保持 queued"
    assert payload.get("_not_before") == future

    _make_due(qseq)
    out = drain_queued_a2a(prior)
    assert out == [qseq]
    assert seen == [qseq], "到期后应由同一次 drain 补派"


def test_requeue_skips_when_dispatch_already_materialized():
    """超时只取消 wait_for；agent_tasks 已存在 = 派发已开始，不得回滚二次派发。"""
    from src.domains.runtime.event_store import append_event
    from src.domains.runtime.pipeline.event_pipeline import _requeue_queued_event

    repo = "gitcode:owner/materialized-5434"
    _clean_repo(repo)
    seq = append_event(
        repo_key=repo, event_type="a2a_event", title="A2A: coding", issue_id="#5434",
        source="a2a", agent_type="coding", status="running",
        payload={"issue_number": "5434"})
    _insert_materialized_task(repo, seq)

    assert _requeue_queued_event(seq, "dispatch timeout") is False
    status, _ = _event_row(seq)
    assert status == "running", "已物化派发的事件必须保持 running，不能回滚为 queued"


def test_deferred_handoff_failure_requeues_running_event():
    """deferred handoff 投递失败必须回滚 queued，不能留 running 空洞。"""
    from src.domains.runtime.event_store import append_event

    repo = "gitcode:owner/deferred-5434"
    _clean_repo(repo)
    seq = append_event(
        repo_key=repo, event_type="a2a_event", title="A2A: coding", issue_id="#5434",
        source="a2a", agent_type="coding", status="running",
        payload={"issue_number": "5434"})

    class _BadBus:
        async def emit(self, event):
            raise RuntimeError("deferred boom")

    a2a._emit_handoff_deferred(_BadBus(), object(), seq)
    deadline = time.time() + 5
    status = "running"
    while time.time() < deadline:
        status, payload = _event_row(seq)
        if status == "queued":
            break
        time.sleep(0.05)
    assert status == "queued", "deferred 投递失败后事件应被回滚为 queued"
    assert payload.get("_not_before"), "回滚必须带退避时间，避免忙循环"


def test_lock_aware_dispatch_releases_lock_fast_no_watchdog_hit(monkeypatch):
    """验收 1：持锁派发在同一线程重入，1s 内释放且看门狗无 held>5s。"""
    from src.kernel import db_lock_metrics as metrics
    from src.kernel.session_manager import db_lock

    monkeypatch.setenv("DB_LOCK_WATCHDOG_HOLD_S", "5")
    monkeypatch.setattr(metrics, "_WATCHDOG_REPORTED", {})

    def _fake_enqueue(*a, **kw):
        with db_lock:  # 同线程 RLock 重入，不得跨线程等锁
            pass
        return {"task_id": "t-lock"}

    monkeypatch.setattr(px, "_enqueue_via_pipeline", _fake_enqueue)

    started = time.perf_counter()
    with db_lock:
        asyncio.run(px._enqueue_lock_aware("repo", 1))
        held = time.perf_counter() - started
        hits = metrics.watchdog_scan(now=time.perf_counter())
    elapsed = time.perf_counter() - started

    assert elapsed < 1.0, f"持锁派发应 1s 内完成/释放，实际 {elapsed:.3f}s"
    assert held < 1.0
    assert hits == [], f"看门狗不应报告 held>5s，实际 {hits}"


def test_lock_aware_dispatch_stress_no_acquire_timeout(monkeypatch):
    """验收 3：20 条 × 3 轮持锁派发不出现 db_lock acquire timeout（同线程重入）。"""
    from src.kernel.session_manager import db_lock

    calls = []

    def _fake_enqueue(*a, **kw):
        with db_lock:
            calls.append(1)
        return {"task_id": "t-stress"}

    monkeypatch.setattr(px, "_enqueue_via_pipeline", _fake_enqueue)

    started = time.perf_counter()
    for _round in range(3):
        with db_lock:
            for _i in range(20):
                asyncio.run(px._enqueue_lock_aware("repo", _i))
    elapsed = time.perf_counter() - started

    assert len(calls) == 60, "20 条 × 3 轮全部应完成派发"
    assert elapsed < 10.0, f"持锁派发不得因等锁超时，实际 {elapsed:.3f}s"


def test_drain_clears_queue_and_keeps_handoff_count(monkeypatch):
    """验收 5：drain 后排队清零、交棒次数等于入队条数（不降不重）。"""
    from src.domains.runtime.event_store import append_event
    from src.domains.runtime.pipeline.event_pipeline import drain_queued_a2a

    repo = "gitcode:owner/drainclear-5434"
    _clean_repo(repo)
    prior = append_event(
        repo_key=repo, event_type="issue_updated", title="prior", issue_id="#5434",
        status="completed")
    qseqs = []
    for i in range(5):
        qseqs.append(append_event(
            repo_key=repo, event_type="a2a_event", title=f"A2A: coding {i}",
            issue_id="#5434", source="a2a", agent_type=f"agent{i}", status="queued",
            payload={"issue_number": "5434",
                     "_a2a_queue": {"blocking_seqs": [prior],
                                    "evt": {"issue_number": "5434"}}}))
    seen = []

    def _fake_dispatch(repo_key, seq, agent, evt, **kw):
        seen.append(seq)
        # 模拟 listener 收敛该事件，释放 stage guard 供同批下一条 claim。
        from src.domains.runtime.event_store import update_event_complete
        update_event_complete(seq, "completed", result="ok")
        return {"status": "ok", "seq": seq, "agent": agent}

    monkeypatch.setattr("src.domains.runtime.a2a_dispatch.run_a2a_dispatch", _fake_dispatch)

    dispatched = drain_queued_a2a(prior)
    assert sorted(dispatched) == sorted(qseqs), "drain 应派发全部到期排队事件"
    assert sorted(seen) == sorted(qseqs), "交棒次数不得减少/重复"
    statuses = [_event_row(s)[0] for s in qseqs]
    assert all(st != "queued" for st in statuses), "drain 后队列必须清零（无残留 queued）"

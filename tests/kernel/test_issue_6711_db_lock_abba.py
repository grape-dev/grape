"""Issue #6711：全局 session 锁 ↔ runtime 域锁 ABBA 死锁修复与锁序护栏。

事故（prod，2026-12-13，master-002）：``bg:webhook_inbox_consume`` 持 runtime
域锁后在 ``_insert_event_row → get_org_id_by_repo_key`` 里取全局 session 锁；
``/api/a2a`` 持全局锁后在 ``append_guarded_a2a_event → claim_stage_guard`` 里取
runtime 锁——成环互等 4.7h 不自愈，看门狗把两个等待者各自报成「持有者」
（held 逐秒完全相等）。

覆盖：
1. 并发复现两路持锁方向（append_event 与「先持 session 锁再取 runtime 锁」门禁
   方向），修复后两线程限时完成，不得死锁；
2. 锁序断言（``DB_LOCK_ORDER_STRICT=1``）：append_event 全程不得出现跨族嵌套
   acquire；正反两个方向的手工嵌套必须被断言命中；
3. 看门狗归因校正：等待者不再被报成其等待锁的持有者、wait-for 环报
   ``db_lock deadlock``、线程已死的残留持有记录被清理。
"""
from __future__ import annotations

import inspect
import threading
import time

import pytest

from src.kernel import db_lock_metrics as dlm
from src.kernel.config import path_var, request_id_var

REPO_KEY = "gitcode:owner/repo-6711"


class _FakeLog:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, msg, *args, **kwargs):  # noqa: A003
        self.errors.append(msg % args if args else str(msg))

    def warning(self, msg, *args, **kwargs):  # noqa: A003
        self.warnings.append(msg % args if args else str(msg))


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    dlm._STATE.clear()
    dlm._WAITING.clear()
    dlm._CHILD_CACHE.clear()
    with dlm._ORDER_REPORTED_LOCK:
        dlm._ORDER_REPORTED.clear()
    with dlm._DEADLOCK_REPORTED_LOCK:
        dlm._DEADLOCK_REPORTED.clear()
    path_var.set("")
    request_id_var.set("-")
    monkeypatch.setenv(dlm.WATCHDOG_HOLD_ENV, "0.05")
    monkeypatch.setenv(dlm.WATCHDOG_DEDUP_ENV, "60")
    monkeypatch.setenv(dlm.WATCHDOG_PERIOD_ENV, "3600")
    yield
    dlm._STATE.clear()
    dlm._WAITING.clear()
    dlm._CHILD_CACHE.clear()
    with dlm._ORDER_REPORTED_LOCK:
        dlm._ORDER_REPORTED.clear()
    with dlm._DEADLOCK_REPORTED_LOCK:
        dlm._DEADLOCK_REPORTED.clear()
    path_var.set("")
    request_id_var.set("-")


@pytest.fixture
def quiesced_watchdog():
    was_running = dlm.watchdog_running()
    dlm.stop_watchdog()
    try:
        yield
    finally:
        if was_running:
            dlm.start_watchdog()


def _seed_repo_row() -> None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?, 'owner', 'repo-6711', 'owner/repo-6711')", (REPO_KEY,))
        db.commit()


def test_append_event_concurrent_with_session_then_runtime_holder():
    """两路持锁方向并发：append_event 与「持 session 锁→取 runtime 锁」不得死锁。

    门禁线程先持全局 session 锁（模拟 append_guarded_a2a_event 原方向），消费
    线程跑完整 append_event（bg 消费路径）。修复前 append_event 在 runtime 锁内
    取 session 锁 → 与门禁方向成环（ABBA），两线程永久互等。
    """
    from src.kernel.session_manager import db_lock as session_lock
    from src.domains.runtime.event_store import db_lock as rt_lock
    from src.domains.runtime.event_store import append_event
    _seed_repo_row()

    gate_held = threading.Event()
    gate_release = threading.Event()
    gate_done = threading.Event()

    def gate_thread():
        with session_lock:  # 先持全局锁（门禁原方向）
            gate_held.set()
            gate_release.wait(30)
            with rt_lock:  # 再取 runtime 锁（claim_stage_guard 方向）
                pass
        gate_done.set()

    append_result = {}

    def consumer_thread():
        gate_held.wait(30)
        append_result["seq"] = append_event(
            REPO_KEY, "issue_opened", title="#6711 ABBA 回放",
            issue_id="#5", agent_type="issue", summary="ABBA 回放",
            payload={"issue_number": "5"}, status="completed")

    gate = threading.Thread(target=gate_thread, name="gate", daemon=True)
    consumer = threading.Thread(target=consumer_thread, name="bg:webhook_inbox_consume#0#-",
                                daemon=True)
    gate.start()
    consumer.start()
    assert gate_held.wait(5), "门禁线程应先持全局锁"
    time.sleep(0.3)  # 让消费线程推进到等锁点（无论修复前后它都会先撞全局锁持有者）
    gate_release.set()
    consumer.join(20)
    gate.join(20)
    assert not consumer.is_alive(), "消费线程死锁：append_event 在 runtime 锁内等 session 锁"
    assert not gate.is_alive(), "门禁线程死锁"
    assert append_result.get("seq", 0) > 0, f"事件应写入成功：{append_result}"


def test_append_guarded_event_runs_entirely_on_runtime_lock():
    """a2a 原子门禁段（append_guarded_a2a_event）改由 runtime 域锁串起。

    与 append_event 并发跑：全程无跨族嵌套 acquire（STRICT=1 时任何嵌套都会
    在 acquire 处抛 LockOrderViolation）→ 两路均成功返回。
    """
    from src.api.a2a_dispatch_guard import append_guarded_a2a_event
    from src.domains.runtime.event_store import append_event
    _seed_repo_row()

    results = {}

    def guarded_thread():
        results["guarded"] = append_guarded_a2a_event(
            REPO_KEY, "5", "coding", "default",
            title="A2A: coding", summary="A2A: → coding",
            payload={"issue_number": "5", "context": "#6711 回放"},
            actor="tester", status="running",
            context_key="ctx-6711", idempotency_key="idem-6711")

    def plain_thread():
        results["plain"] = append_event(
            REPO_KEY, "issue_updated", title="#6711 并发回放",
            issue_id="#5", agent_type="issue", summary="并发回放",
            payload={"issue_number": "5"}, status="completed")

    threads = [
        threading.Thread(target=guarded_thread, name="a2a-guard", daemon=True),
        threading.Thread(target=plain_thread, name="bg:webhook_inbox_consume#0#-", daemon=True),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
        assert not t.is_alive(), "并发 a2a 门禁与事件写入死锁"
    assert results["guarded"][0] == "ok", results["guarded"]
    assert results["plain"] > 0, results


def test_strict_mode_append_event_never_nests_session_lock(monkeypatch):
    """锁序断言：STRICT=1 下 append_event 全程不得出现跨族嵌套 acquire。

    修复前 append_event 在 runtime 锁内经 get_org_id_by_repo_key 取 session 锁，
    该 acquire 会抛 LockOrderViolation；修复后 org 预取在锁外完成，无嵌套。
    """
    from src.domains.runtime.event_store import append_event
    _seed_repo_row()
    monkeypatch.setenv(dlm.ORDER_STRICT_ENV, "1")
    seq = append_event(
        REPO_KEY, "issue_opened", title="#6711 断言",
        issue_id="#5", agent_type="issue", summary="断言",
        payload={"issue_number": "5"}, status="completed")
    assert seq > 0


def test_order_guard_flags_both_directions(monkeypatch):
    """正反两个方向的手工嵌套都必须被断言命中（global→domain 与 domain→global）。"""
    from src.kernel.owner_db import owner_lock
    from src.kernel.session_manager import db_lock as session_lock
    rt = owner_lock("runtime")
    monkeypatch.setenv(dlm.ORDER_STRICT_ENV, "1")

    with rt:  # 持 domain:runtime 再取 session 锁（事故方向 A）
        with pytest.raises(dlm.LockOrderViolation):
            with session_lock:
                pass  # pragma: no cover - 不应到达
    with session_lock:  # 持 session 再取 domain:runtime（事故方向 B）
        with pytest.raises(dlm.LockOrderViolation):
            with rt:
                pass  # pragma: no cover - 不应到达


def test_lock_order_violation_logged_with_dedup(monkeypatch):
    """非 STRICT 默认只记指标 + WARNING（去重），不打断正常 acquire。"""
    from src.kernel.owner_db import owner_lock
    from src.kernel.session_manager import db_lock as session_lock
    rt = owner_lock("runtime")
    fake = _FakeLog()
    monkeypatch.setattr(dlm, "_log", lambda: fake)
    with rt:
        with session_lock:  # 嵌套被记录，但 acquire 正常完成
            pass
    assert any("db_lock order violation" in m for m in fake.warnings), fake.warnings


def test_insert_event_row_keeps_org_resolution_outside_lock():
    """静态校验：_insert_event_row 体内不再出现 mgmt/org 解析（组织归属由锁外预取传入）。"""
    from src.domains.runtime import event_store as es
    body = inspect.getsource(es._insert_event_row)
    assert "get_org_id_by_repo_key" not in body
    assert "session_manager" not in body
    params = inspect.signature(es._insert_event_row).parameters
    assert "org_id" in params, "org 归属必须显式传入（锁外预取）"


def test_watchdog_annotates_waiter_and_detects_deadlock(monkeypatch, quiesced_watchdog):
    """看门狗归因：等待者带 waiting_on 标注；wait-for 环报 db_lock deadlock。"""
    from src.kernel.owner_db import owner_lock
    from src.kernel.session_manager import db_lock as session_lock
    rt = owner_lock("runtime")
    fake = _FakeLog()
    monkeypatch.setattr(dlm, "_log", lambda: fake)

    t1_acquired = threading.Event()
    t2_acquired = threading.Event()

    def thread1():
        with session_lock:
            t1_acquired.set()
            t2_acquired.wait(10)
            rt.acquire(timeout=5)  # 等 rt（被 thread2 持有）→ 互等成环

    def thread2():
        with rt:
            t2_acquired.set()
            session_lock.acquire(timeout=5)  # 等 session（被 thread1 持有）

    t1 = threading.Thread(target=thread1, name="bg:webhook_inbox_consume#0#-", daemon=True)
    t2 = threading.Thread(target=thread2, name="/api/a2a#7c960131de79", daemon=True)
    t1.start()
    assert t1_acquired.wait(5)
    t2.start()
    assert t2_acquired.wait(5)
    time.sleep(0.2)
    try:
        hits = dlm.watchdog_scan()
    finally:
        t1.join(10)
        t2.join(10)
    assert not t1.is_alive() and not t2.is_alive(), "清理后线程必须可退出"

    t1_hit = next((h for h in hits if "webhook_inbox_consume" in h["owner"]), None)
    t2_hit = next((h for h in hits if "/api/a2a" in h["owner"]), None)
    assert t1_hit, f"thread1 慢持有应上报：{hits}"
    assert t2_hit, f"thread2 慢持有应上报：{hits}"
    # 持有者同时是等待者：归因不再失真——各自带「持有哪些锁 + 在等谁」
    assert t1_hit["waiting_on"] == "domain:runtime", t1_hit
    assert t2_hit["waiting_on"] == "session", t2_hit
    assert "session" in t1_hit["locks"], t1_hit
    assert "domain:runtime" in t2_hit["locks"], t2_hit
    assert any("db_lock deadlock detected" in m for m in fake.errors), fake.errors


def test_waiter_is_not_reported_as_holder_of_the_lock_it_waits():
    """等待者不再被报成其等待锁的持有者（事故里的 holder 归因失真形态）。"""
    from src.kernel.owner_db import owner_lock
    from src.kernel.session_manager import db_lock as session_lock
    rt = owner_lock("runtime")
    release = threading.Event()

    def waiter_thread():
        with rt:
            release.wait(10)

    t = threading.Thread(target=waiter_thread, name="bg:waiter", daemon=True)
    t.start()
    time.sleep(0.2)
    try:
        # rt 被 waiter 持有；主线程等 rt → 它不是 session 锁的持有者，
        # session 锁的 holder 描述不得把主线程（等待者）算进去。
        desc = dlm._current_holder_desc(session_lock)
        assert "bg:waiter" not in desc, desc
        assert desc == "-", desc
        rt_desc = dlm._current_holder_desc(rt)
        assert "bg:waiter" in rt_desc, rt_desc
    finally:
        release.set()
        t.join(10)


def test_watchdog_purges_residual_holder_entry(monkeypatch, quiesced_watchdog):
    """线程已死的持有记录是残留：扫描时清掉并留痕，不再伪装成持有者。"""
    dead = threading.Thread(target=lambda: None, name="bg:ghost", daemon=True)
    dead.start()
    dead.join(5)
    fake = _FakeLog()
    monkeypatch.setattr(dlm, "_log", lambda: fake)
    dlm._STATE[dead.ident] = {
        "owner": "bg:ghost", "rid": "-", "tid": dead.ident,
        "since": time.perf_counter(), "depth": 1,
        "thread": dead, "locks": [], "owners": []}
    hits = dlm.watchdog_scan()
    assert dead.ident not in dlm._STATE, "残留持有记录应被清理"
    assert hits == [], "已死线程不得再被上报为持有者"
    assert any("residual" in m for m in fake.warnings), fake.warnings

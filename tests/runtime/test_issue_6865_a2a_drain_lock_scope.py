"""Issue #6865 R3：`_A2A_DRAIN_LOCK` 临界区收窄的回归断言。

整改前两处入口（`drain_queued_a2a` / `reconcile_queued_a2a`）在非阻塞 acquire 后
**整段持锁**，锁区内还调用 `_claim_and_dispatch_queued` 做远端投递——一条慢投递
就让后续 drain/reconcile 全部跳过或排队。整改后「取数 → 放锁 → 计算 → 派发」，
派发在锁外执行；同 seq 只派发一次由抢占 UPDATE（rowcount==1）兜底。

这里用可注入的 dispatch 探针记录「派发那一刻 drain 锁是否仍被持有」，
断言锁已在派发前释放。
"""
from __future__ import annotations

import json

import src.domains.runtime.pipeline.event_pipeline as ep


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, sql, params=()):  # noqa: D401 - sqlite cursor seam
        pass

    def fetchone(self):
        return ("gitcode:o/r", "#6865", "coding")

    def fetchall(self):
        return self._rows


class _FakeDB:
    def __init__(self, rows):
        self._cursor = _FakeCursor(rows)

    def cursor(self):
        return self._cursor


def _queued_row(qseq=500, prior=499):
    payload = json.dumps({"_a2a_queue": {"blocking_seqs": [prior]}})
    return (qseq, "gitcode:o/r", "qa", "#6865", payload)


def _install_dispatch_probe(monkeypatch):
    seen = {}

    def _claim(qseq, repo_key, agent_type, issue_id, payload, qinfo, prior):
        seen["lock_held"] = ep._A2A_DRAIN_LOCK.locked()
        seen["qseq"] = qseq
        return True

    monkeypatch.setattr(ep, "_claim_and_dispatch_queued", _claim)
    monkeypatch.setattr(ep, "_active_prior_seqs", lambda seqs: set())
    return seen


def test_reconcile_releases_drain_lock_before_dispatch(monkeypatch):
    monkeypatch.setattr(ep, "_rt_db", _FakeDB([_queued_row()]))
    seen = _install_dispatch_probe(monkeypatch)

    out = ep.reconcile_queued_a2a("gitcode:o/r")

    assert out == [500], out
    assert seen.get("qseq") == 500
    assert seen.get("lock_held") is False, \
        "reconcile 派发时仍持有 _A2A_DRAIN_LOCK（慢投递会阻塞后续 drain/reconcile）"


def test_drain_releases_drain_lock_before_dispatch(monkeypatch):
    monkeypatch.setattr(ep, "_rt_db", _FakeDB([_queued_row()]))
    seen = _install_dispatch_probe(monkeypatch)

    out = ep.drain_queued_a2a(499)

    assert out == [500], out
    assert seen.get("qseq") == 500
    assert seen.get("lock_held") is False, \
        "drain 派发时仍持有 _A2A_DRAIN_LOCK（同一 base 的后续 drain 会被慢投递挡住）"


def test_drain_lock_is_released_after_return(monkeypatch):
    """无论派发成功与否，函数返回后 drain 锁必须已释放（不泄漏）。"""
    monkeypatch.setattr(ep, "_rt_db", _FakeDB([_queued_row()]))
    _install_dispatch_probe(monkeypatch)
    ep.reconcile_queued_a2a("gitcode:o/r")
    ep.drain_queued_a2a(499)
    assert ep._A2A_DRAIN_LOCK.locked() is False, "drain/reconcile 返回后锁未释放（泄漏）"


class _RaisingCursor:
    def execute(self, sql, params=()):
        raise RuntimeError("db query boom")

    def fetchone(self):
        return None

    def fetchall(self):
        return None


class _RaisingDB:
    def cursor(self):
        return _RaisingCursor()


def test_drain_query_failure_returns_empty_and_releases_lock(monkeypatch):
    """查询失败必须返回 []（不冒泡进终态写入主流程），且 drain 锁已释放。"""
    monkeypatch.setattr(ep, "_rt_db", _RaisingDB())
    out = ep.drain_queued_a2a(499)
    assert out == [], out
    assert ep._A2A_DRAIN_LOCK.locked() is False, "查询失败后 drain 锁未释放"


def test_reconcile_query_failure_returns_empty_and_releases_lock(monkeypatch):
    """reconcile 查询失败同样返回 []，与 docstring 的契约一致。"""
    monkeypatch.setattr(ep, "_rt_db", _RaisingDB())
    out = ep.reconcile_queued_a2a("gitcode:o/r")
    assert out == [], out
    assert ep._A2A_DRAIN_LOCK.locked() is False, "查询失败后 reconcile 锁未释放"


def test_reconcile_dispatches_same_seq_only_once(monkeypatch):
    """同一 seq 被抢占一次后，后续 reconcile 不再重复派发（rowcount 抢占语义）。"""
    import threading

    monkeypatch.setattr(ep, "_rt_db", _FakeDB([_queued_row()]))
    monkeypatch.setattr(ep, "_active_prior_seqs", lambda seqs: set())
    claimed: set[int] = set()
    lock = threading.Lock()

    def _claim(qseq, *a, **k):
        with lock:
            if qseq in claimed:
                return False
            claimed.add(qseq)
            return True

    monkeypatch.setattr(ep, "_claim_and_dispatch_queued", _claim)

    first = ep.reconcile_queued_a2a("gitcode:o/r")
    second = ep.reconcile_queued_a2a("gitcode:o/r")
    assert first == [500], first
    assert second == [], f"同一 seq 被重复派发: {second}"


def test_reentrant_drain_during_dispatch_is_skipped(monkeypatch):
    """短锁不再覆盖派发段：同线程递归 drain（_fail_event 触发的二次终态钩子）由
    线程级标记短路，返回 [] 且不重复查库/派发。"""
    monkeypatch.setattr(ep, "_rt_db", _FakeDB([_queued_row()]))
    monkeypatch.setattr(ep, "_active_prior_seqs", lambda seqs: set())
    inner_results: list = []

    def _claim(qseq, *a, **k):
        # 模拟派发失败 → _fail_event → 再次终态钩子在同一线程重入 drain
        inner_results.append(ep.drain_queued_a2a(499))
        return True

    monkeypatch.setattr(ep, "_claim_and_dispatch_queued", _claim)

    out = ep.drain_queued_a2a(499)
    assert out == [500], out
    assert inner_results == [[]], f"递归 drain 未被短路: {inner_results}"
    assert ep._in_a2a_drain() is False, "派发结束后线程级重入标记未复位"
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
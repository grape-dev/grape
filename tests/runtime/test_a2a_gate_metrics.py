# -*- coding: utf-8 -*-
"""Issue #4909 / #5034 / #5108 A13 指标断言（架构守护 S0a 整改 2026-11-30）。

验证点：
  1. 三个新门禁特性的 Counter 已注册（或注册失败降级 None 不抛）；
  2. 埋点 helper 按标签累计、不改变判定返回值；
  3. 注册降级（counter=None）时 helper 为 no-op 不抛。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))


class _StubCounter:
    def __init__(self):
        self.calls = []

    def labels(self, **kw):
        self.calls.append(kw)
        return self

    def inc(self):
        pass


class TestQaVerdictGuardMetrics:
    def test_counter_registered_or_none(self):
        from src.domains.runtime.engine import qa_verdict_dispatch_guard as g
        assert g._qa_verdict_guard_total is not None, "主控环境应有 prometheus_client"

    def test_bump_accumulates_labels(self, monkeypatch):
        from src.domains.runtime.engine import qa_verdict_dispatch_guard as g
        stub = _StubCounter()
        monkeypatch.setattr(g, "_qa_verdict_guard_total", stub)
        g._metrics_guard_inc("block", "qa_verdict_head_aligned")
        g._metrics_guard_inc("allow", "")
        assert stub.calls == [
            {"action": "block", "reason": "qa_verdict_head_aligned"},
            {"action": "allow", "reason": "noop"}]

    def test_noop_when_none(self, monkeypatch):
        from src.domains.runtime.engine import qa_verdict_dispatch_guard as g
        monkeypatch.setattr(g, "_qa_verdict_guard_total", None)
        g._metrics_guard_inc("allow", "x")  # 不得抛

    def test_evaluate_bumps_metric(self, monkeypatch):
        from src.domains.runtime.engine import qa_verdict_dispatch_guard as g
        stub = _StubCounter()
        monkeypatch.setattr(g, "_qa_verdict_guard_total", stub)
        monkeypatch.setattr(g, "latest_qa_verdict", lambda *a, **k: {})
        out = g.evaluate_coding_dispatch("gitcode:o/r", 1)
        assert out["action"] == "allow"  # 判定不受埋点影响
        assert stub.calls and stub.calls[0]["action"] == "allow"


class TestA2aShaAuthorityMetrics:
    def test_counter_registered_or_none(self):
        from src.domains.runtime.engine import a2a_sha_authority as m
        assert m._a2a_sha_authority_total is not None

    def test_reconcile_outcomes_bump(self, monkeypatch):
        from src.domains.runtime.engine import a2a_sha_authority as m
        stub = _StubCounter()
        monkeypatch.setattr(m, "_a2a_sha_authority_total", stub)
        r1 = m.reconcile_context_sha("no sha here", "a" * 40)
        assert stub.calls[-1] == {"operation": "reconcile", "outcome": "no_reference"}
        ctx = "以 " + ("a" * 40) + " 为基准"
        r2 = m.reconcile_context_sha(ctx, "a" * 40)
        assert stub.calls[-1] == {"operation": "reconcile", "outcome": "aligned"}
        r3 = m.reconcile_context_sha(ctx, "b" * 40)
        assert r3["context"] == ctx
        assert r3["context_sha"] == "a" * 40
        assert stub.calls[-1] == {"operation": "reconcile", "outcome": "preserved"}

    def test_apply_skipped_bumps(self, monkeypatch):
        from src.domains.runtime import a2a_dispatch as d
        from src.domains.runtime.engine import a2a_sha_authority as m
        stub = _StubCounter()
        monkeypatch.setattr(m, "_a2a_sha_authority_total", stub)
        out = d.apply_a2a_sha_authority("gitcode:o/r", 0, "coding",
                                        {}, {"context": "x"})
        assert out == {}
        assert stub.calls and stub.calls[0]["operation"] == "apply"


class TestA2aFingerprintMetrics:
    def test_counter_registered_or_none(self):
        from src.api import a2a_dispatch_idempotency as m
        assert m._a2a_fingerprint_total is not None

    def test_find_and_claim_bump(self, monkeypatch):
        from src.api import a2a_dispatch_idempotency as m
        stub = _StubCounter()
        monkeypatch.setattr(m, "_a2a_fingerprint_total", stub)
        # 空键 → 早退 noop；find 包装层仍计 miss
        assert m.find_fingerprint_duplicate("", 1, "coding", "") == {}
        assert stub.calls[-1] == {"operation": "find", "outcome": "miss"}
        fp = m.compute_dispatch_fingerprint("o/r", 1, "coding", {"context": "c"})
        got = m.claim_dispatch_fingerprint("gitcode:o/r", 1, "coding", fp)
        assert got[0] == "claimed", got
        assert stub.calls[-1] == {"operation": "claim", "outcome": "claimed"}
        m.release_dispatch_fingerprint("gitcode:o/r", fp)
        assert {"operation": "release", "outcome": "released"} in stub.calls

    def test_release_failure_bumps(self, monkeypatch):
        from src.api import a2a_dispatch_idempotency as m
        stub = _StubCounter()
        monkeypatch.setattr(m, "_a2a_fingerprint_total", stub)

        def _boom():
            raise RuntimeError("db down")
        monkeypatch.setattr(m, "_rt_pair", _boom)
        m.release_dispatch_fingerprint("gitcode:o/r", "a2afp:x")  # 不得抛
        assert stub.calls[-1] == {"operation": "release", "outcome": "failed"}


class TestA2aRoundMetrics:
    """Issue #7178：同轮复用 / 取代计数可注册、可累加、未安装时 no-op。"""

    def test_install_and_bump(self):
        from prometheus_client import CollectorRegistry
        from src.kernel import a2a_round_metrics as m
        m.install(CollectorRegistry())
        m.dedup_hit_inc("handoff")
        m.superseded_inc("same_issue_agent_new_round")
        assert m._DEDUP is not None and m._SUPERSEDED is not None
        assert m._DEDUP.labels(path="handoff")._value.get() == 1
        assert m._SUPERSEDED.labels(reason="same_issue_agent_new_round")._value.get() == 1

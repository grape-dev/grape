# -*- coding: utf-8 -*-
"""Issue #5119：同 Issue 同阶段跨通道（issue_updated / a2a_event）在跑互斥与去重。

覆盖验收：
- event_active_guard 阶段守卫的跨通道原子抢占与陈旧守卫自愈；
- issue_updated 持有守卫时 a2a 派发被 cross_channel_active 跳过并返回 existing_seq；
- a2a 持有守卫时同阶段 issue_updated 的守卫抢占失败（其 INSERT OR IGNORE 去重键）；
- 并发多线程抢守卫只有一路成功；
- 并发 running 重叠巡检写 event_skipped 审计。
"""
import threading

from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY


def _clean_all():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:owner/repo%'")
        c.execute("DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:owner/repo%'")
        c.execute("DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:owner/repo%'")
        db.commit()


class TestStageGuardUnit:
    def setup_method(self, method):
        _clean_all()

    def teardown_method(self, method):
        _clean_all()

    def test_claim_is_mutually_exclusive_and_released(self):
        from src.domains.runtime.event_store import (
            claim_stage_guard, get_event_guard_holder, release_event_guard)

        ok, holder = claim_stage_guard(REPO_KEY, "#5", "issue")
        assert ok is True and holder == {}
        ok2, holder2 = claim_stage_guard(REPO_KEY, "#5", "issue")
        assert ok2 is False
        assert holder2["stage_key"].endswith("#5:issue")
        assert get_event_guard_holder(REPO_KEY, "#5", "issue")["seq"] == 0
        release_event_guard(REPO_KEY, "#5", "issue", 0)
        assert claim_stage_guard(REPO_KEY, "#5", "issue")[0] is True

    def test_allow_same_seq_reentry(self):
        from src.domains.runtime.event_store import (
            claim_stage_guard, update_event_guard_seq)
        from src.api.event_store import append_event

        seq = append_event(repo_key=REPO_KEY, event_type="issue_updated",
                           title="t", issue_id="#5", agent_type="issue",
                           status="running", payload={"issue_number": "5"})
        assert claim_stage_guard(REPO_KEY, "#5", "issue")[0] is True
        update_event_guard_seq(REPO_KEY, "#5", "issue", seq)
        assert claim_stage_guard(REPO_KEY, "#5", "issue", allow_seq=seq)[0] is True
        assert claim_stage_guard(REPO_KEY, "#5", "issue")[0] is False

    def test_stale_terminal_holder_is_reclaimed(self):
        from src.domains.runtime.event_store import (
            claim_stage_guard, update_event_guard_seq)
        from src.api.event_store import append_event

        seq = append_event(repo_key=REPO_KEY, event_type="issue_updated",
                           title="t", issue_id="#5", agent_type="issue",
                           status="running", payload={"issue_number": "5"})
        assert seq > 0
        assert claim_stage_guard(REPO_KEY, "#5", "issue")[0] is True
        update_event_guard_seq(REPO_KEY, "#5", "issue", seq)
        with db_lock:
            db.cursor().execute("UPDATE events SET status='completed' WHERE seq=?", (seq,))
            db.commit()
        # 旁路直接 SQL 终态未释放守卫 → 下一次抢占应自愈回收。
        ok, holder = claim_stage_guard(REPO_KEY, "#5", "issue")
        assert ok is True, holder


class TestCrossChannelDispatch(A2AGuardTestBase):
    def setup_method(self, method):
        _clean_all()

    def teardown_method(self, method):
        _clean_all()
        super().teardown_method()

    def _body(self, context="issue stage cross-channel"):
        return {"agent": "issue", "payload": {
            "repository": "owner/repo", "account": "owner/repo",
            "issue_number": "5", "context": context}}

    def _seed_running_issue_updated(self, seq_status="running"):
        from src.api.event_store import append_event
        from src.domains.runtime.event_store import (
            claim_event_guard, update_event_guard_seq)
        seq = append_event(
            repo_key=REPO_KEY, event_type="issue_updated", title="issue #5 updated",
            issue_id="#5", agent_type="issue", status=seq_status,
            payload={"issue_number": "5", "context": "issue_updated"})
        assert seq > 0
        assert claim_event_guard(REPO_KEY, "#5", "issue") is True
        update_event_guard_seq(REPO_KEY, "#5", "issue", seq)
        return seq

    def test_issue_updated_holder_blocks_a2a_and_reuses_seq(self):
        client = self._setup()
        holder_seq = self._seed_running_issue_updated()
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 409, resp.text
        data = resp.json()
        assert data["skipped"] == "cross_channel_active", data
        assert data["existing_seq"] == holder_seq
        assert data["error_code"] == "A2A_GATE_CROSS_CHANNEL_ACTIVE", data
        assert self._events_for("issue") == [], "同阶段在跑时不得新建 a2a 事件"
        assert any(r[0].startswith("cross_channel_active") for r in self._skips_for())

    def test_a2a_holder_blocks_issue_updated_claim(self):
        # 直接走 a2a 原子落库入口，避免 HTTP 派发在测试环境因引擎缺失被置 failed
        # 后释放守卫，从而精确验证「a2a 持有守卫 → issue_updated 抢占失败」。
        from src.api.a2a_dispatch_guard import append_guarded_a2a_event
        from src.domains.runtime.event_store import (
            claim_event_guard, get_event_guard_holder)

        kind, a2a_seq = append_guarded_a2a_event(
            REPO_KEY, "5", "issue", "",
            title="A2A: issue", summary="A2A: → issue",
            payload={"issue_number": "5", "context": "a2a"}, actor="owner/repo",
            status="running", idempotency_key="")
        assert kind == "ok" and a2a_seq > 0, (kind, a2a_seq)
        holder = get_event_guard_holder(REPO_KEY, "#5", "issue")
        assert holder["seq"] == a2a_seq
        assert holder["event_type"] == "a2a_event"
        # issue_updated 落库侧所用的原子抢占必须失败 = 被 dedup skip。
        assert claim_event_guard(REPO_KEY, "#5", "issue") is False

    def test_concurrent_claims_single_winner(self):
        from src.domains.runtime.event_store import claim_stage_guard
        results = []

        def _worker():
            results.append(claim_stage_guard(REPO_KEY, "#5", "issue"))

        threads = [threading.Thread(target=_worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sum(1 for ok, _ in results if ok) == 1, results


class TestConcurrentRunningOverlapAudit(A2AGuardTestBase):
    def setup_method(self, method):
        _clean_all()

    def teardown_method(self, method):
        _clean_all()

    def test_overlap_written_to_event_skipped(self):
        from src.api.event_store import append_event
        from src.domains.runtime.event_store import detect_concurrent_running_overlaps

        for _ in range(2):
            append_event(repo_key=REPO_KEY, event_type="issue_updated", title="t",
                         issue_id="#5", agent_type="issue", status="running",
                         payload={"issue_number": "5"})
        found = detect_concurrent_running_overlaps()
        mine = [f for f in found if f["issue_id"] == "#5"]
        assert mine and mine[0]["count"] >= 2, found
        with db_lock:
            row = db.cursor().execute(
                "SELECT COUNT(*) FROM event_skipped WHERE repo_key=? AND issue_id=? "
                "AND event_type='dispatch_overlap' "
                "AND reason='concurrent_running_overlap'", (REPO_KEY, "#5")).fetchone()
        assert row[0] >= 1, "并发 running 重叠必须落审计"
        # 同窗口重复扫描不重复刷审计
        detect_concurrent_running_overlaps()
        with db_lock:
            row2 = db.cursor().execute(
                "SELECT COUNT(*) FROM event_skipped WHERE repo_key=? AND issue_id=? "
                "AND event_type='dispatch_overlap'", (REPO_KEY, "#5")).fetchone()
        assert row2[0] == row[0]
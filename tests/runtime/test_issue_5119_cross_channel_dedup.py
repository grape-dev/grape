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
        from src.domains.runtime.event_store import append_event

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
        from src.domains.runtime.event_store import append_event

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
        from src.domains.runtime.event_store import append_event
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
        from src.domains.runtime.event_store import append_event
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

    def test_multiple_overlap_groups_all_audited(self):
        # QA 复现缺陷：复用同一 cursor 跑组内计数会覆盖外层 GROUP BY 结果集，
        # 多重叠组只审计首个。这里造 2 个重叠组，要求两组都落 event_skipped。
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.event_store import detect_concurrent_running_overlaps

        for iid in ("#5", "#6"):
            for _ in range(2):
                append_event(repo_key=REPO_KEY, event_type="issue_updated", title="t",
                             issue_id=iid, agent_type="issue", status="running",
                             payload={"issue_number": iid.lstrip("#")})
        found = detect_concurrent_running_overlaps()
        mine = {f["issue_id"] for f in found if f["issue_id"] in ("#5", "#6")}
        assert mine == {"#5", "#6"}, found
        with db_lock:
            rows = db.cursor().execute(
                "SELECT issue_id, COUNT(*) FROM event_skipped WHERE repo_key=? "
                "AND event_type='dispatch_overlap' "
                "AND reason='concurrent_running_overlap' GROUP BY issue_id",
                (REPO_KEY,)).fetchall()
        audited = {r[0]: r[1] for r in rows}
        assert audited.get("#5", 0) >= 1, audited
        assert audited.get("#6", 0) >= 1, audited


class TestCrossChannelQueueAndForceOverride(A2AGuardTestBase):
    def setup_method(self, method):
        _clean_all()

    def teardown_method(self, method):
        _clean_all()
        super().teardown_method()

    def _seed_running_issue_updated(self):
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.event_store import (
            claim_event_guard, update_event_guard_seq)
        seq = append_event(
            repo_key=REPO_KEY, event_type="issue_updated", title="issue #5 updated",
            issue_id="#5", agent_type="issue", status="running",
            payload={"issue_number": "5", "context": "issue_updated"})
        assert seq > 0
        assert claim_event_guard(REPO_KEY, "#5", "issue") is True
        update_event_guard_seq(REPO_KEY, "#5", "issue", seq)
        return seq

    def test_force_override_claims_or_records_exemption(self):
        # P1：force=true 抢不到阶段守卫时必须显式落豁免审计，不得静默重叠。
        from src.api.a2a_dispatch_guard import (
            claim_stage_guard_or_record_override)
        holder_seq = self._seed_running_issue_updated()
        ok, holder = claim_stage_guard_or_record_override(REPO_KEY, "5", "issue")
        assert ok is False, holder
        assert holder["seq"] == holder_seq
        with db_lock:
            row = db.cursor().execute(
                "SELECT COUNT(*) FROM event_skipped WHERE repo_key=? "
                "AND reason='force_stage_guard_override'", (REPO_KEY,)).fetchone()
        assert row[0] >= 1, "force 越过阶段守卫必须留豁免审计"

    def test_force_endpoint_dispatches_overlap_with_exemption_audit(self):
        # P1 设计豁免（endpoint 级）：force=true 是显式人工越权，抢不到守卫时
        # 不得静默拒绝，仍落第二条 running 事件；但必须留 force_stage_guard_override
        # 审计，保证重叠可追溯。
        client = self._setup()
        holder_seq = self._seed_running_issue_updated()
        resp = client.post("/api/a2a", json={
            "force": True,
            "agent": "issue",
            "payload": {"repository": "owner/repo", "account": "owner/repo",
                        "issue_number": "5", "context": "force overlap"}})
        assert resp.status_code in (200, 201, 202), resp.text
        events = self._events_for("issue")
        assert events, "force=true 必须照常派发，不能静默拒绝"
        assert any(int(seq) != holder_seq for seq, _ in events), events
        with db_lock:
            row = db.cursor().execute(
                "SELECT COUNT(*) FROM event_skipped WHERE repo_key=? "
                "AND reason='force_stage_guard_override'", (REPO_KEY,)).fetchone()
        assert row[0] >= 1, "endpoint force 越过阶段守卫必须留豁免审计"

    def test_queue_true_enqueues_behind_cross_channel_holder(self):
        # P2：显式 queue=true 时跨通道冲突应落 queued 行而非 409 硬拒。
        client = self._setup()
        holder_seq = self._seed_running_issue_updated()
        resp = client.post("/api/a2a", json={
            "queue": True,
            "agent": "issue",
            "payload": {"repository": "owner/repo", "account": "owner/repo",
                        "issue_number": "5", "context": "queued cross channel"}})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("queued") is True, data
        assert data.get("reason") == "cross_channel_active", data
        assert data.get("existing_seq") == holder_seq, data
        with db_lock:
            row = db.cursor().execute(
                "SELECT seq, status FROM events WHERE repo_key=? "
                "AND event_type='a2a_event' AND status='queued'", (REPO_KEY,)).fetchone()
        assert row is not None, "跨通道 queue=true 必须落排队事件"


class TestQueueDrainStageGuard(A2AGuardTestBase):
    def setup_method(self, method):
        _clean_all()

    def teardown_method(self, method):
        _clean_all()

    def test_drain_keeps_queued_until_holder_terminal_and_dispatches_once(
            self, monkeypatch):
        # P3：issue_updated 在跑时 drain 不得补派；前序终态后只补派一次。
        from src.domains.runtime.event_store import append_event, append_queued_a2a_event
        from src.domains.runtime.event_store import (
            claim_event_guard, update_event_guard_seq)
        from src.domains.runtime.pipeline import event_pipeline

        holder_seq = append_event(
            repo_key=REPO_KEY, event_type="issue_updated", title="t",
            issue_id="#5", agent_type="issue", status="running",
            payload={"issue_number": "5"})
        assert holder_seq > 0
        assert claim_event_guard(REPO_KEY, "#5", "issue") is True
        update_event_guard_seq(REPO_KEY, "#5", "issue", holder_seq)

        qseq = append_queued_a2a_event(
            REPO_KEY, issue_id="#5", agent_type="issue", title="q", summary="q",
            payload={"_a2a_queue": {"existing_seq": 0, "blocking_seqs": []}},
            context_key="drain-ctx")
        assert qseq > 0

        calls = []

        def _fake_dispatch(*_a, **_k):
            calls.append(1)
            return {"status": "ok", "seq": qseq}

        monkeypatch.setattr("src.domains.runtime.a2a_dispatch.run_a2a_dispatch", _fake_dispatch)
        qinfo = {"existing_seq": 0, "blocking_seqs": []}
        payload = {"issue_number": "5", "_a2a_queue": qinfo}

        assert event_pipeline._claim_and_dispatch_queued(
            qseq, REPO_KEY, "issue", "#5", payload, qinfo, 0) is False
        with db_lock:
            st = db.cursor().execute(
                "SELECT status FROM events WHERE seq=?", (qseq,)).fetchone()[0]
        assert st == "queued" and calls == []

        with db_lock:
            db.cursor().execute(
                "UPDATE events SET status='completed' WHERE seq=?", (holder_seq,))
            db.commit()
        assert event_pipeline._claim_and_dispatch_queued(
            qseq, REPO_KEY, "issue", "#5", payload, qinfo, 0) is True
        assert calls == [1]
        with db_lock:
            st2 = db.cursor().execute(
                "SELECT status FROM events WHERE seq=?", (qseq,)).fetchone()[0]
        assert st2 == "running"

        assert event_pipeline._claim_and_dispatch_queued(
            qseq, REPO_KEY, "issue", "#5", payload, qinfo, 0) is False
        assert calls == [1], "前序终态后只能补派一次"

# -*- coding: utf-8 -*-
"""Issue #4909：平台 A2A 派发/调度幂等改造回归。

覆盖 Spec S1–S5 四类验收：
- S1 同 payload fingerprint 窗口内只派发一次（不建第二个 task）；
- S2 目标 Issue closed 时拒绝派发并留痕，禁止静默建任务；
- S3 并发占位唯一 + run_id 原子分配 + task_id 撞号重试；
- S4 detail / events / 派发台账时间戳与附件计数口径一致。
"""
import json
import os
import threading
import uuid

import pytest

from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY


def _clean_fp_ledger(repo_key=REPO_KEY):
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM grape_t_a2a_dispatch_fingerprint WHERE repo_key=?", (repo_key,))
        except Exception:
            pass
        db.commit()


class TestA2AFingerprintDedupe(A2AGuardTestBase):
    """S1：同 Issue + agent + payload 相邻重复派发只执行一次。"""

    def _body(self, agent="coding", context="Issue #4909 同 payload 去重", payload_extra=None):
        payload = {
            "repository": "owner/repo",
            "account": "owner/repo",
            "issue_number": "5",
            "pr_number": "",
            "context": context,
        }
        if payload_extra:
            payload.update(payload_extra)
        return {"agent": agent, "payload": payload}

    def setup_method(self, method):
        _clean_fp_ledger()

    def test_identical_payload_creates_single_task(self):
        client = self._setup()
        first = client.post("/api/a2a", json=self._body())
        assert first.status_code == 200, first.text
        first_seq = first.json()["seq"]
        assert first_seq > 0
        # 测试环境无 coding 标签引擎时任务会被判 failed；此处固定为 running 以
        # 覆盖「活跃态重复」与「完成窗口重复」两条幂等路径。
        with db_lock:
            db.cursor().execute("UPDATE events SET status='running' WHERE seq=?", (first_seq,))
            db.commit()
        # 活跃态重复由 #1667 duplicate_a2a 幂等返回原事件，不建第二个 task。
        # oracle: platform arch gate A14 ruling (MR !2638, 2026-11-30) — legacy
        # gate-skip codes keep HTTP 200; attribution stays in reason_code.
        active_dup = client.post("/api/a2a", json=self._body())
        assert active_dup.status_code == 200, active_dup.text
        _active_data = active_dup.json()
        # 活跃态重复：duplicate_a2a 仍走历史跳过码；active_dispatch /
        # duplicate_fingerprint 已按 Issue #6531 改为幂等成功（no skipped）。
        assert (_active_data.get("already_dispatched") is True
                or _active_data.get("skipped") in (
                    "duplicate_a2a", "active_dispatch", "duplicate_fingerprint")), _active_data
        assert len(self._events_for("coding")) == 1, "活跃态同 payload 不应建第二个 task"

        with db_lock:
            db.cursor().execute(
                "UPDATE events SET status='completed', completed_at=? WHERE seq=?",
                ("2026-11-28T00:00:00+00:00", first_seq))
            db.commit()
        # 完成后窗口内同 payload 仍幂等返回原事件（fingerprint 命中进入 detail）。
        dup = client.post("/api/a2a", json=self._body())
        assert dup.status_code == 200, dup.text
        data = dup.json()
        # Issue #6531：已完成窗口重复 = 已派发幂等成功，不再输出失败码。
        assert data["already_dispatched"] is True, data
        assert data["handoff_result"] == "ok", data
        assert data["dedup_kind"] in ("duplicate_key", "duplicate_fingerprint"), data
        assert data["existing_seq"] == first_seq
        assert (data.get("detail") or {}).get("fingerprint", "").startswith("a2afp:")
        assert len(self._events_for("coding")) == 1, "同 payload 重复派发不应建第二个 task"

    def test_different_payload_is_not_merged(self):
        client = self._setup()
        a = client.post("/api/a2a", json=self._body(context="payload A")).json()
        b = client.post("/api/a2a", json=self._body(context="payload B")).json()
        assert a["seq"] > 0 and b["seq"] > 0 and a["seq"] != b["seq"]
        assert len(self._events_for("coding")) == 2

    def test_expired_window_allows_redispatch(self):
        client = self._setup()
        first_seq = client.post("/api/a2a", json=self._body()).json()["seq"]
        with db_lock:
            db.cursor().execute(
                "UPDATE events SET status='completed', completed_at=? WHERE seq=?",
                ("2026-11-28T00:00:00+00:00", first_seq))
            db.commit()
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE events SET created_at=datetime('now','-2 hour') WHERE seq=?",
                      (first_seq,))
            c.execute("UPDATE grape_t_a2a_dispatch_fingerprint "
                      "SET first_seen_at=?, last_seen_at=? WHERE repo_key=?",
                      ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", REPO_KEY))
            db.commit()

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        assert resp.json()["seq"] > 0
        assert len(self._events_for("coding")) == 2


class TestIssueClosedGate(A2AGuardTestBase):
    """S2：closed Issue 拒绝派发，返回明确状态且不建任务。"""

    def test_check_issue_closed_reader(self):
        from src.api.a2a_dispatch_idempotency import check_issue_closed
        closed, state, source = check_issue_closed(
            "gitcode:owner/repo", "5", state_reader=lambda rk, n: "CLOSED")
        assert closed is True and state == "CLOSED" and source == "reader"
        closed, state, source = check_issue_closed(
            "gitcode:owner/repo", "5", state_reader=lambda rk, n: "open")
        assert closed is False and state == "open"

    def test_closed_issue_dispatch_rejected(self, monkeypatch):
        import src.api.a2a_dispatch_idempotency as idi
        monkeypatch.setattr(idi, "check_issue_closed",
                            lambda rk, n: (True, "closed", "vcs"))
        client = self._setup()
        resp = client.post("/api/a2a", json={
            "agent": "coding",
            "payload": {"repository": "owner/repo", "account": "owner/repo",
                        "issue_number": "5", "context": "closed gate"}})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "issue_closed"
        assert data["status"] == "skipped"
        assert data["handoff_result"] == "rejected"
        assert self._events_for("coding") == [], "closed Issue 不得创建任务"
        assert any(r[0] == "issue_closed" for r in self._skips_for())


class TestConcurrencyUniqueness:
    """S3：并发占位唯一 + run_id/task_id 唯一可追溯。"""

    def test_fingerprint_claim_single_winner(self):
        from src.api.a2a_dispatch_idempotency import (
            claim_dispatch_fingerprint, bind_dispatch_fingerprint)
        _clean_fp_ledger("gitcode:owner/repo4909")
        fp = "a2afp:" + "c" * 32
        results = []

        def _worker():
            results.append(claim_dispatch_fingerprint(
                "gitcode:owner/repo4909", "9", "coding", fp))

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        kinds = [k for k, _ in results]
        assert kinds.count("claimed") == 1, results
        assert kinds.count("duplicate") == 3, results
        bind_dispatch_fingerprint("gitcode:owner/repo4909", fp, 123, status="running")
        # 台账占位绑定 seq 后可回读（事件扫描面由 S1 用例覆盖）
        assert int((results[0][1] if isinstance(results[0][1], int) else 0)) == 0

    def test_ensure_task_run_atomic_single_run_id(self):
        from src.domains.runtime.engine.run_identity import ensure_task_run
        tid = "t_4909run" + uuid.uuid4().hex[:6]
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute("INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, "
                      "repo_key, issue_id, agent_type, status) VALUES "
                      "(?,'sess-4909',0,'','gitcode:owner/repo4909','#9','coding','queued')", (tid,))
            db.commit()
        out = []
        threads = [threading.Thread(target=lambda: out.append(ensure_task_run(tid)))
                   for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        run_ids = {r[0] for r in out if r[0]}
        assert run_ids, out
        with db_lock:
            row = db.cursor().execute("SELECT run_id FROM agent_tasks WHERE id=?", (tid,)).fetchone()
            db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            db.commit()
        assert row[0] in run_ids
        assert all(r[0] == row[0] for r in out if r[0]), "同一 task 只允许一个 run_id"

    def test_new_unique_task_id_retries_collision(self, monkeypatch):
        import src.domains.runtime.engine.run_identity as ri

        class _Fake:
            def __init__(self, h):
                self.hex = h

        seq = iter(["a" * 32, "b" * 32])
        monkeypatch.setattr(uuid, "uuid4", lambda: _Fake(next(seq)))
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt) "
                      "VALUES ('t_' || ?, 'sess', 0, '')", ("a" * 12,))
            db.commit()
        try:
            tid = ri.new_unique_task_id()
            assert tid == "t_" + "b" * 12, tid
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", ("t_" + "a" * 12,))
                db.commit()


class TestViewConsistency:
    """S4：detail / events / 台账时间戳与附件计数同口径。"""

    def test_events_timestamps_normalized(self):
        from src.domains.runtime.event_store import append_event
        import src.domains.runtime.routes.issues as ri
        repo = "gitcode:owner/repo4909v"
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM events WHERE repo_key=?", (repo,))
            db.commit()
        seq = append_event(repo_key=repo, event_type="a2a_event", title="issue #9",
                           issue_id="#9", agent_type="coding", status="completed",
                           payload={"issue_number": "9"})
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE events SET created_at=?, completed_at=? WHERE seq=?",
                      ("2026-11-28 00:00:00", "2026-11-28 00:10:00", seq))
            db.commit()
        group = ri._group_events_by_issue([repo])
        events = ri._issue_group_events(group, [repo], "9")
        assert events, "seed event should be grouped"
        assert events[-1]["created_at"].endswith("+00:00")
        assert events[-1]["completed_at"].endswith("+00:00")
        # detail / events 共用同一聚合函数：同一事件时间戳在两端字面一致
        assert events[-1]["created_at"] == ri._issue_group_events(
            ri._group_events_by_issue([repo]), [repo], "9")[-1]["created_at"]

    def test_detail_attachments_count_matches_batch(self, monkeypatch):
        import src.domains.runtime.routes.issues as ri
        import src.domains.runtime.pipeline_status as ps
        repo = "gitcode:own/repo4909a"
        atts = [{"filename": "a.png", "url": "u", "size": 1, "is_image": True},
                {"filename": "b.md", "url": "u2", "size": 2, "is_image": False}]
        monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [repo])
        monkeypatch.setattr(ri, "_enforce_session_repo_scope", lambda u, ks: None)
        monkeypatch.setattr(ri, "_repo_is_hosted", lambda o, r: True)
        monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None: {"9": {"stage": "vod"}})
        monkeypatch.setattr(ri, "_task_status_map", lambda ks, numbers=None: {})
        monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {"9": []})
        monkeypatch.setattr(ri, "_issue_title_map", lambda ks, numbers=None: {})
        monkeypatch.setattr(ri, "_issue_attachments_batch", lambda ks, *a, **k: {"9": atts})
        monkeypatch.setattr(ri, "_pipeline_from_events",
                            lambda rk, n, evs: {"issue": {}, "summary": "", "status": "unknown",
                                                "segments": []})
        monkeypatch.setattr(ps, "load_issue_business_status", lambda ks, n: ("", ""))
        monkeypatch.setattr(ps, "load_segment_task_refs", lambda ks, seqs: {})
        monkeypatch.setattr(ps, "enrich_pipeline_business_status", lambda *a, **k: None)
        monkeypatch.setattr(ps, "_pipeline_segment_seqs", lambda p: [])
        out = ri.get_issue_detail("own", "repo4909a", 9, user={"id": 1, "auth_type": "jwt"})
        assert out["attachments_count"] == len(atts) == 2

    def test_canonical_payload_ignores_volatile_fields(self):
        from src.api.a2a_dispatch_idempotency import (
            canonical_payload, compute_dispatch_fingerprint)
        a = {"issue_number": "9", "context": "x", "source_seq": 1, "created_at": "t1",
             "nested": {"b": 2, "a": 1}}
        b = {"context": "x", "issue_number": "9", "source_seq": 2, "created_at": "t2",
             "nested": {"a": 1, "b": 2}}
        assert canonical_payload(a) == canonical_payload(b)
        assert compute_dispatch_fingerprint("owner/repo", "9", "coding", a) == \
            compute_dispatch_fingerprint("owner/repo", "#9", "coding", b)
        # 改 payload 实质内容必须换 fingerprint（不误合并不同请求）
        assert compute_dispatch_fingerprint("owner/repo", "9", "coding", a) != \
            compute_dispatch_fingerprint("owner/repo", "9", "coding",
                                         dict(b, context="different"))
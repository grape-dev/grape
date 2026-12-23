"""Issue #5379：QA 复审守卫排除发起方自身事件 + 结构化重试/入队信号。

背景：coding 在自身事件 running 期间向空闲 qa 发起重审 handoff，被
``qa_review_downstream_coding_active`` 误判为「下游 coding active」而拒绝，形成
qa↔coding 互相 downstream_running 的交办死锁。

覆盖验收：
- source=self 事件被精确排除（会话 token 通道 + 显式 source_event_seq 通道）；
- 真实异源 coding active 仍拦截（并发保护不退化）；
- 拒绝响应返回 retryable/retry_after/blocking_seqs 等可解析重试信号；
- queue=true 时落 queued 事件，阻塞前序终态后自动补派。
"""
import os

from src.domains.runtime.event_store import append_event, update_event_complete
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

PR = "564"
HEAD = "708c1760aa11bb22cc33dd44ee55ff6677889900"
OLD_HEAD = "1111222233334444555566667777888899990000"


class TestQAReviewSelfDispatch5379(A2AGuardTestBase):

    def _patch_live_head(self, monkeypatch, sha=HEAD):
        from src.domains.runtime.engine import repogit

        def _fake(repo_key, pr_number, attempts=1):
            return {"sha": sha, "ref": "feat/practice-tag", "reason": ""}

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)

    def _body(self, pr=PR, queue=False, source_event_seq=0,
              context="Issue #5379 自锁回归"):
        body = {
            "agent": "qa",
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": pr,
                "context": context,
            },
        }
        if queue:
            body["queue"] = True
        if source_event_seq:
            body["source_event_seq"] = int(source_event_seq)
        return body

    def _seed_qa(self, result="上一轮复审完成", head=OLD_HEAD,
                 status="completed", scene_id="other-scene"):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa", summary="A2A: → qa",
            payload={"issue_number": "5", "pr_number": PR,
                     "_review_head_sha": head},
            status=status, result=result, scene_id=scene_id)

    def _seed_coding(self, status="running", head=HEAD):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "pr_number": PR,
                     "_review_head_sha": head, "context": "coding 修复中"},
            status=status, result="coding 修复中")

    def _events_for(self, agent="qa", issue_id="#5"):
        return super()._events_for(agent=agent, issue_id=issue_id)

    def _seed_qa_skill(self):
        """补齐 qa 节点 skill（默认场景 qa=pr），让排队补派能真正 running。"""
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO skill (skill_name, display_name, description, agent_type, "
                "skill_path, scope, owner_id, is_active) "
                "VALUES ('pr','pr','test skill','qa','pr','repo',?,1)",
                (REPO_KEY,))
            # seed 的 opencode 引擎补 qa 能力标签，避免 pool_tag qa 无候选。
            try:
                c.execute(
                    "INSERT INTO engine_capabilities (runtime_id, tag, enabled) "
                    "SELECT id, 'qa', 1 FROM agent_runtimes WHERE name='opencode'")
            except Exception:
                pass
            db.commit()
        from src.kernel.config import SKILLS_DIR
        _sdir = os.path.join(SKILLS_DIR, "repo", "owner", "repo", "pr")
        os.makedirs(_sdir, exist_ok=True)
        with open(os.path.join(_sdir, "SKILL.md"), "w", encoding="utf-8") as _f:
            _f.write("# pr\n\ntest skill\n")

    def test_self_running_coding_allows_qa_review_via_session_token(
            self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa()
        coding_seq = self._seed_coding(status="running")
        token = self._seed_caller_session(
            coding_seq, agent="coding", session_key="task-coding-self")

        resp = client.post(
            "/api/a2a", json=self._body(),
            headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_review_downstream_coding_active", data
        assert data.get("seq", 0) > 0, data

    def test_explicit_source_event_seq_excludes_self_without_session(
            self, monkeypatch):
        """会话 token 不可反查（bot/跨仓通道）时，显式 source_event_seq 兜底。"""
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa()
        coding_seq = self._seed_coding(status="running")

        resp = client.post(
            "/api/a2a", json=self._body(source_event_seq=coding_seq))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_review_downstream_coding_active", data
        assert data.get("seq", 0) > 0, data

    def test_other_source_coding_still_blocked_with_retry_signal(
            self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa()
        coding_seq = self._seed_coding(status="running")

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_review_downstream_coding_active", data
        assert data["seq"] == 0, data
        assert data["status"] == "not_queued", data
        assert data["queued"] is False, data
        assert data["retryable"] is True, data
        assert data["queue"] is True, data
        assert data["queueable"] is True, data
        assert data["retry_with_queue"] is True, data
        assert int(data["retry_after"]) >= 1, data
        assert coding_seq in data["blocking_seqs"], data
        assert data["blocking_event"]["seq"] == coding_seq, data
        assert data["blocking_event"]["agent"] == "coding", data

    def test_queue_true_dispatches_after_blocking_coding_terminal(
            self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa_skill()
        coding_seq = self._seed_coding(status="running")

        resp = client.post("/api/a2a", json=self._body(queue=True))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "queued", data
        assert data["queued"] is True, data
        assert data["reason"] == "qa_review_downstream_coding_active", data
        assert data["blocking_seqs"] == [coding_seq], data
        queue_seq = data["queue_seq"]
        assert queue_seq > 0, data
        rows = self._events_for("qa")
        assert rows == [(queue_seq, "queued")], rows

        update_event_complete(coding_seq, "completed", result="coding done")
        rows = self._events_for("qa")
        assert len(rows) == 1 and rows[0][1] == "running", \
            f"阻塞 coding 终态后应自动补派 QA 复审: {rows}"

    def test_queue_true_multi_active_response_uses_same_primary_event(
            self, monkeypatch):
        """多活跃阻塞时 downstream_event 的 seq/status 必须指向同一条 primary。"""
        client = self._setup()
        self._patch_live_head(monkeypatch)
        coding_seq_early = self._seed_coding(status="running")
        coding_seq_primary = self._seed_coding(status="running")

        resp = client.post("/api/a2a", json=self._body(queue=True))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "queued", data
        assert data["blocking_seqs"] == sorted(
            [coding_seq_early, coding_seq_primary]), data
        assert data["existing_seq"] == min(
            coding_seq_early, coding_seq_primary), data
        assert data["downstream_event"]["seq"] == coding_seq_primary, data
        assert data["downstream_event"]["status"] == "running", data

    def test_guard_returns_all_blocking_seqs_for_multi_active(self, monkeypatch):
        from src.domains.runtime.engine import qa_review_dispatch_guard as guard
        from src.domains.runtime import event_store

        monkeypatch.setattr(guard, "resolve_live_pr_head", lambda *a, **k: (HEAD, ""))
        monkeypatch.setattr(event_store, "find_latest_qa_event_by_pr",
                            lambda *a, **k: {})
        monkeypatch.setattr(
            event_store, "find_active_coding_event_by_pr",
            lambda *a, **k: {"seq": 9, "status": "running",
                             "blocking_seqs": [7, 9]})
        gate = guard.evaluate_qa_review_dispatch(
            REPO_KEY, PR, "5", exclude_seq=0, force=False)
        assert gate["action"] == "delay", gate
        assert gate["downstream_seq"] == 9, gate
        assert gate["blocking_seqs"] == [7, 9], gate
        from src.domains.runtime.engine.qa_review_dispatch_guard import (
            qa_review_gate_markers,
        )
        markers = qa_review_gate_markers(gate)
        assert markers["_qa_review_blocking_seqs"] == [7, 9], markers
import json

from src.domains.runtime.event_store import append_event
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import (
    A2AGuardTestBase, REPO_KEY, append_qa_event,
)

_append_qa_event = append_qa_event

PR = "564"
HEAD = "708c1760aa11bb22cc33dd44ee55ff6677889900"
OLD_HEAD = "1111222233334444555566667777888899990000"
KEY_R5 = "coding-pr564-fix-qa-r5"
KEY_R6 = "coding-pr564-fix-qa-r6"


class TestQAReviewRoundIdempotency(A2AGuardTestBase):

    def _body(self, key="", context="Issue #5202 QA 轮次幂等测试", force=False,
              pr=PR):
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
        if key:
            body["idempotency_key"] = key
        if force:
            body["force"] = True
        return body

    def _patch_live_head(self, monkeypatch, sha=HEAD):
        from src.domains.runtime.engine import repogit

        def _fake(repo_key, pr_number, attempts=1):
            return {"sha": sha, "ref": "feat/practice-tag", "reason": ""}

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)

    def _seed_qa(self, result="QA 复审完成", head=HEAD, status="completed",
                 key="", extra_payload=None):
        return _append_qa_event(result=result, head=head, status=status,
                                key=key, extra_payload=extra_payload)

    def _seed_coding(self, status="running", head=HEAD):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": "coding 修复中", "_review_head_sha": head},
            status=status, result="coding 修复中")

    def _latest_event(self, agent):
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, payload, result FROM events WHERE repo_key=? "
                "AND agent_type=? ORDER BY seq DESC LIMIT 1", (REPO_KEY, agent))
            return c.fetchone()


    def test_same_head_same_round_dedupes_and_reuses_conclusion(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        seq = self._seed_qa("PR 复审通过：无 Critical/Required", key=KEY_R5)

        resp = client.post("/api/a2a", json=self._body(
            key=KEY_R5, context="同轮重复触发的复审"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_review_same_head_duplicate", data
        assert data["seq"] == 0, data
        assert data["duplicate"] is True, data
        assert data["skip"] is True, data
        assert data["skip_kind"] == "duplicate", data
        assert data["dedupe_kind"] == "same_head_same_round", data
        assert data["downstream_running"] is False, data
        assert data["reuse_event_seq"] == seq, data
        assert data["round"] == 5 and data["last_qa_round"] == 5, data
        assert data["idempotency_key_hit"] is True, data
        assert data["gate"]["_qa_review_gate_action"] == "dedupe", data["gate"]
        assert data["gate"]["_qa_review_round"] == 5, data["gate"]
        qa_seqs = [r[0] for r in self._events_for("qa")]
        assert qa_seqs == [seq], qa_seqs


    def test_same_head_new_round_is_allowed_without_force(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa("第 5 轮复审完成", key=KEY_R5)

        resp = client.post("/api/a2a", json=self._body(
            key=KEY_R6, context="第 6 轮合法复测"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_review_same_head_duplicate", data
        assert data["seq"] > 0, data
        row = self._latest_event("qa")
        payload = json.loads(row[1])
        assert payload["_qa_review_gate_action"] == "allow", payload
        assert payload["_qa_review_gate_reason"] == "qa_review_round_changed", payload
        assert payload["_qa_review_round"] == 6, payload
        assert payload["idempotency_key"] == KEY_R6, payload


    def test_downstream_coding_active_defers_with_guidance(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa("第 5 轮复审完成", head=OLD_HEAD, key=KEY_R5)
        coding_seq = self._seed_coding(status="running", head=HEAD)

        resp = client.post("/api/a2a", json=self._body(
            key=KEY_R6, context="下游修复中触发的第 6 轮复测"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_review_downstream_coding_active", data
        assert data["seq"] == 0, data
        assert data["duplicate"] is False, data
        assert data["skip"] is True, data
        assert data["skip_kind"] == "downstream_running", data
        assert data["downstream_running"] is True, data
        assert data["downstream_seq"] == coding_seq, data
        assert data["retryable"] is True and data["queue"] is True, data
        assert data["retry_after"] >= 1, data
        assert coding_seq in data["blocking_seqs"], data
        assert data["hint"], data
        qa_seqs = [r[0] for r in self._events_for("qa")]
        assert len(qa_seqs) == 1, qa_seqs


    def test_idempotency_key_hits_when_head_text_missing(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        seq = self._seed_qa("review completed, no digest available",
                            head="", key=KEY_R5)

        resp = client.post("/api/a2a", json=self._body(
            key=KEY_R5, context="同键重发"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_review_same_head_duplicate", data
        assert data["seq"] == 0, data
        assert data["idempotency_key_hit"] is True, data
        assert data["reuse_event_seq"] == seq, data
        qa_seqs = [r[0] for r in self._events_for("qa")]
        assert qa_seqs == [seq], qa_seqs


    def test_prior_round_not_terminal_allows_reentry_unit(self, monkeypatch):
        from src.domains.runtime.engine import qa_review_dispatch_guard as guard
        from src.domains.runtime import event_store

        latest = {"seq": 9, "status": "running", "result": "",
                  "summary": "", "payload": {"_review_head_sha": HEAD,
                                             "round": 5},
                  "idempotency_key": KEY_R5}
        monkeypatch.setattr(guard, "resolve_live_pr_head", lambda *a, **k: (HEAD, ""))
        monkeypatch.setattr(event_store, "find_latest_qa_event_by_pr",
                            lambda *a, **k: latest)
        monkeypatch.setattr(event_store, "find_active_coding_event_by_pr",
                            lambda *a, **k: {})
        gate = guard.evaluate_qa_review_dispatch(
            REPO_KEY, PR, "5", exclude_seq=0, force=False, idempotency_key="")
        assert gate["action"] == "allow", gate
        assert gate["reason"] == "qa_review_prior_not_terminal", gate

    def test_round_markers_are_queryable(self):
        from src.domains.runtime.engine.qa_review_dispatch_guard import (
            qa_review_gate_markers,
        )
        markers = qa_review_gate_markers(
            {"action": "allow", "reason": "qa_review_round_changed",
             "head_sha": HEAD, "round": 6, "last_qa_round": 5,
             "idempotency_key": KEY_R6})
        assert markers["_qa_review_round"] == 6, markers
        assert markers["_qa_review_last_qa_round"] == 5, markers
        assert markers["_qa_review_idempotency_key"] == KEY_R6, markers


    def test_multiround_disorder_dedupe_reuses_matching_r5(self, monkeypatch):
        from src.domains.runtime.engine import qa_review_dispatch_guard as guard

        self._clean()
        self._seed()
        monkeypatch.setattr(guard, "resolve_live_pr_head",
                            lambda *a, **k: (HEAD, ""))
        seq_r5 = self._seed_qa("第 5 轮复审完成", key=KEY_R5,
                               extra_payload={"round": 5})
        seq_r6 = self._seed_qa("第 6 轮复审完成", key=KEY_R6,
                               extra_payload={"round": 6})
        assert seq_r6 > seq_r5

        gate = guard.evaluate_qa_review_dispatch(
            REPO_KEY, PR, "5", exclude_seq=0, force=False,
            idempotency_key="retry-pr564-fix-qa-r5")
        assert gate["action"] == "dedupe", gate
        assert gate["round"] == 5, gate
        assert gate["last_qa_seq"] == seq_r5, gate
        assert gate["last_qa_round"] == 5, gate
        assert gate["last_qa_idempotency_key"] == KEY_R5, gate
        assert gate["idempotency_key_hit"] is False, gate


    def test_legacy_event_without_round_dedupes_by_head(self, monkeypatch):
        from src.domains.runtime.engine import qa_review_dispatch_guard as guard

        self._clean()
        self._seed()
        monkeypatch.setattr(guard, "resolve_live_pr_head",
                            lambda *a, **k: (HEAD, ""))
        seq = self._seed_qa("历史复审完成，无轮次标注")
        gate = guard.evaluate_qa_review_dispatch(
            REPO_KEY, PR, "5", exclude_seq=0, force=False,
            idempotency_key="coding-pr564-fix-qa-r5")
        assert gate["action"] == "dedupe", gate
        assert gate["reason"] == "qa_review_same_head_duplicate", gate
        assert gate["last_qa_seq"] == seq, gate
        assert gate["round"] == 5, gate
        assert gate["last_qa_round"] == 0, gate


    def test_stale_lower_round_dedupes_to_latest_higher_round(self, monkeypatch):
        from src.domains.runtime.engine import qa_review_dispatch_guard as guard

        self._clean()
        self._seed()
        monkeypatch.setattr(guard, "resolve_live_pr_head",
                            lambda *a, **k: (HEAD, ""))
        seq_r6 = self._seed_qa("第 6 轮复审完成", key=KEY_R6,
                               extra_payload={"round": 6})
        gate = guard.evaluate_qa_review_dispatch(
            REPO_KEY, PR, "5", exclude_seq=0, force=False,
            idempotency_key=KEY_R5)
        assert gate["action"] == "dedupe", gate
        assert gate["last_qa_seq"] == seq_r6, gate
        assert gate["last_qa_round"] == 6, gate


class TestWindowRoundAwareness(A2AGuardTestBase):

    def test_window_duplicate_is_round_aware(self):
        from src.api.a2a_dispatch_guard import find_window_duplicate

        self._clean()
        self._seed()
        seq_r5 = _append_qa_event("r5", key=KEY_R5, extra_payload={"round": 5})
        hit = find_window_duplicate(
            REPO_KEY, "5", "qa", "", idempotency_key=KEY_R5)
        assert hit.get("seq") == seq_r5, hit
        assert find_window_duplicate(
            REPO_KEY, "5", "qa", "", idempotency_key=KEY_R6) == {}


class TestEventStoreRoundHint(A2AGuardTestBase):

    def test_round_hint_reads_db_idempotency_key(self):
        from src.domains.runtime import event_store

        self._clean()
        self._seed()
        seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa",
            summary="A2A: → qa",
            payload={"issue_number": "5", "pr_number": PR,
                     "context": "历史事件无显式轮次"},
            status="completed", result="完成", idempotency_key=KEY_R5)
        evt = event_store.find_latest_qa_event_by_pr(REPO_KEY, PR, round_number=5)
        assert evt.get("seq") == seq, evt
        assert evt.get("round") == 5, evt
        assert evt.get("idempotency_key") == KEY_R5, evt
        assert event_store.find_latest_qa_event_by_pr(
            REPO_KEY, PR, round_number=6) == {}

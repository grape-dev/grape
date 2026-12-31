import json

from src.domains.runtime.event_store import append_event
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

PR = "564"
HEAD = "708c1760aa11bb22cc33dd44ee55ff6677889900"
HEAD_SHORT = HEAD[:7]


class TestQAverdictDispatchGate(A2AGuardTestBase):

    def _body(self, agent="coding", context="Issue #5034 门禁测试", force=False,
              pr=PR):
        return {
            "agent": agent,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": pr,
                "context": context,
            },
            "force": force,
        }

    def _patch_live_head(self, monkeypatch, sha=HEAD):
        from src.domains.runtime.engine import repogit

        def _fake(repo_key, pr_number, attempts=1):
            return {"sha": sha, "ref": "feat/practice-tag", "reason": ""}

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)

    def _seed_qa(self, result, head=HEAD, context="", status="completed",
                 persist_head=True):
        payload = {"issue_number": "5", "pr_number": PR,
                   "context": context or result}
        if persist_head:
            payload["_review_head_sha"] = head
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa", summary="A2A: → qa",
            payload=payload, status=status, result=result)

    def _seed_coding(self, context, head=HEAD, status="completed",
                     qa_verdict_seq=0, qa_verdict=""):
        payload = {"issue_number": "5", "pr_number": PR, "context": context,
                   "_review_head_sha": head}
        if qa_verdict_seq:
            payload.update({"_qa_verdict_seq": int(qa_verdict_seq),
                            "_qa_verdict": qa_verdict or "fail",
                            "_qa_verdict_head_sha": head})
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding", payload=payload,
            status=status, result=context)

    def _latest_event(self, agent):
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, payload, result FROM events WHERE repo_key=? "
                "AND agent_type=? AND event_type='a2a_event' "
                "ORDER BY seq DESC LIMIT 1", (REPO_KEY, agent))
            return c.fetchone()

    def test_pass_on_same_head_dispatches_coding(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa(
            "PR #564 复审通过：上一轮 Required-1/2 与 Optional-1/2 已全部修复，"
            "无新增阻塞；Nit-1 保留另起 Issue；等待用户确认合入",
            context=f"PR #{PR} 已验证，commit {HEAD_SHORT}", persist_head=False)

        resp = client.post("/api/a2a", json=self._body(
            context="首轮 Required-1/2 清单（旧摘要）"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_duplicate", data
        assert data["seq"] > 0, data
        assert len(self._events_for("coding")) == 1

    def test_fresh_context_carries_latest_verdict_and_head(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        fail_seq = self._seed_qa("有 1 条 Critical 未处理", context="首轮 Required-1/2 清单")

        old = "首轮 Required-1/2 清单（不得沿用）"
        resp = client.post("/api/a2a", json=self._body(context=old))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] > 0, data

        row = self._latest_event("coding")
        assert row is not None
        payload = json.loads(row[1])
        ctx = payload["context"]
        assert "最新一轮 QA verdict" in ctx
        assert f"seq={fail_seq}" in ctx
        assert f"head_sha={HEAD}" in ctx
        assert old not in ctx
        assert payload["_qa_verdict_seq"] == fail_seq
        assert payload["_qa_verdict"] == "fail"

    def test_same_verdict_dispatches_coding_once(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        fail_seq = self._seed_qa("上轮 2 条 Required 未修复")
        existing_seq = self._seed_coding(
            "同一轮 verdict 已派发的修复说明", qa_verdict_seq=fail_seq,
            qa_verdict="fail")

        resp = client.post("/api/a2a", json=self._body(context="重复触发的旧摘要"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") == "qa_verdict_duplicate", data
        assert data["reason"] == f"qa_verdict_duplicate:{fail_seq}", data
        assert data["seq"] == 0
        coding_seqs = [r[0] for r in self._events_for("coding")]
        assert coding_seqs == [existing_seq], coding_seqs

    def test_duplicate_message_and_error_are_readable(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        fail_seq = self._seed_qa("有 1 条 Critical 未处理")
        self._seed_coding(
            "同一轮 verdict 已派发的修复说明", qa_verdict_seq=fail_seq,
            qa_verdict="fail")

        resp = client.post("/api/a2a", json=self._body(context="重复触发的旧摘要"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_duplicate", data
        message = str(data.get("message") or "")
        error = str(data.get("error") or "")
        assert message and message != data["reason"], data
        assert error and error != data["skipped"], data
        assert "force=true" in error, data

    def test_duplicate_response_carries_wait_existing_suggestion(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        fail_seq = self._seed_qa("有 1 条 Critical 未处理")
        existing = self._seed_coding(
            "同一轮 verdict 已派发的修复说明", qa_verdict_seq=fail_seq,
            qa_verdict="fail")

        resp = client.post("/api/a2a", json=self._body(context="重复交办"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "qa_verdict_duplicate", data
        assert data["conflict_reason"] == "qa_verdict_duplicate", data
        assert data["suggestion"], data
        assert any(
            item["action"] == "wait_existing"
            and item["params"].get("existing_seq") == existing
            for item in data["suggestion"]), data["suggestion"]

    def test_force_true_bypass_writes_gate_audit(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        fail_seq = self._seed_qa("有 1 条 Critical 未处理")
        existing = self._seed_coding(
            "同一轮 verdict 已派发的修复说明", qa_verdict_seq=fail_seq,
            qa_verdict="fail")

        calls = []
        import src.domains.mgmt.public as mgmt_public

        def _fake_audit(event_type, user_id=0, operator_id=0, ip="", detail=None):
            calls.append((event_type, detail or {}))

        monkeypatch.setattr(mgmt_public, "log_audit", _fake_audit)

        resp = client.post("/api/a2a", json=self._body(
            context="人工确认重复派发", force=True))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] > 0, data
        coding_seqs = [r[0] for r in self._events_for("coding")]
        assert existing in coding_seqs and len(coding_seqs) == 2, coding_seqs

        bypass = [c for c in calls if c[0] == "a2a_qa_verdict_force_bypass"]
        assert len(bypass) == 1, calls
        detail = bypass[0][1]
        assert detail["pr_number"] == PR, detail
        assert detail["verdict_head_sha"] == HEAD, detail
        assert detail["live_head_sha"] == HEAD, detail
        assert detail["action"] == "dedupe", detail

    def test_force_bypass_event_type_is_registered(self):
        from src.domains.mgmt.auth.audit import EVENT_TYPES

        assert "a2a_qa_verdict_force_bypass" in EVENT_TYPES

    def test_unparseable_verdict_fail_open_dispatches(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        self._seed_qa("???", context="无法解析的审查产出")

        resp = client.post("/api/a2a", json=self._body(context="按原逻辑派发"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_duplicate", data
        assert data["seq"] > 0
        assert len(self._events_for("coding")) == 1

    def test_head_mismatch_keeps_original_dispatch(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch, sha="a" * 40)
        self._seed_qa("PR #564 复审通过，无 Critical/Required")

        resp = client.post("/api/a2a", json=self._body(context="head 已变化后重派"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_duplicate", data
        assert data["seq"] > 0
    def test_qa_dispatch_persists_reviewed_head_sha(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)

        resp = client.post("/api/a2a", json=self._body(
            agent="qa", context=f"请复核 PR #{PR}（head {HEAD_SHORT}）"))
        assert resp.status_code == 200, resp.text
        assert resp.json()["seq"] > 0
        row = self._latest_event("qa")
        assert row is not None
        payload = json.loads(row[1])
        assert payload["_review_head_sha"] == HEAD

    def test_nested_pr_payload_event_allows_aligned_pass(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch)
        append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id=f"#pr_{PR}_scene", source="a2a", agent_type="qa",
            summary="PR 订阅并行: scene=default → qa",
            payload={"pull_request": {"number": int(PR), "head": {"sha": HEAD}},
                     "account": "owner/repo"},
            status="completed", result="PR 复审通过：无 Critical/Required 阻塞",
            entity_type="pull_request")

        resp = client.post("/api/a2a", json=self._body(context="旧 Required 清单"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_duplicate", data
        assert data["seq"] > 0

    def test_head_mismatch_does_not_persist_verdict_key(self, monkeypatch):
        client = self._setup()
        self._patch_live_head(monkeypatch, sha="a" * 40)
        self._seed_qa("有 1 条 Critical 未处理")

        resp = client.post("/api/a2a", json=self._body(context="head 漂移后重派"))
        assert resp.status_code == 200, resp.text
        assert resp.json()["seq"] > 0
        row = self._latest_event("coding")
        payload = json.loads(row[1])
        assert "_qa_verdict_seq" not in payload, payload
        assert "_qa_verdict_head_sha" not in payload, payload

    def test_queued_dispatch_carries_verdict_markers(self, monkeypatch):
        from src.domains.runtime.routes.webhook import (
            _enqueue_a2a_queued, _qa_verdict_dispatch_markers,
        )
        self._clean()
        self._seed()
        gate = {"reason": "verdict_fail_dispatch", "verdict": "fail",
                "verdict_seq": 4242, "verdict_head_sha": HEAD,
                "live_head_sha": HEAD}
        markers = _qa_verdict_dispatch_markers(gate)
        assert markers["_qa_verdict_seq"] == 4242

        seq = _enqueue_a2a_queued(
            REPO_KEY, "5", "coding", repository="owner/repo",
            account="owner/repo", pr_number=PR, context="排队等待前序",
            carried_context=None, target_scene_id="", engine_config=None,
            ref_seq=1, idem_key="idem-5034-queue", fingerprint="fp-5034",
            context_key="ck-5034", existing_seq=0, reason="downstream_running",
            runtime_id=0, backend="", skill_name="", skill_id=0, skill_path="",
            evt={}, summary="A2A: → coding (queued: downstream_running)",
            qa_verdict_markers=markers)
        assert seq > 0, seq
        with db_lock:
            c = db.cursor()
            c.execute("SELECT payload FROM events WHERE seq=?", (seq,))
            payload = json.loads(c.fetchone()[0])
        assert payload["_qa_verdict_seq"] == 4242
        assert payload["_qa_verdict"] == "fail"
        assert payload["_qa_verdict_head_sha"] == HEAD

    def test_dispatch_markers_only_for_fail_dispatch(self):
        from src.domains.runtime.routes.webhook import _qa_verdict_dispatch_markers

        base = {"verdict": "fail", "verdict_seq": 7, "verdict_head_sha": HEAD}
        assert _qa_verdict_dispatch_markers({**base, "reason": "head_mismatch"}) == {}
        assert _qa_verdict_dispatch_markers(
            {**base, "reason": "verdict_fail_dispatch"})["_qa_verdict_seq"] == 7

    def test_live_head_uses_bounded_retry(self, monkeypatch):
        from src.domains.runtime.engine import repogit
        from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
            resolve_live_pr_head,
        )
        seen = []

        def _fake(repo_key, pr_number, attempts=3):
            seen.append(attempts)
            return {"sha": HEAD, "reason": ""}

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)
        sha, _reason = resolve_live_pr_head(REPO_KEY, PR)
        assert sha == HEAD
        assert seen == [3], seen

    def test_ensure_pr_review_meta_backfills_webhook_fields(self):
        from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
            ensure_pr_review_meta,
        )
        out = ensure_pr_review_meta(
            {"pull_request": {"number": int(PR), "head": {"sha": HEAD}},
             "account": "owner/repo"})
        assert out["pr_number"] == PR
        assert out["_review_head_sha"] == HEAD
        keep = ensure_pr_review_meta(
            {"pr_number": "999", "_review_head_sha": "b" * 40,
             "pull_request": {"number": int(PR), "head": {"sha": HEAD}}})
        assert keep["pr_number"] == "999"
        assert keep["_review_head_sha"] == "b" * 40

    def test_auto_advance_qa_event_persists_reviewed_head(self, monkeypatch):
        from src.domains.runtime.engine import service
        self._clean()
        self._seed()
        self._patch_live_head(monkeypatch)

        def _fake_dispatch(repo_key, seq, agent_name, evt, **kwargs):
            return {"status": "ok", "seq": seq}

        monkeypatch.setattr("src.domains.runtime.a2a_dispatch.run_a2a_dispatch", _fake_dispatch)
        monkeypatch.setattr("src.api.session_store.set_issue_stage", lambda *a, **k: None)

        seq = service._create_auto_advance_a2a(
            {"repo_key": REPO_KEY, "issue_id": "#5", "event_seq": 3,
             "agent_type": "coding", "pr_number": PR},
            "qa", "default", {})
        assert seq > 0, seq
        with db_lock:
            c = db.cursor()
            c.execute("SELECT payload FROM events WHERE seq=?", (seq,))
            payload = json.loads(c.fetchone()[0])
        assert payload["_review_head_sha"] == HEAD
        assert payload["pr_number"] == PR

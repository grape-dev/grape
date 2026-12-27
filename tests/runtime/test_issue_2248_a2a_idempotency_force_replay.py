from tests.runtime._a2a_guard_support import A2AGuardTestBase


class TestA2AIdempotencyForceReplay2248(A2AGuardTestBase):

    def _body(self, *, key, agent="coding", issue_number="5", force=False):
        body = {
            "agent": agent,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": issue_number,
                "pr_number": "",
                "context": f"Issue #2248 修复轮重派测试 key={key}",
            },
        }
        if key is not None:
            body["idempotency_key"] = key
        if force:
            body["force"] = True
        return body

    def _post(self, client, body):
        return client.post("/api/a2a", json=body)

    def _a2a_event_count(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            return db.cursor().execute(
                "SELECT COUNT(*) FROM events WHERE event_type='a2a_event'"
                " AND repo_key LIKE 'gitcode:owner/repo%'").fetchone()[0]

    def _complete(self, seq):
        from src.domains.runtime.event_store import update_event_complete
        update_event_complete(seq, "completed", result="首轮 QA 完成")

    def _age_event(self, seq, delta="-1 hour"):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE events SET created_at=datetime('now', ?) WHERE seq=?", (delta, seq))
            db.commit()

    def test_no_force_completed_returns_existing(self):
        client = self._setup()
        from src.domains.runtime.event_store import append_event, update_event_complete
        key = "issue-5-a2a-qa-r1"
        seq1 = append_event(
            repo_key="gitcode:owner/repo", event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "context": "首轮"},
            status="completed", idempotency_key=key)
        assert seq1 > 0, seq1
        update_event_complete(seq1, "completed", result="首轮完成")

        r2 = self._post(client, self._body(key=key))
        assert r2.status_code == 200, r2.text
        j2 = r2.json()
        assert j2.get("idempotent") is True, j2
        assert j2.get("seq") == seq1, j2
        assert self._a2a_event_count() == 1

    def test_force_true_replays_terminal_key_hit(self):
        client = self._setup()
        from src.domains.runtime.event_store import append_event, update_event_complete
        key = "issue-5-a2a-qa-r1"
        seq1 = append_event(
            repo_key="gitcode:owner/repo", event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "context": "首轮"},
            status="completed", idempotency_key=key)
        assert seq1 > 0, seq1
        update_event_complete(seq1, "completed", result="首轮完成")

        r2 = self._post(client, self._body(key=key, force=True))
        assert r2.status_code == 200, r2.text
        j2 = r2.json()
        assert j2.get("seq", 0) > 0, j2
        assert j2.get("seq") != seq1, "force 重派必须返回新事件 seq"
        assert not j2.get("idempotent"), j2
        assert self._a2a_event_count() == 2, "force 重派应新增一条事件"

    def test_new_round_key_dispatches_new_event(self):
        client = self._setup()
        from src.domains.runtime.event_store import append_event, update_event_complete
        key1 = "issue-5-a2a-qa-r1"
        seq1 = append_event(
            repo_key="gitcode:owner/repo", event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "context": "首轮"},
            status="completed", idempotency_key=key1)
        assert seq1 > 0, seq1
        update_event_complete(seq1, "completed", result="首轮完成")

        r2 = self._post(client, self._body(key="issue-5-a2a-qa-r2-abc1234"))
        assert r2.status_code == 200, r2.text
        j2 = r2.json()
        assert j2.get("seq", 0) > 0, j2
        assert j2.get("seq") != seq1, j2
        assert not j2.get("idempotent"), j2
        assert self._a2a_event_count() == 2

    def test_force_true_active_hit_still_returns_existing(self):
        client = self._setup()
        from src.domains.runtime.event_store import append_event
        key = "issue-5-a2a-qa-active"
        seq1 = append_event(
            repo_key="gitcode:owner/repo", event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "context": "active"},
            status="running", idempotency_key=key)
        assert seq1 > 0, seq1

        r2 = self._post(client, self._body(key=key, force=True))
        assert r2.status_code == 200, r2.text
        j2 = r2.json()
        assert j2.get("idempotent") is True, j2
        assert j2.get("seq") == seq1, j2
        assert j2.get("existing_status") == "running", j2
        assert j2.get("replayable") is False, j2
        assert self._a2a_event_count() == 1
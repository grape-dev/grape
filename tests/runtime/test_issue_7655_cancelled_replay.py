# -*- coding: utf-8 -*-
"""Issue #7655：补偿置 cancelled 的需求可经同键 A2A 重跑自动重新激活。

覆盖：
- 平台 cancelled 需求 + 同幂等键的 cancelled 事件重跑 → 不被 task_cancelled 拒绝，
  重新激活 Issue（cancelled → processing）并重派新事件；
- 无幂等键的 cancelled 需求仍维持 task_cancelled 拒绝（不误放宽）。
"""
import uuid

from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

_ISSUE_NUMBER = "5"


def _clean_issue():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?",
                  (REPO_KEY, int(_ISSUE_NUMBER)))
        db.commit()


def _seed_issue(status="cancelled"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?",
                  (REPO_KEY, int(_ISSUE_NUMBER)))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, completed_reason) VALUES (0, 'tester', ?, ?, 'replay7655', ?, 'compensation')",
            (REPO_KEY, int(_ISSUE_NUMBER), status))
        db.commit()


def _issue_status():
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
            (REPO_KEY, int(_ISSUE_NUMBER))).fetchone()
    return row[0] if row else ""


class TestCancelledReplay7655(A2AGuardTestBase):

    def _setup(self):
        client = super()._setup()
        # 复用 #2741 夹具：coding 池需存在启用引擎，否则派发前置校验直接落 failed。
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
                "owner_name, status) VALUES (?,?,?, 'global', 'tester', 'active')",
                ("g" + uuid.uuid4().hex, "c-7655-" + uuid.uuid4().hex[:6],
                 "guard-dev"))
            _cid = c.lastrowid
            _rid = int(uuid.uuid4().int % 1000000) + 7600
            c.execute(
                "INSERT INTO agent_runtimes (id, name, status, healthy, installed, "
                "credential_id, last_seen_at, busy_slots, max_concurrent, probe_status) "
                "VALUES (?,?, 'online', 1, 1, ?, datetime('now'), 0, 4, 'ok')",
                (_rid, f"opencode-7655-{_rid}", _cid))
            c.execute(
                "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) "
                "VALUES (?, 'coding', 4, 1)", (_rid,))
            db.commit()
        return client

    def setup_method(self, method):
        _clean_issue()

    def teardown_method(self):
        _clean_issue()
        super().teardown_method()

    def _body(self, *, key=None):
        body = {
            "agent": "coding",
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": _ISSUE_NUMBER,
                "context": "Issue #7655 cancelled replay test",
            },
        }
        if key is not None:
            body["idempotency_key"] = key
        return body

    def _seed_cancelled_event(self, key, *, status="cancelled",
                              issue_id=f"#{_ISSUE_NUMBER}", agent="coding"):
        from src.domains.runtime.event_store import append_event
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event",
            title=f"A2A: {agent}", issue_id=issue_id,
            source="a2a", agent_type=agent, summary=f"A2A: \u2192 {agent}",
            payload={"issue_number": issue_id.lstrip("#"), "context": "seed"},
            status=status, idempotency_key=key)

    def test_same_key_replay_reactivates_cancelled_issue(self):
        client = self._setup()
        _seed_issue("cancelled")
        key = "issue-5-a2a-coding-7655"
        seq1 = self._seed_cancelled_event(key)

        resp = client.post("/api/a2a", json=self._body(key=key))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "task_cancelled", data
        assert int(data.get("seq") or 0) > 0 and data.get("seq") != seq1, data
        assert self._events_for("coding")[0][1] == "superseded", "旧 cancelled 事件应被重派取代"
        assert _issue_status() != "cancelled", "同键重跑应解除 cancelled 终态"

    def test_cancelled_without_replay_key_still_refused(self):
        client = self._setup()
        _seed_issue("cancelled")

        resp = client.post("/api/a2a", json=self._body(key=None))
        data = resp.json()
        assert data.get("skipped") == "task_cancelled", data
        assert _issue_status() == "cancelled", "无幂等键的新信号不得放宽取消门禁"

    def test_same_key_replay_with_failed_or_superseded_reactivates(self):
        for _idx, old_status in enumerate(("failed", "superseded")):
            client = self._setup()
            _seed_issue("cancelled")
            key = f"issue-5-a2a-coding-7655-{old_status}"
            self._seed_cancelled_event(key, status=old_status)

            resp = client.post("/api/a2a", json=self._body(key=key))
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data.get("skipped") != "task_cancelled", (old_status, data)
            assert _issue_status() != "cancelled", (
                old_status, "failed/superseded 放行的重放也必须重激活 cancelled Issue")

    def test_same_key_replay_from_other_issue_does_not_bypass_gate(self):
        client = self._setup()
        _seed_issue("cancelled")
        key = "issue-5-a2a-coding-7655-cross-issue"
        self._seed_cancelled_event(key, issue_id="#6")

        resp = client.post("/api/a2a", json=self._body(key=key))
        data = resp.json()
        assert data.get("skipped") == "task_cancelled", data
        assert _issue_status() == "cancelled", "他单幂等键不得解锁取消门禁"

    def test_same_key_replay_from_other_agent_does_not_bypass_gate(self):
        client = self._setup()
        _seed_issue("cancelled")
        key = "issue-5-a2a-coding-7655-cross-agent"
        self._seed_cancelled_event(key, agent="qa")

        resp = client.post("/api/a2a", json=self._body(key=key))
        data = resp.json()
        assert data.get("skipped") == "task_cancelled", data
        assert _issue_status() == "cancelled", "他 Agent 幂等键不得解锁取消门禁"
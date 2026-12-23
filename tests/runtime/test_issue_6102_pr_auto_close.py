# -*- coding: utf-8 -*-
"""Issue #6102：pulls create auto_close_issues=true 合并时关闭 + 误关可区分原因。

覆盖：
- GitCode（AUTO_CLOSE_ISSUES_AT_CREATE）建 PR 阶段不上传关闭开关，只登记 pending；
- pull_request_merged 事件认领并关闭登记 Issue，且不重复关闭；
- A2A 生命周期门禁在「已关闭但 PR 未合入」时返回 issue_closed_prematurely，
  真实收口仍返回 issue_closed。
"""
from __future__ import annotations

import json

import pytest

from src.domains.runtime import pr_issue_auto_close as pac

RK = "gitcode:test/i6102"
PIPE_RK = "gitcode:test/i6102-pipe"


def _clean():
    with pac.db_lock:
        c = pac.db.cursor()
        c.execute("DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key=?", (RK,))
        pac.db.commit()


class _FakeClient:
    def __init__(self):
        self.states = {}
        self.closed = []

    def get_issue_state(self, issue_number):
        return self.states.get(str(issue_number), "open")

    def close_issue(self, issue_number):
        self.closed.append(issue_number)
        self.states[str(issue_number)] = "closed"
        return {"number": issue_number}


@pytest.fixture(autouse=True)
def _cleanup():
    _clean()
    yield
    _clean()


def test_register_and_close_pending_on_merge(monkeypatch):
    fake = _FakeClient()
    monkeypatch.setattr(pac, "_client_for", lambda repo_key: fake)

    assert pac.register_pending_close(RK, 7, [55, "56"]) == 2
    assert pac.has_pending_close_for_issue(RK, 55) is True

    result = pac.close_pending_on_merge(RK, 7)
    assert sorted(result["closed"]) == ["55", "56"]
    assert sorted(fake.closed) == ["55", "56"]
    # 已关闭后不再重复执行
    assert pac.close_pending_on_merge(RK, 7)["closed"] == []
    assert pac.has_pending_close_for_issue(RK, 55) is False


def test_close_pending_no_registration_is_noop(monkeypatch):
    called = []
    monkeypatch.setattr(pac, "_client_for", lambda repo_key: called.append(repo_key))
    assert pac.close_pending_on_merge(RK, 999) == {"closed": [], "failed": [], "skipped": []}
    assert called == []


def test_create_pull_defers_gitcode_auto_close_and_registers(monkeypatch):
    from src.api import git_repo_api as api
    from src.api.git_repo_api import PRCreateBody

    captured = {}

    def _fake_req(provider, method, url, token, body=None):
        captured["payload"] = body
        return {"number": 8}

    monkeypatch.setattr(api, "_vcs_req", _fake_req)
    monkeypatch.setattr(api, "_repo_token", lambda owner, repo, user, provider: "tok")
    monkeypatch.setattr(api, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(api, "_release_guard_reject", lambda *a, **k: None)
    import src.domains.runtime.qa_gate as qg
    monkeypatch.setattr(qg, "collect_qa_failures", lambda repo_key, related: [])

    body = PRCreateBody(
        title="feat: #6102", head="feat/x", base="weekly-mys",
        body="Closes #55", related_issue_nums=[55], auto_close_issues=True)
    api.create_pull(owner="test", repo="i6102", body=body,
                    user={"id": "u", "username": "bot"}, p="gitcode")

    # 建 PR 阶段不得把关闭开关传到上游
    assert captured["payload"].get("close_related_issue") is False, captured["payload"]
    # 关联关系仍保留（inner_issue_nums）
    assert "inner_issue_nums" in captured["payload"], captured["payload"]

    with pac.db_lock:
        c = pac.db.cursor()
        c.execute(
            "SELECT issue_number, status FROM grape_t_pr_issue_auto_close "
            "WHERE repo_key=? AND pr_number=? ORDER BY issue_number", (RK, 8))
        rows = c.fetchall()
    assert rows == [("55", "pending")], rows


def test_lifecycle_reports_prematurely_when_pending_close(monkeypatch):
    from src.api import a2a_dispatch_idempotency as aid

    pac.register_pending_close(RK, 9, [77])

    out = aid.check_issue_lifecycle(RK, 77, state_reader=lambda *_: "closed")
    assert out["code"] == aid.A2A_ISSUE_CLOSED_PREMATURELY_REASON
    assert out.get("premature") is True

    # 无 pending 登记 → 维持真实收口 issue_closed
    out2 = aid.check_issue_lifecycle(RK, 78, state_reader=lambda *_: "closed")
    assert out2["code"] == aid.A2A_ISSUE_CLOSED_REASON
    assert not out2.get("premature")


def _set_status(pr_num: int, ident: str, status: str, updated_at: str = "") -> None:
    with pac.db_lock:
        c = pac.db.cursor()
        c.execute(
            "UPDATE grape_t_pr_issue_auto_close SET status=?, updated_at=? "
            "WHERE repo_key=? AND pr_number=? AND issue_number=?",
            (status, updated_at or pac._now(), RK, pr_num, ident))
        pac.db.commit()


def test_failed_row_is_retried_and_closed(monkeypatch):
    fake = _FakeClient()
    monkeypatch.setattr(pac, "_client_for", lambda repo_key: fake)

    assert pac.register_pending_close(RK, 11, [80]) == 1
    _set_status(11, "80", pac._FAILED)

    result = pac.close_pending_on_merge(RK, 11)
    assert result["closed"] == ["80"], result
    assert fake.closed == ["80"]
    assert pac.has_pending_close_for_issue(RK, 80) is False


def test_failed_row_already_closed_is_success(monkeypatch):
    fake = _FakeClient()
    fake.states["81"] = "closed"
    monkeypatch.setattr(pac, "_client_for", lambda repo_key: fake)

    pac.register_pending_close(RK, 12, [81])
    _set_status(12, "81", pac._FAILED)

    result = pac.close_pending_on_merge(RK, 12)
    assert result["closed"] == ["81"], result
    assert fake.closed == [], "已关闭不应再次调用 close_issue"


def test_stale_closing_row_is_reclaimed(monkeypatch):
    fake = _FakeClient()
    monkeypatch.setattr(pac, "_client_for", lambda repo_key: fake)

    pac.register_pending_close(RK, 13, [82])
    _set_status(13, "82", pac._CLOSING, "2000-01-01T00:00:00+00:00")

    result = pac.close_pending_on_merge(RK, 13)
    assert result["closed"] == ["82"], result
    assert fake.closed == ["82"]


def test_fresh_closing_row_is_not_reclaimed(monkeypatch):
    fake = _FakeClient()
    monkeypatch.setattr(pac, "_client_for", lambda repo_key: fake)

    pac.register_pending_close(RK, 14, [83])
    _set_status(14, "83", pac._CLOSING)

    result = pac.close_pending_on_merge(RK, 14)
    assert result == {"closed": [], "failed": [], "skipped": []}
    assert fake.closed == [], "在途 closing 不得被并发重试"


def _merge_payload(pr_num: int = 42) -> bytes:
    return json.dumps({
        "object_attributes": {
            "iid": pr_num, "number": pr_num, "action": "merge",
            "state": "merged", "target_branch": "weekly-mys",
            "source_branch": "feat/issue-42", "title": "fix: #42",
        },
        "project": {"path_with_namespace": "test/i6102-pipe"},
        "user": {"username": "human_user"},
    }).encode()


def test_run_pipeline_merge_closes_before_ledger_early_return(monkeypatch):
    """RUN_PIPELINE 集成：合入事件在台账/路由早退前即触发 pending 关闭。"""
    with pac.db_lock:
        c = pac.db.cursor()
        c.execute("DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key=?", (PIPE_RK,))
        pac.db.commit()
    pac.register_pending_close(PIPE_RK, 42, [90])

    fake = _FakeClient()
    monkeypatch.setattr(pac, "_client_for", lambda repo_key: fake)

    import src.domains.runtime.pipeline.event_pipeline as ep
    from unittest.mock import patch

    with patch("src.domains.runtime.engine.engine_select.pick_engine", return_value=None), \
         patch("src.domains.mgmt.user.db.get_agent_bot_token", return_value=""), \
         patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        ep.run_pipeline(_merge_payload(), {"X-GitCode-Event": "Merge Request Hook"},
                        account="test/i6102-pipe")

    assert fake.closed == ["90"], "合入事件必须在台账早退前触发关闭"
    assert pac.has_pending_close_for_issue(PIPE_RK, 90) is False
    with pac.db_lock:
        c = pac.db.cursor()
        c.execute("DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key=?", (PIPE_RK,))
        pac.db.commit()


class TestA2APrematureClosedEndpoint:
    """A2A 端点集成：误提前关闭返回 issue_closed_prematurely 且回填 issue 编号。"""

    def _clean_issue_rows(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=5",
                      ("gitcode:owner/repo",))
            db.commit()
        with pac.db_lock:
            c = pac.db.cursor()
            c.execute("DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key=?",
                      ("gitcode:owner/repo",))
            pac.db.commit()

    def _seed_closed_issue(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
                "status, completed_reason) VALUES (0, 'tester', ?, 5, 'premature', "
                "'completed', 'issue_closed')", ("gitcode:owner/repo",))
            db.commit()

    def setup_method(self, method):
        self._clean_issue_rows()

    def teardown_method(self):
        self._clean_issue_rows()

    def test_endpoint_reports_prematurely_and_backfills_issue_number(self):
        from tests.runtime._a2a_guard_support import A2AGuardTestBase
        base = A2AGuardTestBase()
        client = base._setup()
        try:
            self._seed_closed_issue()
            assert pac.register_pending_close("gitcode:owner/repo", 9, [5]) == 1
            resp = client.post("/api/a2a", json={
                "agent": "coding",
                "payload": {
                    "repository": "owner/repo", "account": "owner/repo",
                    "issue_number": "5", "context": "premature close",
                },
            })
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["skipped"] == "issue_closed_prematurely", data
            assert data["reason_code"] == "issue_closed_prematurely", data
            assert data["error_code"] == "A2A_ISSUE_CLOSED", data
            assert data["retryable"] is False, data
            assert str((data.get("detail") or {}).get("issue_number")) == "5", data
            assert base._events_for("coding") == [], "误关不得创建新任务"
        finally:
            base._clean()


GATE_RK = "gitcode:test/i6543-gate"
GATE_PR = 20


def _clean_gate():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for t in ("issue", "managed_repos", "devops_pipeline_scene"):
            c.execute(f"DELETE FROM {t} WHERE repo_key=?", (GATE_RK,))
        db.commit()
    with pac.db_lock:
        c = pac.db.cursor()
        c.execute("DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key=?", (GATE_RK,))
        pac.db.commit()


def _seed_gate_scene(scene_id: str, nodes: list) -> None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, bot_username) "
            "VALUES (?, 'test', 'i6543-gate', 'test/i6543-gate', 0, ?, '', 'wt-6543', 'grape_bot')",
            (GATE_RK, scene_id))
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active, pr_subscription_enabled, advanced_options) "
            "VALUES (?,?,?,?,1,0,?)",
            (scene_id, scene_id, GATE_RK, json.dumps(nodes),
             json.dumps({"work_branch": "weekly-mys"})))
        db.commit()


def _seed_gate_issue(issue_number: int, stage: str = "coding",
                     status: str = "processing") -> None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, completed_reason, stage, owner_agent, release_result) "
            "VALUES (0, 'tester', ?, ?, 'gate', ?, NULL, ?, ?, NULL)",
            (GATE_RK, issue_number, status, stage, stage or "coding"))
        db.commit()


def _gate_row(issue_number: int):
    with pac.db_lock:
        row = pac.db.cursor().execute(
            "SELECT status, reason FROM grape_t_pr_issue_auto_close "
            "WHERE repo_key=? AND pr_number=? AND issue_number=?",
            (GATE_RK, GATE_PR, str(issue_number))).fetchone()
    return row


class TestDownstreamSreCloseGate:
    """Issue #6543：下游 sre 未派发/待发布时不得提前关闭关联 Issue。"""

    def setup_method(self, method):
        _clean_gate()

    def teardown_method(self):
        _clean_gate()

    def test_defer_close_when_sre_downstream_pending(self, monkeypatch):
        fake = _FakeClient()
        monkeypatch.setattr(pac, "_client_for", lambda repo_key: fake)
        _seed_gate_scene("scene-gate-sre", [
            {"tag": "coding", "id": "coding", "skill": "coding-cli", "enabled": True},
            {"tag": "sre", "id": "sre", "skill": "sre-cli", "enabled": True},
        ])
        _seed_gate_issue(55, stage="coding")
        assert pac.register_pending_close(GATE_RK, GATE_PR, [55]) == 1

        result = pac.close_pending_on_merge(GATE_RK, GATE_PR)

        assert result["closed"] == [], result
        assert result["skipped"] == ["55"], result
        assert fake.closed == [], "sre 未派发前不得关闭 Issue"
        assert _gate_row(55) == ("pending", "downstream_sre_pending")

    def test_close_proceeds_without_sre_downstream(self, monkeypatch):
        fake = _FakeClient()
        monkeypatch.setattr(pac, "_client_for", lambda repo_key: fake)
        _seed_gate_scene("scene-gate-no-sre", [
            {"tag": "coding", "id": "coding", "skill": "coding-cli", "enabled": True},
        ])
        _seed_gate_issue(56, stage="coding")
        assert pac.register_pending_close(GATE_RK, GATE_PR, [56]) == 1

        result = pac.close_pending_on_merge(GATE_RK, GATE_PR)

        assert result["closed"] == ["56"], result
        assert fake.closed == ["56"], "无 sre 下游场景维持原关闭行为"
        assert _gate_row(56) == ("closed", "merged")

    def test_close_proceeds_after_release(self, monkeypatch):
        fake = _FakeClient()
        monkeypatch.setattr(pac, "_client_for", lambda repo_key: fake)
        _seed_gate_scene("scene-gate-released", [
            {"tag": "sre", "id": "sre", "skill": "sre-cli", "enabled": True},
        ])
        _seed_gate_issue(57, stage="sre")
        assert pac.register_pending_close(GATE_RK, GATE_PR, [57]) == 1

        result = pac.close_pending_on_merge(GATE_RK, GATE_PR)

        assert result["closed"] == ["57"], result
        assert fake.closed == ["57"], "已进入 sre 阶段（已派发）允许收口"
        assert _gate_row(57) == ("closed", "merged")

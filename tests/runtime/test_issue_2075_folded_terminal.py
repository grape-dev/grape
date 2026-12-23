# -*- coding: utf-8 -*-
"""Issue #2075：折叠承载 PR 合入后终结被折叠 Issue 并抑制派发。

覆盖：
- PR 侧 ``folded-in`` 与 Issue 侧 ``folded-into`` 双向反查，单行解析不吞下一行数字；
- 合入确认（merged）是终结硬前置，普通 PR / 未合入 PR 不改动任何 Issue；
- 幂等：merge 重放不二次改状态、不重复评论、不重复关闭；
- coding 终态回报兜底：否定语义不终结，未合入只留痕，合入且结构化字段命中才终结；
- 派发抑制：终结后 ``is_fold_terminal`` / ``check_fold_terminal`` 命中。
"""
from __future__ import annotations

import pytest

from src.domains.runtime import pr_issue_auto_close as pac
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

RK = "gitcode:test/i2075"


def _clean():
    with pac.db_lock:
        c = pac.db.cursor()
        c.execute("DELETE FROM grape_t_folded_terminal WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (RK,))
        pac.db.commit()


def _insert_issue(number, *, status="processing", stage="coding",
                  description=""):
    with pac.db_lock:
        c = pac.db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage) VALUES (?,?,?,?,?,?,?,?)",
            ("1", "tester", RK, int(number), f"issue {number}", description, status, stage))
        pac.db.commit()


def _issue_row(number):
    with pac.db_lock:
        return pac.db.cursor().execute(
            "SELECT status, completed_reason, stage, owner_agent FROM issue "
            "WHERE repo_key=? AND issue_number=?", (RK, int(number))).fetchone()


class _FakeClient:
    def __init__(self, *, merged=True, body=""):
        self.merged = merged
        self.body = body
        self.comments = []
        self.closed = []

    def get_pr(self, number):
        return {"number": int(number),
                "merged": self.merged,
                "state": "merged" if self.merged else "open",
                "body": self.body}

    def post_issue_comment(self, issue_number, body):
        self.comments.append((int(issue_number), body))
        return {"id": len(self.comments)}

    def get_issue_state(self, issue_number):
        return "closed" if int(issue_number) in self.closed else "open"

    def close_issue(self, issue_number):
        self.closed.append(int(issue_number))
        return {"number": int(issue_number)}


@pytest.fixture(autouse=True)
def _cleanup():
    _clean()
    yield
    _clean()


def test_parse_markers_stop_at_line_boundary():
    assert pac.parse_folded_in("folded-in: #5001\n20261112") == {"5001"}
    assert pac.parse_folded_in("folded-in: #1, #2") == {"1", "2"}
    assert pac.parse_folded_in("folded-in: 1, 2") == {"1", "2"}
    assert pac.parse_folded_in("no folded marker") == set()
    assert pac.parse_folded_into("说明 folded-into: #42 结束") == {"42"}


def test_merge_finalizes_folded_issue_idempotently():
    _insert_issue(4001, description="folded-into: 999")
    fake = _FakeClient(merged=True, body="folded-in: #4001")

    first = pac.finalize_folded_on_merge(RK, 999, client=fake)
    assert first["folded_issues"] == [4001]
    assert first["finalized"][0]["status"] == "done"

    row = _issue_row(4001)
    assert row[0] == "completed"
    assert row[1] == pac._REASON_FOLDED
    assert row[2] == "done"
    # stage 推进方必须是 agent 名，不能写事件来源
    assert row[3] == "issue"
    assert fake.comments and fake.closed == [4001]
    assert pac.is_fold_terminal(RK, 4001) is True

    # C3 审计：终结成功应写 folded_issue_finalize 审计行
    from src.domains.mgmt.auth.audit import EVENT_TYPES, db as audit_db, db_lock as audit_lock
    assert "folded_issue_finalize" in EVENT_TYPES
    with audit_lock:
        rows = audit_db.cursor().execute(
            "SELECT event_type, detail FROM audit_logs "
            "WHERE event_type='folded_issue_finalize' "
            "ORDER BY seq DESC LIMIT 1").fetchone()
    assert rows is not None, "folded_issue_finalize audit row not written"
    import json
    detail = json.loads(rows[1])
    assert detail["repo_key"] == RK
    assert detail["issue_number"] == "4001"
    assert detail["carrier_pr"] == "999"
    assert detail["status"] == "done"

    replay = pac.finalize_folded_on_merge(RK, 999, client=fake)
    # 已终结的 Issue 不再进入候选，重放不产生二次变更/评论/关闭。
    assert replay["finalized"] == []
    assert len(fake.comments) == 1
    assert fake.closed == [4001]


def test_issue_side_only_marker_is_resolved_locally():
    _insert_issue(4002, description="cleanup folded-into: 888 done")
    fake = _FakeClient(merged=True)

    res = pac.finalize_folded_on_merge(RK, 888, client=fake)
    assert res["folded_issues"] == [4002]
    assert _issue_row(4002)[0] == "completed"


def test_folded_marker_survives_full_active_window():
    # 非折叠行先塞满扫描窗口、折叠标记排在最后：若 SQL 先 LIMIT 再过滤，
    # 该候选会被截断漏检 —— 正是 #2075 要消除的被折叠 Issue 静默漏关。
    for n in range(4100, 4100 + pac._FOLD_LOCAL_SCAN_LIMIT + 5):
        _insert_issue(n, description=f"ordinary issue {n}")
    _insert_issue(9999, description="folded-into: 611")

    assert pac._local_folded_candidates(RK, 611) == {"9999"}


def test_unmerged_pr_leaves_issue_untouched():
    _insert_issue(4003, description="folded-into: 777")
    fake = _FakeClient(merged=False, body="folded-in: #4003")

    res = pac.finalize_folded_on_merge(RK, 777, client=fake)
    assert res["status"] == "skipped:not_merged"
    assert _issue_row(4003)[0] == "processing"
    assert pac.is_fold_terminal(RK, 4003) is False


def test_ordinary_pr_without_folded_marker_is_noop():
    _insert_issue(4006, description="ordinary issue")
    fake = _FakeClient(merged=True, body="Closes #4006")

    res = pac.finalize_folded_on_merge(RK, 601, client=fake)
    assert res["finalized"] == []
    assert _issue_row(4006)[0] == "processing"


def test_pending_review_is_not_finalized():
    _insert_issue(4007, status="pending_review", stage="pending_review",
                  description="folded-into: 602")
    fake = _FakeClient(merged=True, body="folded-in: #4007")

    res = pac.finalize_folded_on_merge(RK, 602, client=fake)
    # pending_review 已离开 coding，反查候选即排除，不改状态、不落标记。
    assert res["finalized"] == []
    assert _issue_row(4007)[0] == "pending_review"
    assert pac.is_fold_terminal(RK, 4007) is False


def test_coding_report_negative_wording_is_not_finalized():
    _insert_issue(4004, description="folded-into: 999")
    fake = _FakeClient(merged=True)

    res = pac.consume_coding_fold_report(
        RK, "#4004", "folded-terminal 未命中，承载 PR #999 保持打开", {}, client=fake)
    assert res["status"] == "skipped:no_report"
    assert _issue_row(4004)[0] == "processing"
    assert pac.is_fold_terminal(RK, 4004) is False
    assert fake.comments == []


def test_coding_report_requires_merged_confirmation():
    _insert_issue(4005, description="folded-into: 999")
    fake = _FakeClient(merged=False)

    res = pac.consume_coding_fold_report(
        RK, "#4005", "", {"folded_terminal_pr": 999}, client=fake)
    assert res["status"] == "skipped:not_merged"
    assert _issue_row(4005)[0] == "processing"
    assert pac.is_fold_terminal(RK, 4005) is False


def test_coding_report_with_merged_pr_finalizes():
    _insert_issue(4008, description="folded-into: 603")
    fake = _FakeClient(merged=True)

    res = pac.consume_coding_fold_report(
        RK, "#4008", "", {"folded_terminal_pr": 603}, client=fake)
    assert res["status"] == "done"
    assert _issue_row(4008)[0] == "completed"
    assert pac.is_fold_terminal(RK, 4008) is True


def test_pending_fold_marker_survives_generic_registration_and_replays():
    _insert_issue(4010, description="folded-into: 605")
    assert pac._claim_fold(RK, 605, 4010, pac._FOLD_SOURCE_MERGE)
    # 模拟认领后进程中断：本地未改，终结行停在 pending。
    pac._mark_fold(RK, 605, 4010, pac._PENDING, pac._FOLD_SOURCE_MERGE)
    # 普通「合入后自动关闭」登记同一键，不得覆盖折叠终结行。
    assert pac.register_pending_close(RK, 605, [4010]) == 1
    assert pac.is_fold_terminal(RK, 4010) is True

    fake = _FakeClient(merged=True, body="folded-in: #4010")
    res = pac.finalize_folded_on_merge(RK, 605, client=fake)
    assert res["finalized"][0]["status"] == "done"
    assert _issue_row(4010)[0] == "completed"
    assert fake.comments and fake.closed == [4010]


def test_vcs_close_failure_stays_retryable_without_duplicate_comment():
    _insert_issue(4011, description="folded-into: 606")

    class _CloseFailOnce(_FakeClient):
        def __init__(self):
            super().__init__(merged=True, body="folded-in: #4011")
            self.fail_next = True

        def close_issue(self, issue_number):
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("vcs unavailable")
            return super().close_issue(issue_number)

    fake = _CloseFailOnce()
    first = pac.finalize_folded_on_merge(RK, 606, client=fake)
    assert first["finalized"][0]["status"] == "partial:close_failed"
    assert pac.is_fold_terminal(RK, 4011) is True
    assert len(fake.comments) == 1

    replay = pac.finalize_folded_on_merge(RK, 606, client=fake)
    assert replay["finalized"][0]["status"] == "done"
    assert fake.closed == [4011]
    assert len(fake.comments) == 1


def test_dispatch_guard_reports_carrier_pr():
    _insert_issue(4009, description="folded-into: 604")
    fake = _FakeClient(merged=True)
    pac.finalize_folded_on_merge(RK, 604, client=fake)

    marker = pac.check_fold_terminal(RK, 4009, "coding", detail_prefix="test")
    assert marker["carrier_pr"] == "604"
    assert pac.get_fold_terminal(RK, 4009)["carrier_pr"] == "604"

class TestFoldedDispatchGuard(A2AGuardTestBase):
    """端到端：marker 存在时 /api/a2a 派发被短路，force 也不能绕过。"""

    def _body(self, force=False):
        body = {
            "agent": "coding",
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": "",
                "context": "Issue #2075 folded dispatch guard",
            },
        }
        if force:
            body["force"] = True
        return body

    def _seed_marker(self):
        self._drop_marker()
        assert pac._claim_fold(REPO_KEY, 917, "5", pac._FOLD_SOURCE_MERGE)

    def _drop_marker(self):
        with pac.db_lock:
            pac.db.cursor().execute(
                "DELETE FROM grape_t_folded_terminal WHERE repo_key=?",
                (REPO_KEY,))
            pac.db.cursor().execute(
                "DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key=?",
                (REPO_KEY,))
            pac.db.commit()

    def test_folded_terminal_blocks_dispatch_even_with_force(self):
        client = self._setup()
        self._seed_marker()
        try:
            for force in (False, True):
                resp = client.post("/api/a2a", json=self._body(force=force))
                assert resp.status_code == 200, resp.text
                data = resp.json()
                assert data["skipped"] == "folded_terminal", data
                assert data["carrier_pr"] == "917", data
        finally:
            self._drop_marker()

    def test_run_a2a_dispatch_short_circuits_on_marker(self):
        self._seed_marker()
        try:
            from src.domains.runtime.a2a_dispatch import run_a2a_dispatch
            res = run_a2a_dispatch(REPO_KEY, 0, "coding", {}, issue_number="5")
            assert res["status"] == "skipped", res
            assert res["skipped"] == "folded_terminal", res
            assert res["carrier_pr"] == "917", res
        finally:
            self._drop_marker()

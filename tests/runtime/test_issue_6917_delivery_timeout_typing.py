"""Issue #6917：交付核验超时/无 PR 分型、退避预算、慢查询与二次归因抑制。

缺陷：PR 查询超时（>15s）被 fail-closed 判成 ``CODING_DELIVERY_UNVERIFIED`` 并叠加
``MissingTasksComplete`` 二次归因，失败事件 ``next_step`` 为空。修复后：

- 超时携带 ``PR_QUERY_TIMEOUT`` 分型与可重试动作，与「确认无关联 PR」分开；
- 有界指数退避（默认三次，1s/2s/4s 中的两段等待）受总预算约束；
- 单次查询越过慢阈值打日志 + 计数指标；
- 交付核验已定性根因时不再叠加 ``MissingTasksComplete``。
"""
import os
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from src.domains.runtime.engine import delivery_verify as dv

REPO = "gitcode:i6917/dev-repo"
VERIFY_SKILL = "atomcode-bug-fix"


@pytest.fixture(autouse=True)
def _env_default(monkeypatch):
    for name in (dv.ENV_DELIVERY_VERIFY_SKILLS, dv.ENV_DELIVERY_VERIFY_TIMEOUT,
                 dv.ENV_DELIVERY_VERIFY_ATTEMPTS, dv.ENV_DELIVERY_VERIFY_BACKOFF,
                 dv.ENV_DELIVERY_VERIFY_TOTAL_BUDGET,
                 dv.ENV_DELIVERY_VERIFY_SLOW_QUERY):
        monkeypatch.delenv(name, raising=False)


def _pr(num, issue, state="open"):
    return {"number": num, "state": state, "title": f"pr #{num}",
            "issues": [{"number": issue}]}


class TestTimeoutTyping:
    def _timeout_result(self, monkeypatch):
        monkeypatch.setattr(
            dv, "find_delivery_prs",
            lambda repo_key, n: ([], f"{dv.DELIVERY_QUERY_TIMEOUT_MARKER}（>15s，第 3 次）"))
        return dv.verify_coding_delivery(REPO, "#6917", "coding", VERIFY_SKILL)

    def test_timeout_is_retryable_and_not_failed(self, monkeypatch):
        r = self._timeout_result(monkeypatch)
        assert r["error_code"] == "PR_QUERY_TIMEOUT"
        assert r["code"] == dv.DELIVERY_CODE_PR_QUERY_PENDING
        assert r["pending_recheck"] is True
        assert r["retryable"] is True
        assert r["suggested_action"]
        assert r["next_step"], "超时耗尽必须给出可执行的 next_step"
        assert dv.is_delivery_unverified(r) is False

    def test_timeout_entry_carries_retry_action(self, monkeypatch):
        r = self._timeout_result(monkeypatch)
        entry = dv.pending_recheck_entry(r, VERIFY_SKILL)
        assert entry["error_code"] == dv.DELIVERY_PENDING_RECHECK_CODE
        assert entry["timeout_error_code"] == "PR_QUERY_TIMEOUT"
        assert entry["retryable"] is True
        assert entry["suggested_action"]
        assert entry["next_step"]

    def test_timeout_first_line_differs_from_no_pr(self, monkeypatch):
        msg = dv.not_delivered_message(self._timeout_result(monkeypatch))
        assert msg.startswith("⚠️ 交付未核验（PR_QUERY_TIMEOUT）：PR 查询超时"), msg
        assert "已确认无关联 PR" not in msg


class TestConfirmedNoPrTyping:
    def _no_pr_result(self, monkeypatch, entered_via_a2a=True):
        monkeypatch.setattr(dv, "find_delivery_prs", lambda repo_key, n: ([], ""))
        return dv.verify_coding_delivery(
            REPO, "#6917", "coding", VERIFY_SKILL, entered_via_a2a=entered_via_a2a)

    def test_no_pr_is_not_retryable_and_next_step_actionable(self, monkeypatch):
        r = self._no_pr_result(monkeypatch)
        assert r["code"] == dv.DELIVERY_CODE_ZERO_DELIVERY
        assert r["retryable"] is False
        assert r["next_step"], "确认无 PR 必须给出补建 PR/人工复核的下一步"
        assert dv.is_delivery_unverified(r) is True

    def test_no_pr_entry_error_code_is_unverified(self, monkeypatch):
        r = self._no_pr_result(monkeypatch)
        entry = dv.delivery_unverified_error_entry(r, VERIFY_SKILL)
        assert entry["error_code"] == "CODING_DELIVERY_UNVERIFIED"
        assert entry["next_step"]

    def test_no_pr_first_line_differs_from_timeout(self, monkeypatch):
        msg = dv.not_delivered_message(self._no_pr_result(monkeypatch))
        assert msg.startswith("⚠️ 已确认无关联 PR，Coding 未交付"), msg
        assert "交付未核验" not in msg

    def test_non_a2a_no_linked_pr_keeps_plain_prefix(self, monkeypatch):
        r = self._no_pr_result(monkeypatch, entered_via_a2a=False)
        assert r["code"] == dv.DELIVERY_CODE_NO_LINKED_PR
        msg = dv.not_delivered_message(r)
        assert msg.startswith("⚠️ 已确认无关联 PR，Coding 未交付"), msg


class TestBackoffAndBudget:
    def test_retries_with_exponential_backoff(self, monkeypatch):
        import time as _time

        monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_TIMEOUT, "0.01")
        sleeps = []
        real_sleep = _time.sleep

        def _record_backoff(seconds):
            real_sleep(seconds)
            if seconds >= 0.5:
                sleeps.append(seconds)

        monkeypatch.setattr(dv.time, "sleep", _record_backoff)
        calls = {"n": 0}

        def _blocking(repo_key, issue_number):
            calls["n"] += 1
            real_sleep(0.05)
            return [], ""

        monkeypatch.setattr(dv, "_find_delivery_prs_now", _blocking)
        prs, err = dv.find_delivery_prs(REPO, 6917)
        assert prs == [] and err.startswith(dv.DELIVERY_QUERY_TIMEOUT_MARKER)
        assert calls["n"] == 3, calls
        assert sleeps == [1.0, 2.0], sleeps

    def test_total_budget_stops_retries(self, monkeypatch):
        monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_TIMEOUT, "1.2")
        monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_TOTAL_BUDGET, "1")
        monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_BACKOFF, "0")
        calls = {"n": 0}

        def _blocking(repo_key, issue_number):
            calls["n"] += 1
            dv.time.sleep(2.0)
            return [], ""

        monkeypatch.setattr(dv, "_find_delivery_prs_now", _blocking)
        _, err = dv.find_delivery_prs(REPO, 6917)
        assert err.startswith(dv.DELIVERY_QUERY_TIMEOUT_MARKER)
        assert calls["n"] == 1, calls


class TestSlowQueryObservability:
    def test_slow_attempt_bumps_metric(self, monkeypatch):
        monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_TIMEOUT, "1")
        monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_SLOW_QUERY, "0.01")
        bumped = []
        monkeypatch.setattr(dv, "_bump_slow_query_metric", lambda rk: bumped.append(rk))

        def _slow(repo_key, issue_number):
            dv.time.sleep(0.03)
            return [_pr(3001, 6917)], ""

        monkeypatch.setattr(dv, "_find_delivery_prs_now", _slow)
        prs, err = dv.find_delivery_prs(REPO, 6917)
        assert err == "" and prs == [_pr(3001, 6917)]
        assert bumped == [REPO], bumped


class TestRetryableQueryFailure:
    def _set_fast(self, monkeypatch):
        monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_TIMEOUT, "2")
        monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_BACKOFF, "0")

    def test_5xx_is_retried_then_succeeds(self, monkeypatch):
        self._set_fast(monkeypatch)
        calls = {"n": 0}

        def _flaky(repo_key, issue_number):
            calls["n"] += 1
            if calls["n"] < 3:
                return [], f"{dv.DELIVERY_QUERY_RETRYABLE_MARKER}（upstream_error）：HTTP 502"
            return [_pr(3009, 6917)], ""

        monkeypatch.setattr(dv, "_find_delivery_prs_now", _flaky)
        prs, err = dv.find_delivery_prs(REPO, 6917)
        assert err == "" and prs == [_pr(3009, 6917)]
        assert calls["n"] == 3, "5xx 必须按有界退避重试直至成功"

    def test_terminal_query_failure_not_retried(self, monkeypatch):
        self._set_fast(monkeypatch)
        calls = {"n": 0}

        def _denied(repo_key, issue_number):
            calls["n"] += 1
            return [], "PR 查询失败：HTTP 403"

        monkeypatch.setattr(dv, "_find_delivery_prs_now", _denied)
        prs, err = dv.find_delivery_prs(REPO, 6917)
        assert prs == [] and err.startswith("PR 查询失败")
        assert calls["n"] == 1, "鉴权类确定性失败不得重试"


class TestPendingSurfacedAtEventLayer:
    WSEQ = 96917
    WTASK = "t_i6917_worker"

    def _seed(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (self.WTASK,))
            c.execute("DELETE FROM events WHERE seq=?", (self.WSEQ,))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, issue_id, "
                "agent_type, event_type, status, prompt, cwd, skill, event_seq, started_at) "
                "VALUES (?, 'sess-6917', 0, ?, '#6917', 'coding', 'a2a_event', 'running', "
                "'p', '/tmp', ?, ?, '2026-12-15T00:00:00+00:00')",
                (self.WTASK, REPO, VERIFY_SKILL, self.WSEQ))
            c.execute(
                "INSERT INTO events (seq, repo_key, issue_id, event_type, agent_type, status, "
                "summary, result) VALUES (?,?,?,?,?, 'running', 'A2A: → coding', '')",
                (self.WSEQ, REPO, "#6917", "a2a_event", "coding"))
            db.commit()

    def test_completed_event_carries_timeout_marker_and_failure_info(self, monkeypatch):
        import json
        import src.api.event_archive as event_archive
        import src.domains.runtime.issues_center as api_issues_center
        import src.domains.mgmt.vcs as mgmt_vcs
        import src.domains.runtime.engine.backend_health as backend_health
        import src.domains.runtime.engine.service as svc
        import src.domains.runtime.pipeline.event_pipeline as ep
        from src.kernel.session_manager import db, db_lock

        monkeypatch.setattr(svc, "_schedule_auto_advance_after_complete", lambda *a, **k: None)
        monkeypatch.setattr(backend_health, "note_task_success", lambda *a, **k: None)
        monkeypatch.setattr(event_archive, "finalize_event_archive", lambda *a, **k: None)
        monkeypatch.setattr(api_issues_center, "finalize_issue_to_pending_review",
                            lambda *a, **k: "noop:not_last_node")
        monkeypatch.setattr(ep, "_post_result_to_issue", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_sync_issue_comments_to_conversation", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_post_subtask_completion_to_parent", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_post_all_subtasks_done", lambda *a, **k: None)
        monkeypatch.setattr(mgmt_vcs, "create_provider_from_repo_key", lambda *a, **k: None)
        monkeypatch.setattr(
            dv, "find_delivery_prs",
            lambda rk, n: ([], f"{dv.DELIVERY_QUERY_TIMEOUT_MARKER}（>15s，第 3 次）"))

        self._seed()
        svc.complete_task(self.WTASK, json.dumps({"actions": ["x"], "conclusion": "done"}),
                          exit_code=0)

        with db_lock:
            prow = db.cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (self.WTASK,)).fetchone()
            erow = db.cursor().execute(
                "SELECT status, result, failure_info FROM events WHERE seq=?",
                (self.WSEQ,)).fetchone()
        assert prow[0] == "completed", "超时不计失败"
        assert erow[0] == "completed"
        assert erow[1].startswith("⚠️ 交付未核验（PR_QUERY_TIMEOUT）"), erow[1]
        finfo = json.loads(erow[2] or "{}")
        assert finfo.get("error_code") == "PR_QUERY_TIMEOUT", finfo
        assert finfo.get("next_step"), finfo


class TestPendingRecheckClosure:
    def test_sweep_resolves_pending_record_once_pr_visible(self, monkeypatch):
        import json
        from src.domains.runtime.engine.transient_retry import _append_task_error
        from src.kernel.session_manager import db, db_lock

        tid = "t_i6917_pending_sweep"
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, issue_id, "
                "agent_type, event_type, status, prompt, cwd, skill, event_seq, started_at, "
                "completed_at) VALUES (?, 'sess-6917', 0, ?, '#6917', 'coding', 'a2a_event', "
                "'completed', 'p', '/tmp', ?, 0, '2026-12-15T00:00:00+00:00', "
                "'2026-12-15T00:10:00+00:00')",
                (tid, REPO, VERIFY_SKILL))
            db.commit()
        _append_task_error(tid, dv.pending_recheck_entry(
            {"code": dv.DELIVERY_CODE_PR_QUERY_PENDING, "issue_number": 6917,
             "repo_key": REPO}, VERIFY_SKILL))

        monkeypatch.setattr(dv, "find_delivery_prs", lambda rk, n: ([_pr(3011, 6917)], ""))
        resolved = dv.recheck_pending_deliveries_once(limit=50)
        assert resolved >= 1

        with db_lock:
            row = db.cursor().execute(
                "SELECT errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()
        errs = json.loads(row[0] or "[]")
        rec = [e for e in errs if isinstance(e, dict) and e.get("issue") == 6917]
        assert rec and rec[0]["error_code"] == dv.DELIVERY_RECHECK_RESOLVED_CODE, errs
        assert rec[0]["resolved_prs"] == [3011]


class TestSuppressSecondaryAttribution:
    def _messages(self):
        return [{"type": "text", "content": "已完成实现，正在收尾"}]

    def _apply(self, info):
        from src.domains.runtime.agents.tasks_complete_check import (
            apply_missing_tasks_complete)
        return apply_missing_tasks_complete(
            info, messages=self._messages(), exit_code=1, agent_type="coding")

    def test_delivery_error_code_blocks_missing_tasks_complete(self):
        info = {"error_type": "DeliveryVerificationUnverified", "phase": "execution",
                "message": "⚠️ 已确认无关联 PR，Coding 未交付：无关联 PR",
                "error_code": "CODING_DELIVERY_UNVERIFIED"}
        out = self._apply(info)
        assert out is info, "交付核验已定性根因时不得改写归因"

    def test_timeout_error_code_blocks_missing_tasks_complete(self):
        info = {"error_type": "DeliveryVerificationUnverified", "phase": "execution",
                "message": "PR 查询超时", "error_code": "PR_QUERY_TIMEOUT"}
        out = self._apply(info)
        assert out is info

    def test_delivery_message_blocks_without_error_code(self):
        info = {"error_type": "ProcessExitError", "phase": "execution",
                "message": "⚠️ Coding 未交付：Issue #6917 在托管平台无关联 PR"}
        out = self._apply(info)
        assert out is info

    def test_plain_failure_still_attributed(self):
        info = {"error_type": "ProcessExitError", "phase": "execution",
                "message": "任务异常中断"}
        out = self._apply(info)
        assert out["error_type"] == "MissingTasksComplete"
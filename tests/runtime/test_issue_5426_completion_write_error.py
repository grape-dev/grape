"""Issue #5426：收尾写操作 503/熔断不得吞掉产出或伪装成功。

覆盖：
- 终态推导把「completed + 收尾写操作错误文本」判为 completed_with_errors，不计成功；
- 长结论顺带提到 503 不误判；
- complete_task 端到端：result 保留任务消息里的既有产出，错误单独落 errors/
  failure_info，事件状态不按纯成功口径判定。
"""
import json
import os
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_i5426_result.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

REPO = "gitcode:i5426/dev-repo"
SEQ = 95426
TASK = "t_i5426_worker"
TASK2 = "t_i5426_worker_2"
SEQ2 = 95427
TASK3 = "t_i5426_worker_3"
SEQ3 = 95428
RID = 542601
HEALTH_RID = 542602
ERROR_TEXT = "API call failed after 3 retries: HTTP 503: circuit breaker open for credential"
ERROR_TEXT_GATEWAY = ("HTTP 503 service unavailable: credential circuit breaker "
                      "open, retries exhausted")


def _seed_runtime(rid=RID):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_engine_lifecycle_audit WHERE runtime_id=?", (rid,))
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
        c.execute(
            "INSERT INTO agent_runtimes (id, name, status, healthy, installed, "
            "credential_id, scope, owner_id) "
            "VALUES (?, ?, 'online', 1, 1, 0, 'global', '')",
            (rid, f"i5426-runtime-{rid}"))
        db.commit()


def _seed_task(agent_type="qa", *, task_id=TASK, seq=SEQ,
               runtime_id=RID, reset_runtime=True):
    if reset_runtime:
        _seed_runtime(runtime_id)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id=?", (task_id,))
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, issue_id, "
            "agent_type, event_type, status, prompt, cwd, skill, event_seq, started_at, "
            "failure_category) "
            "VALUES (?, 'sess-5426', ?, ?, '#5426', ?, 'a2a_event', 'running', 'p', '/tmp', "
            "'qa-cli', ?, '2026-12-18T00:00:00+00:00', '')",
            (task_id, runtime_id, REPO, agent_type, seq))
        c.execute(
            "INSERT INTO events (seq, repo_key, issue_id, event_type, agent_type, status, "
            "summary, result) VALUES (?,?,?,?,?, 'running', 'A2A: → qa', '')",
            (seq, REPO, "#5426", "a2a_event", agent_type))
        db.commit()


def _add_message(seq, text, task_id=TASK, actor="agent"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO task_messages (task_id, seq, type, content, actor) "
            "VALUES (?,?, 'text', ?, ?)", (task_id, seq, text, actor))
        db.commit()


def _task_row(task_id=TASK):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, exit_code, result_text, errors, failure_category "
                  "FROM agent_tasks WHERE id=?", (task_id,))
        return c.fetchone()


def _event_row(seq=SEQ):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, exit_code, result, failure_info FROM events WHERE seq=?",
                  (seq,))
        return c.fetchone()


def _runtime_row(rid=RID):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT credential_circuit_open, credential_circuit_opened_at, "
                  "credential_circuit_closed_at FROM agent_runtimes WHERE id=?", (rid,))
        return c.fetchone()


def _closed_audit_count(rid=RID):
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT COUNT(*) FROM grape_t_engine_lifecycle_audit "
            "WHERE runtime_id=? AND kind='credential_circuit_closed'", (rid,))
        row = c.fetchone()
        return int(row[0] or 0) if row else 0


@pytest.fixture()
def _hooks(monkeypatch):
    import src.domains.runtime.issues_center as api_issues_center
    import src.domains.mgmt.public as mgmt_vcs
    import src.domains.runtime.engine.service as svc
    import src.domains.runtime.pipeline.event_pipeline as ep
    from src.api import event_archive
    from src.domains.runtime.engine import backend_health
    monkeypatch.setattr(svc, "_schedule_auto_advance_after_complete", lambda *a, **k: None)
    monkeypatch.setattr(backend_health, "note_task_success", lambda rid: None)
    monkeypatch.setattr(event_archive, "finalize_event_archive", lambda *a, **k: None)
    monkeypatch.setattr(api_issues_center, "finalize_issue_to_pending_review",
                        lambda *a, **k: "noop:not_last_node")
    monkeypatch.setattr(ep, "_post_result_to_issue", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_sync_issue_comments_to_conversation", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_post_subtask_completion_to_parent", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_post_all_subtasks_done", lambda *a, **k: None)
    monkeypatch.setattr(mgmt_vcs, "create_provider_from_repo_key", lambda *a, **k: None)


class TestFinishReason:
    def test_completion_write_error_is_not_success(self):
        from src.domains.runtime.engine.finish_reason import (
            counts_as_success, derive_finish_reason)
        assert derive_finish_reason(
            status="completed", exit_code=0, result=ERROR_TEXT) == "completed_with_errors"
        assert counts_as_success(
            status="completed", exit_code=0, result=ERROR_TEXT) is False

    @pytest.mark.parametrize("text", [
        "API call failed after 3 retries: HTTP 503: circuit breaker open for credential",
        "请求失败：HTTP 503",
        ERROR_TEXT_GATEWAY,
    ])
    def test_real_completion_write_errors_detected(self, text):
        from src.domains.runtime.engine.result_validity import (
            classify_completion_write_error)
        out = classify_completion_write_error(text)
        assert out is not None
        assert out["error_code"] == "RESULT_POST_UPSTREAM_ERROR"

    @pytest.mark.parametrize("text", [
        "503 行代码还待审查",
        "审查意见：503 行需要修改",
        "HTTP 503 已恢复",
    ])
    def test_bare_status_number_is_not_completion_error(self, text):
        from src.domains.runtime.engine.result_validity import (
            classify_completion_write_error)
        assert classify_completion_write_error(text) is None

    @pytest.mark.parametrize("text", [
        "API call failed after 3 retries: HTTP 503: not fixed",
        "API call failed after 3 retries: HTTP 503: retried 3 times, completed 0",
        "API call failed after 3 retries: HTTP 503: not recovered",
    ])
    def test_negated_or_process_success_words_do_not_mask_error(self, text):
        from src.domains.runtime.engine.result_validity import (
            classify_completion_write_error)
        assert classify_completion_write_error(text) is not None

    def test_long_conclusion_mentioning_503_stays_completed(self):
        from src.domains.runtime.engine.finish_reason import derive_finish_reason
        text = ("QA 复审结论：#5426 通过。" + "审查明细。" * 200
                + "过程中曾出现 HTTP 503，但重试后已完成。")
        assert derive_finish_reason(
            status="completed", exit_code=0, result=text) == "completed"

    def test_structured_error_code_is_not_success(self):
        from src.domains.runtime.engine.finish_reason import derive_finish_reason
        errors = [{"error_code": "RESULT_POST_UPSTREAM_ERROR", "message": "503"}]
        assert derive_finish_reason(
            status="completed", exit_code=0, errors=errors) == "completed_with_errors"

    @pytest.mark.parametrize("text", [
        "结论：#5426 修复完成，过程中遇到 HTTP 503，重试后正常。",
        "provider unavailable 已自动切换备用，任务完成",
        "熔断触发后已恢复，审查通过",
        "HTTP 503 已恢复",
    ])
    def test_short_normal_conclusion_is_not_completion_error(self, text):
        from src.domains.runtime.engine.finish_reason import derive_finish_reason
        from src.domains.runtime.engine.result_validity import (
            classify_completion_write_error)
        assert classify_completion_write_error(text) is None
        assert derive_finish_reason(
            status="completed", exit_code=0, result=text) == "completed"


class TestCompleteTaskPreservesOutput:
    def test_result_error_preserves_prior_output_and_records_error(self, _hooks):
        _seed_task()
        _add_message(1, "QA 复审结论：#5426 审查通过，代码符合预期。")
        from src.domains.runtime.engine.service import complete_task
        complete_task(TASK, ERROR_TEXT, exit_code=0)

        row = _task_row()
        assert row[0] == "completed"
        assert row[1] == 0
        assert row[2].startswith("QA 复审结论：#5426"), row[2]
        assert ERROR_TEXT not in row[2]
        assert row[4] == "completed_with_errors"
        errs = json.loads(row[3] or "[]")
        assert any(isinstance(e, dict)
                   and e.get("error_code") == "RESULT_POST_UPSTREAM_ERROR"
                   for e in errs), errs

        ev = _event_row()
        assert ev[0] == "completed"
        assert ev[1] == 0
        assert ev[2].startswith("QA 复审结论：#5426"), ev[2]
        info = json.loads(ev[3] or "{}")
        assert info.get("finish_reason") == "completed_with_errors"
        assert info.get("error_code") == "RESULT_POST_UPSTREAM_ERROR"
        assert info.get("credential_circuit_open") is True
        assert info.get("credential_circuit_opened_at")
        rt = _runtime_row()
        assert int(rt[0] or 0) == 1
        assert rt[1] == info.get("credential_circuit_opened_at")
        assert not rt[2]

    def test_normal_completion_does_not_forge_circuit_close(self, _hooks):
        _seed_task()
        _add_message(1, "QA 复审结论：#5426 审查通过，代码符合预期。")
        from src.domains.runtime.engine.service import complete_task
        complete_task(TASK, ERROR_TEXT, exit_code=0)
        rt_open = _runtime_row()
        assert int(rt_open[0] or 0) == 1 and rt_open[1] and not rt_open[2]

        _seed_task(task_id=TASK2, seq=SEQ2, reset_runtime=False)
        _add_message(1, "QA 复审结论：#5426 审查通过。", task_id=TASK2)
        complete_task(TASK2, "QA 复审结论：#5426 审查通过。", exit_code=0)
        rt_after = _runtime_row()
        assert int(rt_after[0] or 0) == 1
        assert rt_after[1] == rt_open[1]
        assert not rt_after[2]
        assert _closed_audit_count() == 0

        from src.domains.runtime.engine import session_guard
        closed = session_guard.note_credential_circuit_closed(RID)
        assert closed.get("credential_circuit_open") is False
        assert closed.get("credential_circuit_closed_at")
        assert _closed_audit_count() == 1
        assert session_guard.note_credential_circuit_closed(RID) == {}
        assert _closed_audit_count() == 1

    def test_user_takeover_message_not_used_when_agent_rows_are_errors(self, _hooks):
        _seed_task()
        _add_message(1, ERROR_TEXT)
        _add_message(2, "用户接管进度：正在处理", actor="user")
        from src.domains.runtime.engine.service import complete_task
        complete_task(TASK, ERROR_TEXT, exit_code=0)
        row = _task_row()
        assert row[2] == ERROR_TEXT
        assert "用户接管" not in row[2]

    def test_error_without_prior_output_still_records_error(self, _hooks):
        _seed_task()
        from src.domains.runtime.engine.service import complete_task
        complete_task(TASK, ERROR_TEXT, exit_code=0)

        row = _task_row()
        assert row[0] == "completed"
        assert row[4] == "completed_with_errors"
        errs = json.loads(row[3] or "[]")
        assert any(isinstance(e, dict)
                   and e.get("error_code") == "RESULT_POST_UPSTREAM_ERROR"
                   for e in errs), errs
        ev = _event_row()
        info = json.loads(ev[3] or "{}")
        assert info.get("finish_reason") == "completed_with_errors"


class TestNoAutoAdvanceOnPostError:
    def test_post_error_skips_pending_review_and_auto_advance(self, _hooks, monkeypatch):
        import src.domains.runtime.engine.service as svc
        calls = []
        monkeypatch.setattr(
            svc, "_schedule_auto_advance_after_complete",
            lambda *a, **k: calls.append((a, k)))
        _seed_task()
        _add_message(1, "QA 复审结论：#5426 审查通过。")
        from src.domains.runtime.engine.service import complete_task
        complete_task(TASK, ERROR_TEXT, exit_code=0)

        ev = _event_row()
        info = json.loads(ev[3] or "{}")
        assert info.get("finish_reason") == "completed_with_errors"
        assert calls == []

    def test_auto_advance_rejects_completion_write_error_task(self):
        from src.domains.runtime.engine.service import _auto_advance_after_complete
        task = {"id": "t_i5426_aa", "repo_key": REPO, "issue_id": "#5426",
                "agent_type": "coding",
                "failure_category": "completed_with_errors"}
        out = _auto_advance_after_complete(task)
        assert out == {"action": "none", "reason": "completion_write_error"}

    def test_auto_advance_rejects_error_result_text(self):
        from src.domains.runtime.engine.service import _auto_advance_after_complete
        task = {"id": "t_i5426_aa2", "repo_key": REPO, "issue_id": "#5426",
                "agent_type": "coding"}
        out = _auto_advance_after_complete(task, result_text=ERROR_TEXT)
        assert out == {"action": "none", "reason": "completion_write_error"}

    def test_fold_fallback_skips_post_error(self, monkeypatch):
        import types
        import src.domains.runtime.engine.service as svc
        calls = []
        monkeypatch.setattr(svc, "_consume_fold_terminal_report",
                            lambda *a, **k: calls.append(a))
        state = types.SimpleNamespace(
            fold_consumed=False, post_error={"error_code": "RESULT_POST_UPSTREAM_ERROR"},
            task={"id": TASK}, task_id=TASK, status="completed", result_text="")
        svc._complete_task_fold_fallback(state)
        assert calls == []


class TestHealthStatsResultAndErrors:
    def test_health_stats_reads_result_and_errors_not_only_category(self):
        from datetime import datetime, timezone
        _seed_runtime(HEALTH_RID)
        now = datetime.now(timezone.utc).isoformat()
        rows = (
            ("t_i5426_health_result", ERROR_TEXT, ""),
            ("t_i5426_health_errors", "正常产出",
             json.dumps([{"error_code": "RESULT_POST_UPSTREAM_ERROR", "message": "503"}])),
            ("t_i5426_health_ok", "正常结论", ""),
        )
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE runtime_id=?", (HEALTH_RID,))
            for tid, result_text, errors in rows:
                c.execute(
                    "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                    "issue_id, agent_type, event_type, status, prompt, cwd, skill, "
                    "event_seq, created_at, completed_at, exit_code, result_text, errors, "
                    "failure_category) "
                    "VALUES (?, 'sess-health', ?, ?, '#5426', 'qa', 'a2a_event', "
                    "'completed', 'p', '/tmp', 'qa-cli', 0, ?, ?, 0, ?, ?, '')",
                    (tid, HEALTH_RID, REPO, now, now, result_text, errors))
            db.commit()
        from src.domains.runtime.engine.health_scorer import _fetch_task_stats
        stats = _fetch_task_stats(HEALTH_RID)
        assert stats["total"] == 3
        assert stats["failed"] == 2
        assert stats["completed"] == 1


class TestDirectCompletionWriteError:
    def _git_ws(self, tmp_path):
        import subprocess
        ws = tmp_path / "ws"
        ws.mkdir()
        for args in (
            ["git", "init", "-q", "-b", "main", str(ws)],
            ["git", "-C", str(ws), "config", "user.email", "t@example.com"],
            ["git", "-C", str(ws), "config", "user.name", "tester"],
        ):
            subprocess.run(args, check=True, timeout=30)
        (ws / ".gitignore").write_text(
            ".grape-workspace-lease.json\n.skills/\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(ws), "add", ".gitignore"],
                       check=True, timeout=30)
        subprocess.run(["git", "-C", str(ws), "commit", "-q", "-m", "init"],
                       check=True, timeout=30,
                       env={**os.environ,
                            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+00:00",
                            "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+00:00"})
        subprocess.run(["git", "-C", str(ws), "update-ref",
                        "refs/remotes/origin/main", "HEAD"],
                       check=True, timeout=30)
        return ws

    def test_direct_path_preserves_output_records_error_and_skips_hooks(
            self, monkeypatch, tmp_path):
        import src.domains.runtime.pipeline.event_pipeline as ep
        import src.domains.runtime.engine.service as svc
        import src.domains.runtime.engine.executor as executor_mod
        import src.domains.runtime.engine.instances as instances
        import src.domains.runtime.engine.repogit as repogit
        import src.domains.runtime.engine.cli_env_guard as cli_env_guard
        import src.domains.runtime.engine.direct_executor as de
        import src.domains.runtime.event_store as event_store
        import src.domains.runtime.issues_center as issues_center
        import src.api.session_store as session_store
        import src.domains.insight.public as insight_public
        import src.kernel.prompt_builder as pb

        ws = self._git_ws(tmp_path)
        statuses, events, advances, finals = [], [], [], []
        monkeypatch.setattr(repogit, "ensure_issue_worktree",
                            lambda *a, **k: str(ws))
        monkeypatch.setattr(repogit, "ensure_agents_md_present",
                            lambda *a, **k: {})
        monkeypatch.setattr(cli_env_guard, "check_git_identity",
                            lambda *a, **k: {"status": "ok"})
        monkeypatch.setattr(de, "_materialize_workdir_and_skill_gate",
                            lambda **kw: (kw.get("prompt", "p"), True))
        monkeypatch.setattr(ep, "get_agent_workdir", lambda *a, **k: str(ws))
        monkeypatch.setattr(ep, "resolve_actor_account", lambda evt, rk: "tester")
        monkeypatch.setattr(ep, "get_agent_display_name", lambda at: at)
        monkeypatch.setattr(ep, "_inject_scene_env", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_inject_issue_pr_env", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_inject_bot_agent_env", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_read_scene_linked_repos", lambda *a, **k: "")
        monkeypatch.setattr(ep, "_post_result_to_issue", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_sync_issue_comments_to_conversation", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_post_subtask_completion_to_parent", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_post_all_subtasks_done", lambda *a, **k: None)
        monkeypatch.setattr(session_store, "get_or_create_issue_session",
                            lambda rk, at, iid, pr="": {"id": "sess-5426"})
        monkeypatch.setattr(session_store, "guard_issue_session_pointer",
                            lambda s, backend: "")
        monkeypatch.setattr(session_store, "is_subtask_mode_enabled",
                            lambda rk, iid: False)
        monkeypatch.setattr(session_store, "set_issue_stage", lambda *a, **k: None)
        monkeypatch.setattr(event_store, "evaluate_agent_output",
                            lambda at, tools, text: (True, text or "done"))
        monkeypatch.setattr(event_store, "update_event_config", lambda *a, **k: None)
        monkeypatch.setattr(
            event_store, "update_event_complete",
            lambda seq, status, **kw: events.append((seq, status, kw)))
        monkeypatch.setattr(
            svc, "update_task_status",
            lambda tid, status, **kw: statuses.append((tid, status, kw)))
        monkeypatch.setattr(svc, "set_task_signal", lambda *a, **k: None)
        monkeypatch.setattr(
            svc, "run_auto_advance_hook",
            lambda *a, **k: advances.append(a) or {"action": "a2a", "seq": 1})
        monkeypatch.setattr(
            issues_center, "finalize_issue_to_pending_review",
            lambda *a, **k: finals.append(a) or "pending_review")
        monkeypatch.setattr(pb, "build_devops_agent_prompt", lambda *a, **k: "p")
        monkeypatch.setattr(pb, "resolve_task_server_env", lambda rid: {})
        monkeypatch.setattr(pb, "ensure_task_business_base_env",
                            lambda *a, **k: (True, "ok"))
        monkeypatch.setattr(instances, "runtime_instance_name", lambda rid: "oc-test")

        class _StubUsage:
            def start(self):
                pass

            def feed(self, *a, **k):
                pass

            def finish(self, *a, **k):
                pass

        monkeypatch.setattr(insight_public, "master_usage_for_task",
                            lambda *a, **k: _StubUsage())

        def _fake_stream(*a, **k):
            yield ("done", {"exit_code": 0, "text": ERROR_TEXT,
                            "oc_session_id": "", "errors": [], "stderr": ""})

        monkeypatch.setattr(executor_mod, "stream_devops_agent", _fake_stream)
        _seed_task()
        _add_message(1, "QA 复审结论：#5426 审查通过。")
        evt = {"repo_key": REPO, "repository": "i5426/dev-repo",
               "issue_id": "#5426", "type": "a2a_event", "payload": {}}
        de._execute_agent_inner(REPO, SEQ, "qa", "opencode", "qa-cli", evt, RID, TASK)

        assert statuses, "direct path must write terminal task status"
        _, status, kw = statuses[-1]
        assert status == "completed"
        assert kw.get("failure_category") == "completed_with_errors"
        assert kw.get("result_text", "").startswith("QA 复审结论：#5426")
        errs = json.loads(kw.get("errors") or "[]")
        assert any(isinstance(e, dict)
                   and e.get("error_code") == "RESULT_POST_UPSTREAM_ERROR"
                   for e in errs), errs
        assert events, "direct path must write terminal event"
        _, ev_status, ev_kw = events[-1]
        assert ev_status == "completed"
        assert ev_kw.get("result", "").startswith("QA 复审结论：#5426")
        info = ev_kw.get("failure_info") or {}
        assert info.get("finish_reason") == "completed_with_errors"
        assert advances == []
        assert finals == []

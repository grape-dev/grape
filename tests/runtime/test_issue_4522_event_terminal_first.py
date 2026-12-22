"""Issue #4522 测试：本机引擎收尾段「事件终态先行」不变量。

覆盖验收标准：
- 行为级：direct 路径（_execute_agent_inner 全链路，真 events/agent_tasks 表）完成后
  events.report_missing=0、cascade_reason=''、真实 agent_logs 落库、任务终态正确
  （任务终态先落时，级联会在任务终态事务内把仍活跃的事件收敛成「回报丢失补偿」→
  详写被 skip overwrite 丢弃；本文件即该症状的复现测试）
- 源级守卫：_execute_agent_inner 收尾段 update_event_complete 先于 update_task_status
  （沿用 #3482 的 inspect.getsource 顺序断言模式，防顺序回退）
- B 档：同一 task 详写终态提交中（detailed_terminal 标记）→ 级联短路；
  标记撤除后级联照常收敛（真实丢报口径不受影响）
- 异常分支：事件详写失败 → 任务终态仍写入、级联兜底把事件收敛（不静默丢终态）
"""
import inspect
from datetime import datetime, timezone

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service
from src.domains.runtime.engine import cascade as cascade_mod
from src.domains.runtime.engine import direct_executor

REPO = "gitcode:test4522/repo"


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test4522/%'")
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test4522/%'")
        db.commit()


@pytest.fixture(autouse=True)
def _clear_detailed_terminal_marks():
    yield
    with cascade_mod._detailed_terminal_lock:
        cascade_mod._detailed_terminal_tasks.clear()


def _insert_event(seq, status="running", event_type="a2a_event", agent_type="issue",
                  issue_id="", scene_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, agent_type, issue_id, "
            "scene_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (seq, REPO, event_type, status, agent_type, issue_id, scene_id,
             datetime.now(timezone.utc).isoformat()),
        )
        db.commit()


def _get_event_row(seq):
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT status, result, completed_at, exit_code, cascade_reason, "
            "report_missing, agent_logs, triggered_by FROM events WHERE seq=?", (seq,))
        row = c.fetchone()
    return row


def _insert_task(task_id, event_seq, status="running", exit_code=None, created_at=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, prompt, status, created_at, exit_code) "
            "VALUES (?, ?, 0, ?, '', ?, 'issue', 'p', ?, ?, ?)",
            (task_id, f"sess-{task_id}", event_seq, REPO, status,
             created_at or datetime.now(timezone.utc).isoformat(), exit_code),
        )
        db.commit()


class TestSourceOrderInvariant:
    """源级守卫：收尾段顺序「事件终态先行」（防回退，#3482 同款模式）。"""

    def test_event_complete_precedes_task_status_in_direct_tail(self):
        src = inspect.getsource(direct_executor._execute_agent_inner)
        i_evt = src.index("update_event_complete, seq, _event_status")
        i_task = src.index("update_task_status(task_id, new_status")
        assert i_evt < i_task, (
            "direct 收尾段必须先 update_event_complete（事件终态先行）再 "
            "update_task_status，否则级联会把仍活跃的事件提前收敛成回报丢失补偿"
            "（Issue #4522 根因）")

    def test_direct_tail_holds_detailed_terminal_mark(self):
        src = inspect.getsource(direct_executor._execute_agent_inner)
        assert "detailed_terminal_begin" in src, (
            "direct 收尾段须持有「同 task 详写终态提交中」标记（B 档级联短路锚点）")

    def test_cascade_impl_short_circuits_by_detailed_terminal_mark(self):
        src = inspect.getsource(service._cascade_event_terminal_impl)
        assert "is_detailed_terminal_in_progress" in src, (
            "_cascade_event_terminal_impl 须按 task_id 详写终态标记短路（B 档）")


class TestDirectRunKeepsReportMissingZero:
    """行为级：direct 全链路完成后零补偿标记 + 真实 payload 落库（AC 1/3）。"""

    SEQ = 592201
    TASK = "t-4522-direct-1"

    def _patch_direct_env(self, monkeypatch, tmp_path):
        import src.domains.runtime.pipeline.event_pipeline as ep
        import src.domains.runtime.engine.executor as executor_mod
        import src.domains.runtime.engine.instances as instances
        import src.kernel.prompt_builder as pb
        import src.api.event_store as event_store
        import src.domains.mgmt.public as mgmt_public
        import src.domains.runtime.engine.service as svc
        import src.domains.runtime.engine.session_tmpdir as session_tmpdir
        import src.domains.insight.public as insight_public

        monkeypatch.setattr(ep, "get_agent_workdir", lambda *a, **k: str(tmp_path))
        monkeypatch.setattr(ep, "resolve_actor_account", lambda evt, rk: "tester")
        monkeypatch.setattr(ep, "get_agent_display_name", lambda at: at)
        monkeypatch.setattr(ep, "_inject_scene_env", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_inject_issue_pr_env", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_inject_bot_agent_env", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_read_scene_linked_repos", lambda *a, **k: "")
        monkeypatch.setattr(direct_executor, "_materialize_workdir_and_skill_gate",
                            lambda **kw: (kw.get("prompt", ""), True))
        monkeypatch.setattr(instances, "runtime_instance_name", lambda rid: "oc-test")
        monkeypatch.setattr(pb, "build_devops_agent_prompt", lambda *a, **k: "p")
        monkeypatch.setattr(pb, "resolve_task_server_env", lambda rid: {})
        monkeypatch.setattr(event_store, "evaluate_agent_output",
                            lambda at, tools, text: (True, text or "done"))
        monkeypatch.setattr(mgmt_public, "get_repo_token_with_refresh",
                            lambda **k: "tok-4522")
        monkeypatch.setattr(mgmt_public, "get_host_user_id", lambda rk: 0)
        monkeypatch.setattr(svc, "set_task_signal", lambda *a, **k: None)
        monkeypatch.setattr(svc, "report_messages", lambda *a, **k: None)
        monkeypatch.setattr(svc, "reuse_or_issue_session_token_safe",
                            lambda *a, **k: None)
        monkeypatch.setattr(session_tmpdir, "ensure_session_tmpdir", lambda *a, **k: None)
        monkeypatch.setattr(session_tmpdir, "inject_session_tmpdir_env",
                            lambda *a, **k: None)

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
            yield ("text", {"text": "step-1 log line"})
            yield ("done", {"exit_code": 0, "text": "task done", "oc_session_id": "",
                            "errors": [], "stderr": ""})

        monkeypatch.setattr(executor_mod, "stream_devops_agent", _fake_stream)

    def test_completed_run_no_compensation_marker_and_logs_persisted(
            self, monkeypatch, tmp_path):
        """本机路径正常完成：report_missing=0、cascade_reason=''、agent_logs 落库。"""
        self._patch_direct_env(monkeypatch, tmp_path)
        _insert_event(self.SEQ)
        _insert_task(self.TASK, self.SEQ)

        evt = {"repo_key": REPO, "repository": "test4522/repo",
               "type": "a2a_event", "payload": {}}
        direct_executor._execute_agent_inner(
            REPO, self.SEQ, "issue", "opencode", "issue", evt, 0, self.TASK)

        row = _get_event_row(self.SEQ)
        assert row[0] == "completed", f"事件应为 completed，实际={row[0]}"
        _report_missing = row[5]
        assert not _report_missing, (
            f"正常本地完成不得置 report_missing（级联误置=1），实际={_report_missing}")
        _cascade_reason = row[4] or ""
        assert _cascade_reason == "", (
            f"正常本地完成不得写 cascade_reason，实际={_cascade_reason}")
        assert row[2], "事件终态须写 completed_at"
        _logs = row[6] or ""
        assert "step-1 log line" in _logs, (
            f"真实 agent_logs 必须落库（跳过覆盖会丢弃），logs={_logs[:120]}")
        assert "系统补偿" not in (row[1] or ""), "result 不得是补偿文案"
        # 任务终态照常
        with db_lock:
            trow = db.cursor().execute(
                "SELECT status, exit_code FROM agent_tasks WHERE id=?",
                (self.TASK,)).fetchone()
        assert trow[0] == "completed" and trow[1] == 0

    def test_failed_run_no_compensation_marker(self, monkeypatch, tmp_path):
        """失败路径同样事件终态先行：exit_code=1 落事件，零补偿标记。"""
        import src.domains.runtime.engine.executor as executor_mod

        self._patch_direct_env(monkeypatch, tmp_path)
        import src.api.event_store as event_store
        monkeypatch.setattr(event_store, "evaluate_agent_output",
                            lambda at, tools, text: (False, text or ""))

        def _fail_stream(*a, **k):
            yield ("text", {"text": "boom log"})
            yield ("done", {"exit_code": -1, "text": "task failed", "oc_session_id": "",
                            "errors": ["err-x"], "stderr": ""})

        monkeypatch.setattr(executor_mod, "stream_devops_agent", _fail_stream)
        _insert_event(self.SEQ + 1)
        _insert_task("t-4522-direct-2", self.SEQ + 1)

        evt = {"repo_key": REPO, "repository": "test4522/repo",
               "type": "a2a_event", "payload": {}}
        direct_executor._execute_agent_inner(
            REPO, self.SEQ + 1, "issue", "opencode", "issue", evt, 0, "t-4522-direct-2")

        row = _get_event_row(self.SEQ + 1)
        assert row[0] == "failed"
        assert not row[5], "失败完成同样不得误置 report_missing"
        assert (row[4] or "") == "", "失败完成同样不得写 cascade_reason"
        assert "boom log" in (row[6] or ""), "失败路径 agent_logs 也须落库"


class TestCascadeShortCircuitByDetailedTerminal:
    """B 档：详写终态提交中 → 级联短路；撤标记后照常收敛（真实丢报不受影响）。"""

    def test_cascade_skipped_while_mark_in_progress(self):
        seq = 592301
        task_id = "t-4522-b1"
        _insert_event(seq)
        _insert_task(task_id, seq, status="running")

        assert cascade_mod.detailed_terminal_begin(task_id)
        try:
            service.update_task_status(task_id, "failed", exit_code=1)
            # 任务终态照常写入
            assert service.get_task(task_id)["status"] == "failed"
            # 事件保持活跃（级联让位给详写路径）
            assert _get_event_row(seq)[0] == "running", (
                "详写终态提交中级联必须短路，不得把事件提前收敛成补偿")
        finally:
            cascade_mod.detailed_terminal_end(task_id)

        # 撤标记后：补偿入口照常收敛（真实丢报口径不受影响）
        res = service.converge_event_to_task(task_id)
        assert res["status"] == "converged"
        assert _get_event_row(seq)[0] == "failed"

    def test_cascade_runs_without_mark(self):
        """无标记（真实丢报）→ 级联照常收敛（控制组，B 档不得误伤）。"""
        seq = 592302
        task_id = "t-4522-b2"
        _insert_event(seq)
        _insert_task(task_id, seq, status="running")
        service.update_task_status(task_id, "failed", exit_code=1)
        row = _get_event_row(seq)
        assert row[0] == "failed"
        assert int(row[5] or 0) == 1, "真实丢报照常置 report_missing=1"


class TestEventWriteFailureFallback:
    """异常分支（Spec Risks）：事件详写失败 → 任务终态仍写入，级联兜底收敛事件。"""

    def test_task_terminal_still_written_when_event_complete_raises(
            self, monkeypatch, tmp_path):
        import src.domains.runtime.engine.executor as executor_mod
        import src.api.event_store as event_store

        TestDirectRunKeepsReportMissingZero()._patch_direct_env(monkeypatch, tmp_path)

        def _raise(*a, **k):
            raise RuntimeError("db down")

        monkeypatch.setattr(event_store, "update_event_complete", _raise)

        seq = 592401
        task_id = "t-4522-fb1"
        _insert_event(seq)
        _insert_task(task_id, seq)

        evt = {"repo_key": REPO, "repository": "test4522/repo",
               "type": "a2a_event", "payload": {}}
        direct_executor._execute_agent_inner(
            REPO, seq, "issue", "opencode", "issue", evt, 0, task_id)

        # 任务终态必须写入（不得因事件详写失败而悬空）
        with db_lock:
            trow = db.cursor().execute(
                "SELECT status, exit_code FROM agent_tasks WHERE id=?",
                (task_id,)).fetchone()
        assert trow[0] == "completed" and trow[1] == 0, (
            "事件详写失败时任务终态仍必须写入，级联兜底收敛事件")
        # 事件由级联兜底收敛（真实丢报口径，允许补偿标记）
        row = _get_event_row(seq)
        assert row[0] == "completed", "详写失败后事件须由级联兜底收敛，不得卡活跃态"


class TestTopLevelFailureHandlersEventTerminalFirst:
    """_execute_agent 顶层崩溃/基线拒绝分支同样事件终态先行且零误置补偿。"""

    def _stub_cleanup(self, monkeypatch):
        import src.domains.runtime.pipeline.event_pipeline as ep
        import src.domains.runtime.engine.session_tmpdir as session_tmpdir
        monkeypatch.setattr(ep, "_cleanup_direct_workdir", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_pr_num_for_evt", lambda *a, **k: "")
        monkeypatch.setattr(session_tmpdir, "cleanup_session_tmpdir_by_key",
                            lambda *a, **k: None)

    def test_unhandled_crash_writes_event_terminal_first(self, monkeypatch):
        self._stub_cleanup(monkeypatch)

        def _crash(*a, **k):
            raise RuntimeError("boom-4522")

        monkeypatch.setattr(direct_executor, "_execute_agent_inner", _crash)
        seq = 592501
        task_id = "t-4522-crash"
        _insert_event(seq)
        _insert_task(task_id, seq)

        direct_executor._execute_agent(
            REPO, seq, "issue", "opencode", "issue",
            {"repo_key": REPO, "payload": {}}, 0, task_id)

        row = _get_event_row(seq)
        assert row[0] == "failed"
        assert not row[5], "崩溃分支不得误置 report_missing"
        assert (row[4] or "") == "", "崩溃分支不得写 cascade_reason"
        assert "boom-4522" in (row[1] or "")
        with db_lock:
            trow = db.cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        assert trow[0] == "failed"
        assert not cascade_mod._detailed_terminal_tasks

    def test_workspace_baseline_block_writes_event_terminal_first(self, monkeypatch):
        from src.domains.runtime.engine.repogit import WorkspaceBaselineError
        import src.domains.runtime.engine.review_anchor as review_anchor

        self._stub_cleanup(monkeypatch)
        monkeypatch.setattr(review_anchor, "post_fallback_for_exception",
                            lambda *a, **k: None)
        err = WorkspaceBaselineError(4522, "/ws", "dev-liufei", "abc", 0, 1)

        def _block(*a, **k):
            raise err

        monkeypatch.setattr(direct_executor, "_execute_agent_inner", _block)
        seq = 592502
        task_id = "t-4522-baseline"
        _insert_event(seq)
        _insert_task(task_id, seq)

        direct_executor._execute_agent(
            REPO, seq, "issue", "opencode", "issue",
            {"repo_key": REPO, "payload": {}}, 0, task_id)

        row = _get_event_row(seq)
        assert row[0] == "failed"
        assert not row[5], "基线拒绝分支不得误置 report_missing"
        assert (row[4] or "") == ""
        with db_lock:
            trow = db.cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        assert trow[0] == "failed"
        assert not cascade_mod._detailed_terminal_tasks
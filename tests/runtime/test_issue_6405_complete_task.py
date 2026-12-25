"""Issue #6405：收尾链路结果有效性校验的端到端回归（service.complete_task）。

验收：
- result 与本单 issue 编号无关的 JSON 终态 → blocked（不再静默 completed）；
- 应交付角色空结果 → failed + 零有效交付；
- 正常结构化收尾 → completed（不误杀）。
"""
import json
import os
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_i6405_result.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

REPO = "gitcode:i6405/dev-repo"
WSEQ = 96405
WTASK = "t_i6405_worker"


def _seed_task(issue_id="#6405", agent_type="issue"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (WTASK,))
        c.execute("DELETE FROM events WHERE seq=?", (WSEQ,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, issue_id, "
            "agent_type, event_type, status, prompt, cwd, skill, event_seq, started_at, "
            "failure_category) "
            "VALUES (?, 'sess-6405', 0, ?, ?, ?, 'a2a_event', 'running', 'p', '/tmp', "
            "'issue-cli', ?, ?, '')",
            (WTASK, REPO, issue_id, agent_type, WSEQ, "2026-12-08T00:00:00+00:00"))
        c.execute(
            "INSERT INTO events (seq, repo_key, issue_id, event_type, agent_type, status, "
            "summary, result) VALUES (?,?,?,?,?, 'running', 'A2A: → issue', '')",
            (WSEQ, REPO, issue_id, "a2a_event", "issue"))
        db.commit()


def _task_row():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, exit_code, result_text, errors, failure_category "
                  "FROM agent_tasks WHERE id=?", (WTASK,))
        return c.fetchone()


def _event_row():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, exit_code, result FROM events WHERE seq=?", (WSEQ,))
        return c.fetchone()


@pytest.fixture()
def _hooks(monkeypatch):
    import src.domains.runtime.issues_center as api_issues_center
    import src.domains.mgmt.vcs as mgmt_vcs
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


def _complete(result_text, exit_code=0):
    from src.domains.runtime.engine.service import complete_task
    _seed_task()
    complete_task(WTASK, result_text, exit_code=exit_code)


class TestCompleteResultValidity:
    def test_unrelated_json_not_silently_completed(self, _hooks):
        payload = json.dumps({"试卷文档": {"title": "数学期末", "questions": [1, 2, 3]}},
                             ensure_ascii=False)
        _complete(payload)
        row = _task_row()
        assert row[0] == "blocked", "与本单无关的 JSON 不得静默 completed"
        assert row[1] != 0
        errs = json.loads(row[3] or "[]")
        assert any(isinstance(e, dict) and e.get("error_code") == "RESULT_UNRELATED_OUTPUT"
                   for e in errs), errs
        assert row[4] == "result_blocked"
        ev = _event_row()
        assert ev[0] == "failed"
        assert "疑似与本单无关" in (ev[2] or "")

    def test_empty_delivery_is_failed(self, _hooks):
        _complete("   ")
        row = _task_row()
        assert row[0] == "failed"
        assert row[1] != 0
        assert row[4] == "empty_delivery"
        errs = json.loads(row[3] or "[]")
        assert any(isinstance(e, dict) and e.get("error_code") == "RESULT_EMPTY_DELIVERY"
                   for e in errs), errs

    def test_valid_structured_output_completes(self, _hooks):
        _complete(json.dumps({"actions": ["x"], "conclusion": "done #6405"}))
        row = _task_row()
        assert row[0] == "completed"
        assert row[1] == 0
        assert row[4] == ""

    def test_structured_output_without_issue_ref_is_blocked(self, _hooks):
        """Issue #6405：结构化收尾字段存在但编号不匹配 → blocked。"""
        _complete(json.dumps({"actions": ["x"], "conclusion": "done"}))
        row = _task_row()
        assert row[0] == "blocked"
        assert row[1] != 0
        assert row[4] == "result_blocked"
        errs = json.loads(row[3] or "[]")
        assert any(isinstance(e, dict) and e.get("error_code") == "RESULT_UNRELATED_OUTPUT"
                   for e in errs), errs

    def test_plain_text_result_completes(self, _hooks):
        _complete("需求已收敛并交办下游，结论正常。")
        row = _task_row()
        assert row[0] == "completed"


def _seed_task_non_a2a(issue_id="#6405", agent_type="coding"):
    """Seed a non-A2A task (event_type != a2a_event) for G-1 fix tests."""
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (WTASK,))
        c.execute("DELETE FROM events WHERE seq=?", (WSEQ,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, issue_id, "
            "agent_type, event_type, status, prompt, cwd, skill, event_seq, started_at, "
            "failure_category) "
            "VALUES (?, 'sess-6405', 0, ?, ?, ?, 'issue_event', 'running', 'p', '/tmp', "
            "'issue-cli', ?, ?, '')",
            (WTASK, REPO, issue_id, agent_type, WSEQ, "2026-12-08T00:00:00+00:00"))
        c.execute(
            "INSERT INTO events (seq, repo_key, issue_id, event_type, agent_type, status, "
            "summary, result) VALUES (?,?,?,?,?, 'running', 'issue created', '')",
            (WSEQ, REPO, issue_id, "issue_event", agent_type))
        db.commit()


def _complete_non_a2a(result_text, exit_code=0, agent_type="coding"):
    from src.domains.runtime.engine.service import complete_task
    _seed_task_non_a2a(agent_type=agent_type)
    complete_task(WTASK, result_text, exit_code=exit_code)


class TestNonA2AResultValidity:
    """MR 3545 r7 G-1 fix: non-A2A paths keep schema + empty-delivery checks,
    identity matching (BLOCKED) is skipped."""

    def test_non_a2a_empty_delivery_is_failed(self, _hooks):
        """Non-A2A coding empty result → failed + empty_delivery (check not skipped)."""
        _complete_non_a2a("   ", agent_type="coding")
        row = _task_row()
        assert row[0] == "failed"
        assert row[1] != 0
        assert row[4] == "empty_delivery"

    def test_non_a2a_issue_empty_delivery_is_failed(self, _hooks):
        """Non-A2A issue empty result → failed + empty_delivery."""
        _complete_non_a2a("   ", agent_type="issue")
        row = _task_row()
        assert row[0] == "failed"
        assert row[1] != 0
        assert row[4] == "empty_delivery"

    def test_non_a2a_unrelated_json_completes(self, _hooks):
        """Non-A2A unrelated JSON → completed (identity matching skipped, not blocked)."""
        payload = json.dumps({"试卷文档": {"title": "数学期末", "questions": [1, 2, 3]}},
                             ensure_ascii=False)
        _complete_non_a2a(payload, agent_type="issue")
        row = _task_row()
        assert row[0] == "completed", "non-A2A unrelated JSON should not be blocked"
        assert row[1] == 0

    def test_non_a2a_broken_json_is_failed(self, _hooks):
        """Non-A2A broken JSON → failed (schema check not skipped)."""
        _complete_non_a2a('{"actions": [1, 2,', agent_type="coding")
        row = _task_row()
        assert row[0] == "failed"
        assert row[1] != 0


def _seed_handoff_issue(number: int, scene_id: str, nodes: list):
    """Seed an issue bound to a scene whose node hands off downstream."""
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (scene_id,))
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, nodes_json, is_active, repo_key) "
            "VALUES (?, ?, ?, 1, '')",
            (scene_id, scene_id, json.dumps(nodes, ensure_ascii=False)))
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?",
                  (REPO, str(number)))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, scene_id) "
            "VALUES (0, 'u', ?, ?, 't', 'processing', ?)",
            (REPO, str(number), scene_id))
        db.commit()


class TestIssue7140HandoffRelease:
    """Issue #7140：issue 门控节点成功交办下游后不再误判 RESULT_UNRELATED_OUTPUT。"""

    def test_issue_gating_handoff_not_blocked(self, _hooks):
        from src.domains.runtime.event_store import append_event
        _seed_handoff_issue(7140, "scene-i7140-issue", [
            {"id": "issue", "tag": "issue", "next": "coding", "handoff": "a2a"},
            {"id": "coding", "tag": "coding", "next": "qa", "handoff": "a2a"},
        ])
        append_event(repo_key=REPO, event_type="a2a_event", agent_type="coding",
                     issue_id="#7140", status="queued")
        # 合法收尾只复述「已交办下游」，未提本单号/分支。
        out = {"actions": ["A2A handoff to coding"],
               "conclusion": "已交办 coding 继续实现", "next_step": "a2a_coding"}
        _seed_task(issue_id="#7140")
        from src.domains.runtime.engine.service import complete_task
        complete_task(WTASK, json.dumps(out, ensure_ascii=False), exit_code=0)
        row = _task_row()
        assert row[0] == "completed", "成功交办的 issue 门控节点不得判 RESULT_UNRELATED_OUTPUT"
        assert row[1] == 0

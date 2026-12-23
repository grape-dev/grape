# -*- coding: utf-8 -*-
"""Issue #6720：完成证据与退出码平权的端到端收尾用例。

覆盖编码/QA/SRE 三类引擎在 exit!=0、无一手错误帧、自述已推进时的终态收敛，
以及完成证据覆盖不绕过交付核实、不释放后端健康态、真失败仍判 failed。
"""
from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_i6720_e2e.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest

from src.kernel.session_manager import db, db_lock
from src.api.db_setup import init_database

init_database()

REPO = "gitcode:i6720/e2e"


@pytest.fixture(autouse=True)
def _clean_tables():
    """隔离用例：清除本模块种子任务与目标 Issue，避免串行槽被上一用例的 running 行占用。"""
    def _wipe():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_i6720_%'")
            c.execute("DELETE FROM events WHERE seq >= 967200 AND seq < 967300")
            c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number='6720'", (REPO,))
            db.commit()

    _wipe()
    yield
    _wipe()


@pytest.fixture()
def _hooks(monkeypatch):
    """屏蔽 complete_task 的外呼/推进副作用，记录后端健康与自动推进调用。"""
    import src.domains.runtime.engine.service as svc
    import src.api.event_archive as event_archive
    import src.domains.runtime.issues_center as api_issues_center
    import src.domains.runtime.pipeline.event_pipeline as ep
    import src.domains.mgmt.vcs as mgmt_vcs
    import src.domains.runtime.engine.backend_health as backend_health
    advances, notes = [], []
    monkeypatch.setattr(svc, "_schedule_auto_advance_after_complete",
                        lambda *a, **k: advances.append(a))
    monkeypatch.setattr(backend_health, "note_task_success",
                        lambda rid: notes.append(rid))
    monkeypatch.setattr(event_archive, "finalize_event_archive", lambda *a, **k: None)
    monkeypatch.setattr(api_issues_center, "finalize_issue_to_pending_review",
                        lambda *a, **k: "noop:not_last_node")
    monkeypatch.setattr(ep, "_post_result_to_issue", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_sync_issue_comments_to_conversation", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_post_subtask_completion_to_parent", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_post_all_subtasks_done", lambda *a, **k: None)
    monkeypatch.setattr(mgmt_vcs, "create_provider_from_repo_key", lambda *a, **k: None)
    return {"advances": advances, "notes": notes}


def _seed(task_id, seq, *, agent_type="coding", skill="coding-cli-1",
          event_type="issue_comment", issue_id="#6720"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, issue_id, "
            "agent_type, event_type, status, prompt, cwd, skill, event_seq, started_at) "
            "VALUES (?, 'sess', 0, ?, ?, ?, ?, 'running', 'p', '/tmp', ?, ?, ?)",
            (task_id, REPO, issue_id, agent_type, event_type, skill, seq,
             "2026-12-14T00:00:00+00:00"))
        c.execute(
            "INSERT INTO events (seq, repo_key, issue_id, event_type, agent_type, status, "
            "summary, result) VALUES (?,?,?,?,?, 'running', 's', '')",
            (seq, REPO, issue_id, event_type, agent_type))
        db.commit()


def _row(task_id, seq):
    with db_lock:
        c = db.cursor()
        t = c.execute("SELECT status, exit_code, errors FROM agent_tasks WHERE id=?",
                      (task_id,)).fetchone()
        e = c.execute("SELECT status, failure_info FROM events WHERE seq=?",
                      (seq,)).fetchone()
    return t, e


def _complete(task_id, seq, result_text, exit_code=1, task_errors=None):
    from src.domains.runtime.engine.service import complete_task
    complete_task(task_id, result_text, exit_code=exit_code, task_errors=task_errors)


def _seed_handoff_ready(task_id, seq, *, agent_type="coding"):
    """可续跑任务 + 目标 Issue 已进入等待态：check_task_handoff 判定交棒已落地。"""
    _seed(task_id, seq, agent_type=agent_type)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET runtime_session_id='oc-6720' WHERE id=?",
                  (task_id,))
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, "6720"))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
            "VALUES (0, 'u', ?, '6720', 't', 'pending_review')", (REPO,))
        db.commit()


@pytest.mark.parametrize("agent_type", ["coding", "qa", "sre"])
def test_completion_evidence_overrides_nonzero_exit(agent_type, _hooks):
    task_id, seq = f"t_i6720_{agent_type}", 967200 + ["coding", "qa", "sre"].index(agent_type)
    _seed(task_id, seq, agent_type=agent_type)
    _complete(task_id, seq, json.dumps({"next_step": "done"}), exit_code=1)
    task, event = _row(task_id, seq)
    assert task[0] == "completed" and task[1] == 0
    errs = json.loads(task[2] or "[]")
    assert any(isinstance(x, dict)
               and x.get("error_code") == "exit_code_ignored_with_completion_evidence"
               for x in errs), errs
    stored = json.loads(event[1] or "{}") if event[1] else {}
    assert stored.get("completion_evidence") == "complete"
    assert not _hooks["notes"], "完成证据覆盖不得释放后端健康态"


def test_first_hand_error_frame_stays_failed(_hooks):
    task_id, seq = "t_i6720_realerr", 967210
    _seed(task_id, seq, agent_type="coding")
    _complete(task_id, seq, json.dumps({"next_step": "done"}), exit_code=1,
              task_errors=[{"error_kind": "provider_empty_response",
                            "message": "provider returned empty"}])
    task, _ = _row(task_id, seq)
    assert task[0] == "failed" and task[1] == 1


def test_coding_delivery_verify_still_applies_on_override(_hooks, monkeypatch):
    import src.domains.runtime.engine.delivery_verify as dv
    monkeypatch.setattr(
        dv, "verify_coding_delivery_safe",
        lambda *a, **k: {"applies": True, "delivered": False,
                         "code": "no_related_pr", "reason": "no linked PR"})
    task_id, seq = "t_i6720_dv", 967220
    _seed(task_id, seq, agent_type="coding", skill="atomcode-bug-fix",
          event_type="a2a_event")
    _complete(task_id, seq, json.dumps({"next_step": "done"}), exit_code=1)
    task, _ = _row(task_id, seq)
    assert task[0] == "failed", "完成证据不得绕过 #4440 交付核实"
    errs = json.loads(task[2] or "[]")
    assert any(isinstance(x, dict) and x.get("error_code") == "CODING_DELIVERY_UNVERIFIED"
               for x in errs), errs


def test_override_preserves_existing_error_entries(_hooks):
    task_id, seq = "t_i6720_merge", 967230
    _seed(task_id, seq, agent_type="coding")
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET errors=? WHERE id=?",
            (json.dumps([{"error_code": "HANDOFF_RESUME", "until": "x"}]), task_id))
        db.commit()
    _complete(task_id, seq, json.dumps({"next_step": "done"}), exit_code=1)
    task, _ = _row(task_id, seq)
    errs = json.loads(task[2] or "[]")
    codes = {x.get("error_code") for x in errs if isinstance(x, dict)}
    assert "HANDOFF_RESUME" in codes, errs
    assert "exit_code_ignored_with_completion_evidence" in codes, errs


def test_resume_missing_handoff_short_circuits_when_handoff_ok(monkeypatch):
    import src.domains.runtime.engine.service as svc
    import src.domains.runtime.handoff_guard as hg
    task_id, seq = "t_i6720_handoff", 967240
    _seed_handoff_ready(task_id, seq)
    requeues = []
    monkeypatch.setattr(svc, "requeue_task", lambda *a, **k: requeues.append(a) or True)
    task = {"id": task_id, "repo_key": REPO, "agent_type": "coding",
            "issue_id": "#6720", "event_seq": seq,
            "started_at": "2026-12-14T00:00:00+00:00"}
    out = hg.resume_missing_handoff(task, {"attempt": 1, "guidance": "g"})
    assert out == {"started": False, "reason": "handoff_ok"}, out
    assert not requeues, "交棒已落地不得回队续跑"
    with db_lock:
        status = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()[0]
    assert status == "running"


def test_pending_verify_marks_awaiting_without_blocking(_hooks):
    task_id, seq = "t_i6720_pending", 967260
    _seed(task_id, seq, agent_type="qa")
    _complete(task_id, seq, "正在实现，下一步跑测试", exit_code=1)
    task, event = _row(task_id, seq)
    assert task[0] == "completed" and task[1] == 0, "判不了完成时 completed+awaiting_verify，不阻断下游"
    errs = json.loads(task[2] or "[]")
    assert any(isinstance(x, dict) and x.get("error_code") == "awaiting_verify"
               for x in errs), errs
    stored = json.loads(event[1] or "{}") if event[1] else {}
    assert stored.get("completion_evidence") == "pending_verify"


def test_negative_exit_not_overridden_by_completion_evidence(_hooks):
    task_id, seq = "t_i6720_neg", 967270
    _seed(task_id, seq, agent_type="qa")
    _complete(task_id, seq, json.dumps({"next_step": "done"}), exit_code=-1)
    task, _ = _row(task_id, seq)
    assert task[0] == "failed", "负数退出是信号终止，归 termination_redispatch 专链，不被完成证据覆盖"


def test_terminal_rewrite_keeps_redispatch_marker(_hooks):
    """Issue #6792：整列重建终态诊断时并入既有 NO_PROGRESS_REQUEUE，重派溯源不丢。"""
    task_id, seq = "t_i6720_reqmark", 967261
    _seed(task_id, seq, agent_type="coding")
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET errors=? WHERE id=?",
            (json.dumps([{"error_code": "NO_PROGRESS_REQUEUE", "task_id": task_id,
                          "attempt": 1}]), task_id))
        db.commit()
    from src.domains.runtime.engine.service import premature_end_marker
    _complete(task_id, seq, f"partial {premature_end_marker()}", exit_code=0)
    task, _ = _row(task_id, seq)
    assert task[0] == "completed"
    errs = json.loads(task[2] or "[]")
    assert any(isinstance(x, dict) and x.get("error_code") == "NO_PROGRESS_REQUEUE"
               for x in errs), errs


def test_watchdog_skips_requeue_when_handoff_ok():
    from src.domains.runtime.engine import scheduler
    task_id, seq = "t_i6720_watchdog", 967250
    _seed_handoff_ready(task_id, seq)
    ok = scheduler._requeue_no_progress(
        task_id, "2026-12-14T00:00:00+00:00",
        {"error_code": "NO_PROGRESS_REQUEUE", "task_id": task_id,
         "reason": "repeated_step", "repeats": 8, "silent_sec": 900,
         "threshold": 60})
    assert ok is False, "交棒已落地不得回炉"
    with db_lock:
        status = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()[0]
    assert status == "running"

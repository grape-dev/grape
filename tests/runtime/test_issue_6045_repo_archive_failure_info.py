"""Issue #6045：失败归因区分仓库状态故障与代码交付失败。"""
from __future__ import annotations

import src.domains.runtime.agents.failure_info as fi

PUSH_403 = (
    "Cloning into 'tomatoo'...\n"
    "push failed: remote: <CH.00905403> Push failed, this project has archived "
    "(request-id HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj)"
)
NOT_FOUND_404 = "git-repo pulls get -> HTTP 404 Project not found (request-id 772bb4c5e53b)"


def _assert_archived(info: dict, request_id: str):
    assert info["error_type"] == "RepoArchivedError"
    assert info["error_code"] == "repo_archived"
    assert info["phase"] == "execution"
    assert info["failure_category"] == "repo_state_fault"
    assert info["repo_state_fault"] is True
    assert info["failure_layer"]
    assert info["request_id"] == request_id
    assert info["failed_at"]
    assert info["recovery"]


def test_finalize_detects_archived_from_push_failure():
    info = fi.finalize_failure_info(None, result=PUSH_403, exit_code=-1)
    _assert_archived(info, "HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj")


def test_failure_info_for_exit_detects_project_not_found_404():
    info = fi.failure_info_for_exit([NOT_FOUND_404], NOT_FOUND_404, -1)
    _assert_archived(info, "772bb4c5e53b")


def test_archived_evidence_kept_even_when_result_truncated():
    truncated = "push failed: remote: <CH.00905403> Push failed, this project has "[:40]
    info = fi.failure_info_for_exit([PUSH_403], truncated, -1)
    assert info["error_type"] == "RepoArchivedError"
    assert info["request_id"] == "HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj"


def test_parse_preserves_repo_state_fields():
    raw = {
        "error_type": "RepoArchivedError", "error_code": "repo_archived",
        "failure_category": "repo_state_fault", "failure_layer": "execution_write",
        "request_id": "rid-1", "failed_at": "2026-12-04T00:00:00+00:00",
        "recovery": "unarchive", "repo_state_fault": True,
        "message": "archived",
    }
    parsed = fi.parse_failure_info(raw)
    assert parsed["failure_category"] == "repo_state_fault"
    assert parsed["repo_state_fault"] is True
    assert parsed["request_id"] == "rid-1"
    assert parsed["failure_layer"] == "execution_write"
    assert parsed["recovery"] == "unarchive"


def test_classify_root_cause_repo_state():
    assert fi.classify_root_cause(
        {"error_type": "RepoArchivedError", "phase": "execution"}) == "repo_state"
    assert fi.classify_root_cause({"repo_state_fault": True}) == "repo_state"


def test_normal_code_failure_not_marked_repo_state():
    info = fi.failure_info_for_exit(["AssertionError: expected 1"], "单元测试失败", 1)
    assert not info.get("repo_state_fault")
    assert info.get("error_code") != "repo_archived"

# ── fail_task 端到端：任务记录/事件归因均区分仓库状态故障 ──────────────────
import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.runtime.engine import service  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

_E2E_REPO = "gitcode:issue6045/e2e"


def _wipe():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (_E2E_REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (_E2E_REPO,))
        db.commit()


def _insert(seq, task_id):
    ts = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, issue_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (seq, _E2E_REPO, "a2a_event", "running", "#6045"))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, "sess-6045-e2e", 7, seq, "#6045", _E2E_REPO, "coding",
             "p", "running", ts))
        db.commit()


def _rows(seq, task_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT failure_info FROM events WHERE seq=?", (seq,))
        ev = c.fetchone()
        c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
        task = c.fetchone()
    info = json.loads(ev[0]) if ev and ev[0] else {}
    errs = json.loads(task[0]) if task and task[0] else []
    return info, errs


def test_fail_task_end_to_end_records_repo_state_fault():
    seq = 604501
    task_id = "t_6045_e2e"
    _wipe()
    _insert(seq, task_id)
    try:
        service.fail_task(task_id, PUSH_403, exit_code=-1)
        info, errs = _rows(seq, task_id)
        assert info["error_type"] == "RepoArchivedError"
        assert info["error_code"] == "repo_archived"
        assert info["failure_category"] == "repo_state_fault"
        assert info["repo_state_fault"] is True
        assert info["request_id"] == "HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj"
        assert info["failure_layer"] == "execution_write"
        assert info["failed_at"]
        assert info["reason"] == "archived_marker"
        assert info["recovery"]
        assert any(isinstance(e, dict) and e.get("error_code") == "repo_archived"
                   and e.get("repo_state_fault") is True for e in errs), errs
    finally:
        _wipe()


def test_structured_reason_disabled_not_collapsed_to_project_not_found():
    info = fi.build_failure_info(
        message="仓库 o/r 当前不可写", error_code="repo_archived",
        reason="disabled_marker")
    assert info["reason"] == "disabled_marker"
    assert info["error_code"] == "repo_archived"
    assert "启用" in info["recovery"]


def test_failure_info_for_exit_reads_structured_archive_evidence():
    """文本无 marker 时，worker 上报的结构化 error_code/reason/request-id 仍生效。"""
    evidence = [{
        "error_code": "repo_archived", "message": "push rejected",
        "reason": "archived_marker", "request_id": "rid-structured",
        "failure_layer": "execution_write", "failed_at": "2026-12-04T01:02:03+00:00",
        "repo_state_fault": True,
    }]
    info = fi.failure_info_for_exit(evidence, "push rejected", -1)
    assert info["error_type"] == "RepoArchivedError"
    assert info["error_code"] == "repo_archived"
    assert info["reason"] == "archived_marker"
    assert info["request_id"] == "rid-structured"
    assert info["failed_at"] == "2026-12-04T01:02:03+00:00"
    assert info["failure_layer"] == "execution_write"


def test_fail_task_uses_worker_error_code_without_text_marker():
    """worker 显式 error_code=repo_archived 而文本无 marker 时仍需落仓库状态故障。"""
    seq = 604502
    task_id = "t_6045_e2e_ec"
    _wipe()
    _insert(seq, task_id)
    try:
        service.fail_task(task_id, "push rejected by upstream",
                          exit_code=-1, error_code="repo_archived")
        info, errs = _rows(seq, task_id)
        assert info["error_type"] == "RepoArchivedError"
        assert info["error_code"] == "repo_archived"
        assert info["failure_category"] == "repo_state_fault"
        assert info["repo_state_fault"] is True
        assert info["failed_at"]
        assert any(isinstance(e, dict) and e.get("error_code") == "repo_archived"
                   for e in errs), errs
    finally:
        _wipe()

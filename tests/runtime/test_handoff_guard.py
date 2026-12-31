
from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

from src.domains.runtime import handoff_guard as hg
from src.domains.runtime.event_store import append_event, append_skipped_event

REPO = "gitcode:ho/repo"

NODES_CODING_QA = [
    {"id": "vod", "tag": "vod", "next": "issue", "handoff": "a2a"},
    {"id": "issue", "tag": "issue", "next": "coding", "handoff": "a2a"},
    {"id": "coding", "tag": "coding", "next": "qa", "handoff": "a2a"},
    {"id": "qa", "tag": "qa", "next": "done", "handoff": "complete"},
]


def _fresh(scene_id: str, nodes=NODES_CODING_QA):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM event_skipped WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (scene_id,))
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, nodes_json, is_active, repo_key) "
            "VALUES (?, ?, ?, 1, '')",
            (scene_id, scene_id, json.dumps(nodes, ensure_ascii=False)),
        )
        db.commit()


def _issue(scene_id: str, number: int, status: str = "processing"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, str(number)))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, scene_id) "
            "VALUES (0, 'u', ?, ?, 't', ?, ?)",
            (REPO, str(number), status, scene_id),
        )
        db.commit()
    return number


def _task(number: int, agent_type: str = "coding", event_seq: int = 0,
          started_at: str = "2026-11-30T00:00:00+00:00"):
    return {
        "id": f"t-{number}-{agent_type}",
        "repo_key": REPO,
        "agent_type": agent_type,
        "issue_id": f"#{number}",
        "event_seq": event_seq,
        "started_at": started_at,
        "created_at": started_at,
    }


def _handoff_event(number: int, event_type: str = "a2a_event", status: str = "queued") -> int:
    return append_event(
        repo_key=REPO, event_type=event_type, agent_type="qa",
        payload={"issue_number": number}, status=status,
    )




def test_terminal_node_is_not_required():
    scene = "scene-terminal"
    _fresh(scene)
    n = _issue(scene, 1001)
    rep = hg.check_task_handoff(_task(n, agent_type="qa"))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "node_handoff_complete"
    assert rep["commands"] == [] and rep["guidance"] == ""


def test_node_next_done_with_a2a_is_not_required():
    scene = "scene-a2a-done"
    _fresh(scene, [{"id": "coding", "tag": "coding", "next": "done", "handoff": "a2a"}])
    n = _issue(scene, 1002)
    rep = hg.check_task_handoff(_task(n))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "node_terminal"


def test_unresolved_node_is_fail_open():
    scene = "scene-unknown-node"
    _fresh(scene)
    n = _issue(scene, 1003)
    rep = hg.check_task_handoff(_task(n, agent_type="sre"))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "node_unresolved"


def test_unresolved_target_base_sha_is_rejected():
    scene = "scene-base-unresolved"
    _fresh(scene)
    n = _issue(scene, 1004)
    seq = append_event(
        repo_key=REPO, event_type="a2a_event", agent_type="coding",
        payload={"issue_number": n, "target_base_sha_unresolved": True,
                 "target_base_sha_error": "vcs_unreachable"},
        status="failed")
    rep = hg.check_task_handoff(_task(n, event_seq=seq))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "target_base_sha_unresolved"


def test_unresolved_base_sha_not_blocked_for_non_code_delivery_mode():
    scene = "scene-base-non-code"
    _fresh(scene)
    n = _issue(scene, 1005)
    seq = append_event(
        repo_key=REPO, event_type="a2a_event", agent_type="coding",
        payload={"issue_number": n, "delivery_mode": "workspace_artifact",
                 "target_base_sha_unresolved": True,
                 "target_base_sha_error": "vcs_unreachable"},
        status="failed")
    rep = hg.check_task_handoff(_task(n, event_seq=seq))
    assert rep["reason"] != "target_base_sha_unresolved", rep


def test_unresolved_base_sha_not_blocked_when_not_applicable():
    scene = "scene-base-not-applicable"
    _fresh(scene)
    n = _issue(scene, 1006)
    seq = append_event(
        repo_key=REPO, event_type="a2a_event", agent_type="coding",
        payload={"issue_number": n,
                 "target_base_sha_not_applicable": True,
                 "target_base_sha_unresolved": True,
                 "target_base_sha_error": "vcs_unreachable"},
        status="failed")
    rep = hg.check_task_handoff(_task(n, event_seq=seq))
    assert rep["reason"] != "target_base_sha_unresolved", rep


def test_pr_subscription_and_autopilot_are_exempt():
    for ident in ("#pr_123_abc", "", "not-a-number-xx"):
        rep = hg.check_task_handoff({"id": "t", "repo_key": REPO,
                                     "agent_type": "qa", "issue_id": ident})
        assert rep["status"] == hg.STATUS_NOT_REQUIRED
        assert rep["reason"] == "no_issue_binding"


def test_missing_issue_row_is_exempt():
    scene = "scene-missing-issue"
    _fresh(scene)
    rep = hg.check_task_handoff(_task(999999))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "issue_missing"




def test_a2a_event_after_source_seq_is_ok():
    scene = "scene-a2a-ok"
    _fresh(scene)
    n = _issue(scene, 1010)
    base = _handoff_event(n, event_type="issue_opened", status="completed")
    _handoff_event(n, event_type="a2a_event", status="queued")
    rep = hg.check_task_handoff(_task(n, event_seq=base))
    assert rep["status"] == hg.STATUS_OK
    assert rep["reason"] == "a2a_event"


def _backdate_event(seq: int, created_at: str = "2020-01-01 00:00:00"):
    with db_lock:
        db.cursor().execute("UPDATE events SET created_at=? WHERE seq=?", (created_at, seq))
        db.commit()


def _skip_audit(number: int, reason: str):
    append_skipped_event(REPO, "a2a_event", reason, detail="test",
                         issue_id=f"#{number}")


def test_dedup_skipped_audit_marks_handoff_reused():
    for i, prefix in enumerate(("duplicate_key", "duplicate_fingerprint",
                                "duplicate_a2a", "cross_channel_active")):
        scene = f"scene-reuse-{prefix}"
        _fresh(scene)
        n = _issue(scene, 1200 + i)
        seq = _handoff_event(n, status="running")
        _backdate_event(seq)
        _skip_audit(n, f"{prefix}:{seq}")
        rep = hg.check_task_handoff(_task(n))
        assert rep["status"] == hg.STATUS_OK
        assert rep["reason"] == "a2a_event_reused"
        assert rep["reused_seq"] == seq


def test_active_dispatch_and_invalid_reused_events_stay_missing():
    scene = "scene-reuse-negative"
    _fresh(scene)
    n = _issue(scene, 1210)
    seq = _handoff_event(n, status="running")
    _backdate_event(seq)
    _skip_audit(n, f"active_dispatch:{seq}")
    rep = hg.check_task_handoff(_task(n))
    assert rep["status"] == hg.STATUS_MISSING

    other = _handoff_event(n + 1, status="running")
    _backdate_event(other)
    _skip_audit(n, f"duplicate_a2a:{other}")
    assert hg.check_task_handoff(_task(n))["status"] == hg.STATUS_MISSING

    _fresh(scene)
    n = _issue(scene, 1211)
    failed = _handoff_event(n, status="failed")
    _backdate_event(failed)
    _skip_audit(n, f"duplicate_key:{failed}")
    assert hg.check_task_handoff(_task(n))["status"] == hg.STATUS_MISSING

    _fresh(scene)
    n = _issue(scene, 1212)
    cancelled = _handoff_event(n, status="cancelled")
    _backdate_event(cancelled)
    _skip_audit(n, f"duplicate_fingerprint:{cancelled}")
    assert hg.check_task_handoff(_task(n))["status"] == hg.STATUS_MISSING

    _fresh(scene)
    n = _issue(scene, 1213)
    wrong_agent = append_event(
        repo_key=REPO, event_type="a2a_event", agent_type="sre",
        payload={"issue_number": n}, status="running")
    _backdate_event(wrong_agent)
    _skip_audit(n, f"cross_channel_active:{wrong_agent}")
    assert hg.check_task_handoff(_task(n))["status"] == hg.STATUS_MISSING


def test_duplicate_a2a_skip_response_audit_enables_reuse():
    scene = "scene-reuse-prod"
    _fresh(scene)
    n = _issue(scene, 1230)
    seq = _handoff_event(n, status="running")
    _backdate_event(seq)
    from src.domains.runtime.routes.webhook import (
        _duplicate_a2a_skip_response, _audit_duplicate_a2a_skip,
    )

    _audit_duplicate_a2a_skip("qa", REPO, seq)
    resp = _duplicate_a2a_skip_response("qa", REPO, seq)
    assert resp.status_code == 200
    with db_lock:
        row = db.cursor().execute(
            "SELECT issue_id, reason, detail FROM event_skipped "
            "WHERE repo_key=? AND issue_id=? ORDER BY id DESC LIMIT 1",
            (REPO, f"#{n}")).fetchone()
    assert row[0] == f"#{n}"
    assert row[1] == f"duplicate_a2a:{seq}"
    rep = hg.check_task_handoff(_task(n))
    assert rep["status"] == hg.STATUS_OK
    assert rep["reason"] == "a2a_event_reused"
    assert rep["reused_seq"] == seq


def test_only_historical_a2a_event_is_missing():
    scene = "scene-a2a-history"
    _fresh(scene)
    n = _issue(scene, 1011)
    old = _handoff_event(n, event_type="a2a_event")
    with db_lock:
        db.cursor().execute("UPDATE events SET created_at='2020-01-01 00:00:00' WHERE seq=?",
                            (old,))
        db.commit()
    rep = hg.check_task_handoff(_task(n, event_seq=old,
                                      started_at="2026-11-30T00:00:00+00:00"))
    assert rep["status"] == hg.STATUS_MISSING


def test_cross_scene_handoff_counts_as_a2a():
    scene = "scene-cross"
    _fresh(scene)
    n = _issue(scene, 1012)
    base = _handoff_event(n, event_type="issue_opened", status="completed")
    _handoff_event(n, event_type="cross_scene_handoff", status="completed")
    rep = hg.check_task_handoff(_task(n, event_seq=base))
    assert rep["status"] == hg.STATUS_OK


def test_pending_review_and_awaiting_input_are_ok():
    for scene, status in (("scene-pending", "pending_review"),
                          ("scene-awaiting", "awaiting_input")):
        _fresh(scene)
        n = _issue(scene, 1013 if status == "pending_review" else 1014, status=status)
        rep = hg.check_task_handoff(_task(n))
        assert rep["status"] == hg.STATUS_OK
        assert rep["reason"] == f"issue_waiting:{status}"


def test_completed_issue_is_exempt():
    scene = "scene-done-issue"
    _fresh(scene)
    n = _issue(scene, 1015, status="completed")
    rep = hg.check_task_handoff(_task(n))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "issue_terminal:completed"


def test_closed_issue_is_not_required(monkeypatch):
    scene = "scene-closed-issue"
    _fresh(scene)
    n = _issue(scene, 1016, status="processing")
    monkeypatch.setattr(hg, "_platform_issue_state", lambda repo, ident: "closed")
    rep = hg.check_task_handoff(_task(n, event_seq=1))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "issue_closed"
    assert rep["commands"] == [] and rep["guidance"] == ""


def test_closed_issue_short_circuits_before_handoff_event_check(monkeypatch):
    scene = "scene-closed-no-a2a"
    _fresh(scene)
    n = _issue(scene, 1017, status="processing")
    monkeypatch.setattr(hg, "_platform_issue_state", lambda repo, ident: "closed")
    rep = hg.check_task_handoff(_task(n, event_seq=0))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "issue_closed"


def test_open_issue_without_handoff_still_alerts(monkeypatch):
    scene = "scene-open-missing"
    _fresh(scene)
    n = _issue(scene, 1018, status="processing")
    monkeypatch.setattr(hg, "_platform_issue_state", lambda repo, ident: "open")
    rep = hg.check_task_handoff(_task(n, event_seq=1))
    assert rep["status"] == hg.STATUS_MISSING
    assert rep["reason"] == "no_handoff"
    assert rep["target_agent"] == "qa"
    assert len(rep["commands"]) == 3


def test_platform_state_read_failure_keeps_obligation(monkeypatch):
    scene = "scene-state-unknown"
    _fresh(scene)
    n = _issue(scene, 1019, status="processing")
    monkeypatch.setattr(hg, "_platform_issue_state", lambda repo, ident: "")
    rep = hg.check_task_handoff(_task(n, event_seq=1))
    assert rep["status"] == hg.STATUS_MISSING
    assert rep["reason"] == "no_handoff"




def test_missing_reports_three_exits_with_commands_and_guidance():
    scene = "scene-missing"
    _fresh(scene)
    n = _issue(scene, 1020)
    rep = hg.check_task_handoff(_task(n, event_seq=1))
    assert rep["status"] == hg.STATUS_MISSING
    assert rep["target_agent"] == "qa"
    assert rep["issue_number"] == n
    assert len(rep["commands"]) == 3
    assert "grape a2a handoff" in rep["commands"][0]
    assert '"agent":"<你判断的下一站>"' in rep["commands"][0]
    assert "grape issues pending-review" in rep["commands"][1]
    assert "grape issues awaiting-input" in rep["commands"][2]
    assert "由你判断" in rep["guidance"]
    assert "是否结束本单" in rep["guidance"]
    assert "现在不要结束本次会话" in rep["guidance"]


def test_missing_without_event_seq_uses_started_at_fallback():
    scene = "scene-fallback"
    _fresh(scene)
    n = _issue(scene, 1021)
    _handoff_event(n, event_type="a2a_event", status="completed")
    rep = hg.check_task_handoff(_task(n, event_seq=0,
                                      started_at="2020-01-01T00:00:00+00:00"))
    assert rep["status"] == hg.STATUS_OK
    assert rep["reason"] == "a2a_event_since_start"


def test_check_never_raises_on_db_failure(monkeypatch):
    monkeypatch.setattr(hg, "_read_issue", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    rep = hg.check_task_handoff({"id": "t", "repo_key": REPO,
                                 "agent_type": "coding", "issue_id": "#1",
                                 "event_seq": 1})
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "error"


def test_repo_key_isolation():
    scene = "scene-repo-iso"
    _fresh(scene)
    n = _issue(scene, 1022)
    task = _task(n, event_seq=1)
    task["repo_key"] = "gitcode:other/repo"
    rep = hg.check_task_handoff(task)
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "issue_missing"


def test_max_intermediate_resumes_default(monkeypatch):
    import importlib

    import src.domains.runtime.handoff_guard as hg

    monkeypatch.delenv("GRAPE_MAX_INTERMEDIATE_RESUMES", raising=False)
    importlib.reload(hg)
    try:
        assert hg.MAX_INTERMEDIATE_RESUMES == 3
    finally:
        importlib.reload(hg)


def test_max_intermediate_resumes_env_override(monkeypatch):
    import importlib

    import src.domains.runtime.handoff_guard as hg

    monkeypatch.setenv("GRAPE_MAX_INTERMEDIATE_RESUMES", "5")
    importlib.reload(hg)
    try:
        assert hg.MAX_INTERMEDIATE_RESUMES == 5
    finally:
        monkeypatch.delenv("GRAPE_MAX_INTERMEDIATE_RESUMES", raising=False)
        importlib.reload(hg)


def test_max_intermediate_resumes_garbage_falls_back(monkeypatch):
    import importlib

    import src.domains.runtime.handoff_guard as hg

    monkeypatch.setenv("GRAPE_MAX_INTERMEDIATE_RESUMES", "abc")
    importlib.reload(hg)
    try:
        assert hg.MAX_INTERMEDIATE_RESUMES == 3
    finally:
        monkeypatch.delenv("GRAPE_MAX_INTERMEDIATE_RESUMES", raising=False)
        importlib.reload(hg)


def test_max_intermediate_resumes_inf_falls_back(monkeypatch):
    import importlib

    import src.domains.runtime.handoff_guard as hg

    monkeypatch.setenv("GRAPE_MAX_INTERMEDIATE_RESUMES", "inf")
    importlib.reload(hg)
    try:
        assert hg.MAX_INTERMEDIATE_RESUMES == 3
    finally:
        monkeypatch.delenv("GRAPE_MAX_INTERMEDIATE_RESUMES", raising=False)
        importlib.reload(hg)
import asyncio
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_5168_compensation.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

import pytest
from fastapi import HTTPException

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock
from src.domains.runtime.routes.webhook import (
    A2AHandoffBody,
    _a2a_attach_compensation_notice,
    _a2a_manual_compensation,
    a2a_endpoint,
)

init_database()

REPO = "gitcode:owner/repo5168"
ISSUE = "5124"


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO,))
        try:
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO,))
        except Exception:
            pass
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO,))
        try:
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO,))
        except Exception:
            pass
        db.commit()


def _seed_source(payload, issue_id="#" + ISSUE, status="completed"):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=REPO, event_type="a2a_event", title="A2A: qa",
        issue_id=issue_id, source="a2a", agent_type="qa",
        summary="A2A: → qa", payload=payload, status=status)


def test_inherit_pr_and_trace_seq_from_source():
    source = _seed_source({"issue_number": ISSUE, "pr_number": "2659",
                           "source_seq": 147691, "ref_seq": 147691})
    payload = {"compensated_by": "manual:tester"}
    info = _a2a_manual_compensation(
        payload=payload, issue_number=ISSUE, pr_number="",
        source_seq=source, repo_key=REPO, account="tester")
    assert info["source_event_seq"] == source
    assert info["pr_number"] == "2659"
    assert info["source_pr_number_missing"] is False
    assert payload["pr_number"] == "2659"
    assert payload["source_seq"] == source
    assert payload["ref_seq"] == source
    assert payload["compensated_by"] == "manual:tester"
    assert payload["source_event_seq"] == source


def test_request_non_empty_pr_wins():
    source = _seed_source({"issue_number": ISSUE, "pr_number": "2659"})
    payload = {"pr_number": "9999", "compensated_by": "manual:tester"}
    info = _a2a_manual_compensation(
        payload=payload, issue_number=ISSUE, pr_number="9999",
        source_seq=source, repo_key=REPO, account="tester")
    assert info["pr_number"] == "9999"
    assert payload["pr_number"] == "9999"
    assert payload["source_seq"] == source


def test_missing_source_pr_is_explicit():
    source = _seed_source({"issue_number": ISSUE, "pr_number": ""})
    payload = {"compensated_by": "manual:tester"}
    info = _a2a_manual_compensation(
        payload=payload, issue_number=ISSUE, pr_number="",
        source_seq=source, repo_key=REPO, account="tester")
    assert info["source_pr_number_missing"] is True
    assert payload["source_pr_number_missing"] is True
    result = _a2a_attach_compensation_notice({"status": "ok", "seq": 1}, info)
    assert result["source_pr_number_missing"] is True
    assert "pr_number" in result["source_pr_number_prompt"]


def test_source_event_not_found_raises():
    with pytest.raises(HTTPException) as ei:
        _a2a_manual_compensation(
            payload={"compensated_by": "manual:tester"},
            issue_number=ISSUE, pr_number="", source_seq=987654321,
            repo_key=REPO, account="tester")
    assert ei.value.detail["reason_code"] == "source_event_not_found"


def test_source_event_repo_mismatch_raises():
    source = _seed_source({"issue_number": ISSUE, "pr_number": "2659"})
    with pytest.raises(HTTPException) as ei:
        _a2a_manual_compensation(
            payload={"compensated_by": "manual:tester"},
            issue_number=ISSUE, pr_number="", source_seq=source,
            repo_key="gitcode:owner/other", account="tester")
    assert ei.value.detail["reason_code"] == "source_event_repo_mismatch"


def test_normal_dispatch_not_compensated():
    source = _seed_source({"issue_number": ISSUE, "pr_number": "2659"})
    payload = {"pr_number": ""}
    info = _a2a_manual_compensation(
        payload=payload, issue_number=ISSUE, pr_number="",
        source_seq=source, repo_key=REPO, account="tester")
    assert info == {}
    assert "source_seq" not in payload
    assert "compensated_by" not in payload


def test_redo_passes_structured_source_marker(monkeypatch):
    from src.domains.runtime.routes.events import a2a_redo_event, A2ARedoBody
    source = _seed_source({"issue_number": ISSUE, "pr_number": "2659"})
    captured = {}

    async def _fake(request, body, user):
        captured["payload"] = dict(body.payload or {})
        return {"seq": 999}

    monkeypatch.setattr("src.domains.runtime.routes.webhook.a2a_endpoint", _fake)
    user = {"id": 1, "username": "tester", "auth_type": "session_token"}
    asyncio.run(a2a_redo_event(source, A2ARedoBody(agent="qa"), user))
    assert captured["payload"]["source_event_seq"] == source
    assert captured["payload"]["compensated_by"] == "manual:tester"


def _user(auth="jwt"):
    return {"id": 1, "username": "tester", "auth_type": auth}


def _seed_repo_and_issue():
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                "VALUES (?,?,?,?)", (REPO, "owner", "repo5168", "owner/repo5168"))
        except Exception:
            pass
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id) "
            "VALUES (0, '', ?, ?, 'processing', 'default')", (REPO, ISSUE))
        db.commit()


def test_endpoint_persists_inherited_payload(monkeypatch):
    source = _seed_source({"issue_number": ISSUE, "pr_number": "2659",
                           "source_seq": 147691, "ref_seq": 147691})
    _seed_repo_and_issue()
    monkeypatch.setattr(
        "src.domains.mgmt.public.get_managed_repos",
        lambda uid: [{"repo_key": REPO}])

    def _fake_dispatch(repo_key, seq, agent, evt, **kwargs):
        return {"status": "ok", "seq": seq, "agent": agent}

    monkeypatch.setattr(
        "src.domains.runtime.routes.webhook.run_a2a_dispatch", _fake_dispatch)

    body = A2AHandoffBody(agent="qa", payload={
        "repository": "owner/repo5168",
        "account": "tester",
        "issue_number": ISSUE,
        "pr_number": "",
        "source_event_seq": source,
        "compensated_by": "manual:tester",
        "exclude_event_seq": source,
        "context": f"用户手动补发 A2A[compensated_by=manual:tester]：原事件 seq={source}",
    })
    result = asyncio.run(a2a_endpoint(None, body, _user()))
    assert result.get("handoff_result") == "ok"
    new_seq = result.get("seq")
    assert new_seq and new_seq != source

    from src.domains.runtime import public as runtime_public
    payload = runtime_public.event_payload(new_seq)
    assert payload["pr_number"] == "2659"
    assert payload["source_seq"] == source
    assert payload["ref_seq"] == source
    assert payload["compensated_by"] == "manual:tester"
    assert result.get("compensated_by") == "manual:tester"
    assert result.get("source_event_seq") == source


def test_endpoint_missing_pr_returns_prompt(monkeypatch):
    source = _seed_source({"issue_number": ISSUE, "pr_number": ""})
    _seed_repo_and_issue()
    monkeypatch.setattr(
        "src.domains.mgmt.public.get_managed_repos",
        lambda uid: [{"repo_key": REPO}])

    def _fake_dispatch(repo_key, seq, agent, evt, **kwargs):
        return {"status": "ok", "seq": seq, "agent": agent}

    monkeypatch.setattr(
        "src.domains.runtime.routes.webhook.run_a2a_dispatch", _fake_dispatch)

    body = A2AHandoffBody(agent="qa", payload={
        "repository": "owner/repo5168",
        "account": "tester",
        "issue_number": ISSUE,
        "pr_number": "",
        "source_event_seq": source,
        "compensated_by": "manual:tester",
        "exclude_event_seq": source,
        "context": f"用户手动补发 A2A[compensated_by=manual:tester]：原事件 seq={source}",
    })
    result = asyncio.run(a2a_endpoint(None, body, _user()))
    assert result.get("source_pr_number_missing") is True
    assert "pr_number" in result.get("source_pr_number_prompt", "")

    from src.domains.runtime import public as runtime_public
    payload = runtime_public.event_payload(result.get("seq"))
    assert payload.get("source_pr_number_missing") is True

def test_patrol_marker_with_source_seq_not_compensated():
    from src.domains.runtime.routes.webhook import _a2a_compensation_intent
    source = _seed_source({"issue_number": ISSUE, "pr_number": "2659"})
    payload = {"compensated_by": "patrol:auto", "source_event_seq": source}
    seq, marker = _a2a_compensation_intent(payload, source)
    assert seq == 0 and marker == ""
    info = _a2a_manual_compensation(
        payload=payload, issue_number=ISSUE, pr_number="",
        source_seq=source, repo_key=REPO, account="patrol")
    assert info == {}
    assert "source_seq" not in payload


def test_source_event_issue_mismatch_raises():
    source = _seed_source({"issue_number": "9999", "pr_number": "8888"},
                          issue_id="#9999")
    with pytest.raises(HTTPException) as ei:
        _a2a_manual_compensation(
            payload={"compensated_by": "manual:tester"},
            issue_number=ISSUE, pr_number="", source_seq=source,
            repo_key=REPO, account="tester")
    assert ei.value.detail["reason_code"] == "source_event_issue_mismatch"
    assert ei.value.detail["source_issue"] == "9999"
    assert ei.value.detail["requested_issue"] == ISSUE


def test_issue_number_inherited_when_missing():
    source = _seed_source({"issue_number": ISSUE, "pr_number": "2659"})
    payload = {"compensated_by": "manual:tester"}
    info = _a2a_manual_compensation(
        payload=payload, issue_number="", pr_number="",
        source_seq=source, repo_key=REPO, account="tester")
    assert info["issue_number"] == ISSUE
    assert payload["issue_number"] == ISSUE
    assert info["pr_number"] == "2659"


def test_queue_payload_carries_compensation_fields():
    from src.domains.runtime.routes.webhook import _enqueue_a2a_queued
    source = _seed_source({"issue_number": ISSUE, "pr_number": ""})
    comp = {"compensated_by": "manual:tester", "source_event_seq": source,
            "source_pr_number_missing": True}
    qseq = _enqueue_a2a_queued(
        REPO, ISSUE, "qa", repository="owner/repo5168", account="tester",
        pr_number="", context="redo", carried_context=None, target_scene_id="",
        engine_config=None, ref_seq=source, idem_key="", fingerprint="fp5168",
        context_key="ctx5168", existing_seq=source, reason="downstream_running",
        runtime_id=0, backend="", skill_name="", skill_id=0, skill_path="",
        evt={"type": "a2a_event"}, summary="queued",
        blocking_seqs=[source], compensation_info=comp)
    assert qseq > 0
    from src.domains.runtime import public as runtime_public
    payload = runtime_public.event_payload(qseq)
    assert payload["compensated_by"] == "manual:tester"
    assert payload["source_event_seq"] == source
    assert payload.get("source_pr_number_missing") is True


def test_attach_notice_on_json_response():
    from fastapi.responses import JSONResponse
    info = {"compensated_by": "manual:tester", "source_event_seq": 42,
            "source_pr_number_missing": True}
    resp = _a2a_attach_compensation_notice(
        JSONResponse(status_code=200, content={"status": "ok"}), info)
    import json as _json
    content = _json.loads(resp.body)
    assert content["compensated_by"] == "manual:tester"
    assert content["source_event_seq"] == 42
    assert content["source_pr_number_missing"] is True
    assert "pr_number" in content["source_pr_number_prompt"]

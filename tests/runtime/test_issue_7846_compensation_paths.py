import uuid

import pytest


BRANCH = "weekly-mys"
SHA_TIP = "b" * 40


def _repo(tag):
    return f"gitcode:issue7846/{tag}-{uuid.uuid4().hex[:8]}"


def _event_payload(seq):
    from src.domains.runtime import public as rt_public
    return rt_public.event_payload(seq) or {}


class _Scope:
    def __init__(self, repo_key):
        self.resolved = True
        self.repo_key = repo_key
        self.probe_key = repo_key
        self.attempted_keys = (repo_key,)
        self.resolution_source = "explicit"

    def error(self):
        return None


def _seed_task(task_id, event_seq, repo_key, issue_id="#7846"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "issue_id, agent_type, prompt, status) VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, f"s_{task_id}", 0, event_seq, repo_key, issue_id, "issue", "p", "running"))
        db.commit()


def _drop_task(task_id):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        db.commit()


def test_backfilled_base_sha_is_reused_by_followup_handoff(monkeypatch):
    from src.domains.runtime import event_store
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.routes import webhook

    repo_key = _repo("reuse")
    failed_seq = event_store.append_event(
        repo_key=repo_key, event_type="a2a_event", title="handoff failed",
        issue_id="#7846", source="a2a", agent_type="coding", actor="tester",
        summary="A2A: → coding",
        payload={"issue_number": "7846", "context": "coding",
                 "target_base_ref": BRANCH,
                 "target_base_sha_unresolved": True,
                 "target_base_sha_error": "no_associated_pr"},
        status="failed")

    monkeypatch.setattr(webhook, "_resolve_a2a_repo_scope",
                        lambda repository: _Scope(repo_key))
    monkeypatch.setattr(webhook, "_authorize_a2a", lambda request, rk: None)
    monkeypatch.setattr(repogit, "resolve_issue_open_pr_base",
                        lambda rk, issue_number, token="": {})
    monkeypatch.setattr(repogit, "resolve_repo_default_branch", lambda rk: "main")
    monkeypatch.setattr(repogit, "resolve_branch_tip_sha",
                        lambda rk, branch, token="": {
                            "sha": SHA_TIP, "ref": branch,
                            "source": "api:branch_tip", "error": ""})

    body = webhook.A2ABaseShaResolveBody(
        repository="owner/repo", issue_number="7846", pr_number=0,
        target_branch=BRANCH)
    resolved = webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)
    assert resolved["ok"] is True
    assert resolved["backfilled"] is True
    assert resolved["event_seq"] == failed_seq
    assert _event_payload(failed_seq)["target_base_sha"] == SHA_TIP

    monkeypatch.setattr(repogit, "resolve_branch_tip_sha",
                        lambda rk, branch, token="": {
                            "sha": "", "ref": branch,
                            "source": "api:branch_tip",
                            "error": "target_branch_not_found"})

    handoff_seq = event_store.append_event(
        repo_key=repo_key, event_type="a2a_event", title="handoff retry",
        issue_id="#7846", source="a2a", agent_type="coding", actor="tester",
        summary="A2A: → coding",
        payload={"issue_number": "7846", "context": "coding retry",
                 "target_base_ref": BRANCH},
        status="running")
    payload = {"issue_number": "7846", "context": "coding retry",
               "target_base_ref": BRANCH}
    evt = {"payload": payload, "issue_id": "#7846"}
    fields = apply_a2a_sha_authority(repo_key, handoff_seq, "coding", evt, payload)

    assert fields["target_base_sha"] == SHA_TIP
    assert fields["target_base_sha_unresolved"] is False
    assert fields["target_base_sha_error"] == ""
    assert fields["target_base_sha_source"] == "existing_snapshot"
    assert payload["target_base_sha"] == SHA_TIP


def test_worker_session_can_redispatch_only_its_own_event(monkeypatch):
    from fastapi import HTTPException
    from src.api.deps import require_runtime_read
    from src.domains.runtime import event_store
    from src.domains.runtime.routes import events as ev

    repo_key = _repo("redispatch")
    caller_seq = event_store.append_event(
        repo_key=repo_key, event_type="a2a_event", title="caller",
        issue_id="#7846", source="a2a", agent_type="issue", actor="tester",
        summary="A2A: → issue", payload={"issue_number": "7846"}, status="running")
    failed_seq = event_store.append_event(
        repo_key=repo_key, event_type="a2a_event", title="handoff failed",
        issue_id="#7846", source="a2a", agent_type="coding", actor="tester",
        summary="A2A: → coding",
        payload={"issue_number": "7846", "source_seq": caller_seq},
        status="failed")
    caller_task = f"t_7846_caller_{uuid.uuid4().hex[:8]}"
    _seed_task(caller_task, caller_seq, repo_key)
    monkeypatch.setattr(ev, "_audit_admin_action", lambda *a, **k: None)
    monkeypatch.setattr(ev, "_redispatch_event",
                        lambda **kw: {"status": "redispatched",
                                      "task_id": "t_7846_related",
                                      "event_seq": failed_seq})

    worker = {
        "id": 1, "username": "", "token_type": "session_token",
        "auth_type": "session_token", "session_key": caller_task,
        "repo_key": repo_key, "agent_type": "issue",
    }
    try:
        res = ev._run_redispatch(
            failed_seq, local_only=False, user=worker, skip_debounce=True,
            clear_self_loop=False, reason="", refresh_binding=False)
        assert res["status"] == "redispatched"

        res_own = ev._run_redispatch(
            caller_seq, local_only=False, user=worker, skip_debounce=True,
            clear_self_loop=False, reason="", refresh_binding=False)
        assert res_own["status"] == "redispatched"

        assert require_runtime_read(worker) is worker
        user_scope = {"id": 1, "username": "owner", "auth_type": "jwt"}
        assert require_runtime_read(user_scope) is user_scope

        with pytest.raises(HTTPException) as tko_err:
            require_runtime_read({
                "id": 1, "username": "owner", "auth_type": "takeover",
                "session_key": "transfer:1", "repo_key": repo_key,
            })
        assert tko_err.value.status_code == 403

        unrelated = {**worker, "session_key": "t_7846_unrelated"}
        with pytest.raises(HTTPException) as unrelated_err:
            ev._run_redispatch(
                failed_seq, local_only=False, user=unrelated, skip_debounce=True,
                clear_self_loop=False, reason="", refresh_binding=False)
        assert unrelated_err.value.status_code == 403
        assert unrelated_err.value.detail["error_code"] == "WORKER_REDISPATCH_FORBIDDEN"

        wrong_repo = {**worker, "repo_key": "gitcode:other/repo"}
        with pytest.raises(HTTPException) as repo_err:
            ev._run_redispatch(
                failed_seq, local_only=False, user=wrong_repo, skip_debounce=True,
                clear_self_loop=False, reason="", refresh_binding=False)
        assert repo_err.value.status_code == 403

        with pytest.raises(HTTPException) as clear_err:
            ev._run_redispatch(
                failed_seq, local_only=False, user=worker, skip_debounce=True,
                clear_self_loop=True, reason="x", refresh_binding=False)
        assert clear_err.value.status_code == 403
    finally:
        _drop_task(caller_task)


def test_worker_redispatch_denies_linked_repo_even_if_read_scope_allows(monkeypatch):
    from fastapi import HTTPException
    from src.api import session_repo_scope
    from src.domains.runtime import event_store
    from src.domains.runtime.routes import events as ev

    bound_repo = _repo("bound")
    linked_repo = _repo("linked")
    caller_seq = event_store.append_event(
        repo_key=bound_repo, event_type="a2a_event", title="caller",
        issue_id="#7846", source="a2a", agent_type="issue", actor="tester",
        summary="A2A: → issue", payload={"issue_number": "7846"}, status="running")
    linked_seq = event_store.append_event(
        repo_key=linked_repo, event_type="a2a_event", title="linked",
        issue_id="#7846", source="a2a", agent_type="coding", actor="tester",
        summary="A2A: → coding",
        payload={"issue_number": "7846", "source_seq": caller_seq}, status="failed")
    caller_task = f"t_7846_bound_{uuid.uuid4().hex[:8]}"
    _seed_task(caller_task, caller_seq, bound_repo)
    monkeypatch.setattr(ev, "_audit_admin_action", lambda *a, **k: None)
    monkeypatch.setattr(ev, "_redispatch_event", lambda **kw: {"status": "redispatched"})
    monkeypatch.setattr(session_repo_scope, "allowed_repo_keys",
                        lambda user: [bound_repo, linked_repo])
    worker = {
        "id": 1, "username": "", "token_type": "session_token",
        "auth_type": "session_token", "session_key": caller_task,
        "repo_key": bound_repo, "agent_type": "issue",
    }
    try:
        with pytest.raises(HTTPException) as err:
            ev._run_redispatch(
                linked_seq, local_only=False, user=worker, skip_debounce=True,
                clear_self_loop=False, reason="", refresh_binding=False)
        assert err.value.status_code == 403
        assert err.value.detail["error_code"] == "WORKER_REDISPATCH_REPO_FORBIDDEN"
    finally:
        _drop_task(caller_task)


def test_reuse_requires_same_target_ref(monkeypatch):
    from src.domains.runtime import event_store
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.routes import webhook

    repo_key = _repo("refmismatch")
    event_store.append_event(
        repo_key=repo_key, event_type="a2a_event", title="resolved",
        issue_id="#7846", source="a2a", agent_type="coding", actor="tester",
        summary="A2A: → coding",
        payload={"issue_number": "7846", "target_base_ref": BRANCH,
                 "target_base_sha": SHA_TIP,
                 "target_base_sha_source": "api:branch_tip",
                 "target_base_sha_unresolved": False},
        status="completed")
    failed_seq = event_store.append_event(
        repo_key=repo_key, event_type="a2a_event", title="failed",
        issue_id="#7846", source="a2a", agent_type="coding", actor="tester",
        summary="A2A: → coding",
        payload={"issue_number": "7846", "context": "coding",
                 "target_base_ref": "other-branch",
                 "target_base_sha_unresolved": True,
                 "target_base_sha_error": "no_associated_pr"},
        status="failed")

    monkeypatch.setattr(webhook, "_resolve_a2a_repo_scope",
                        lambda repository: _Scope(repo_key))
    monkeypatch.setattr(webhook, "_authorize_a2a", lambda request, rk: None)
    monkeypatch.setattr(repogit, "resolve_issue_open_pr_base",
                        lambda rk, issue_number, token="": {})
    monkeypatch.setattr(repogit, "resolve_repo_default_branch", lambda rk: "main")
    monkeypatch.setattr(repogit, "resolve_branch_tip_sha",
                        lambda rk, branch, token="": {
                            "sha": "", "ref": branch,
                            "source": "api:branch_tip",
                            "error": "target_branch_not_found"})

    body = webhook.A2ABaseShaResolveBody(
        repository="owner/repo", issue_number="7846", pr_number=0,
        target_branch="other-branch", event_seq=failed_seq)
    resolved = webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)
    assert resolved["ok"] is False
    assert resolved["target_base_sha"] == ""

    payload = {"issue_number": "7846", "context": "coding",
               "target_base_ref": "other-branch"}
    fields = apply_a2a_sha_authority(
        repo_key, failed_seq, "coding",
        {"payload": payload, "issue_id": "#7846"}, payload)
    assert fields["target_base_sha"] == ""
    assert fields["target_base_sha_unresolved"] is True
    assert event_store.latest_resolved_issue_base_sha(
        repo_key, "#7846", target_ref="") == {}


def test_resolve_reuses_same_branch_snapshot_and_backfills(monkeypatch):
    from src.domains.runtime import event_store
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.routes import webhook

    repo_key = _repo("reuse-resolve")
    event_store.append_event(
        repo_key=repo_key, event_type="a2a_event", title="resolved",
        issue_id="#7846", source="a2a", agent_type="coding", actor="tester",
        summary="A2A: → coding",
        payload={"issue_number": "7846", "target_base_ref": BRANCH,
                 "target_base_sha": SHA_TIP,
                 "target_base_sha_source": "api:branch_tip",
                 "target_base_sha_unresolved": False},
        status="completed")
    failed_seq = event_store.append_event(
        repo_key=repo_key, event_type="a2a_event", title="failed",
        issue_id="#7846", source="a2a", agent_type="coding", actor="tester",
        summary="A2A: → coding",
        payload={"issue_number": "7846", "context": "coding",
                 "target_base_ref": BRANCH,
                 "target_base_sha_unresolved": True,
                 "target_base_sha_error": "no_associated_pr"},
        status="failed")

    monkeypatch.setattr(webhook, "_resolve_a2a_repo_scope",
                        lambda repository: _Scope(repo_key))
    monkeypatch.setattr(webhook, "_authorize_a2a", lambda request, rk: None)
    monkeypatch.setattr(repogit, "resolve_issue_open_pr_base",
                        lambda rk, issue_number, token="": {})
    monkeypatch.setattr(repogit, "resolve_repo_default_branch", lambda rk: "main")
    monkeypatch.setattr(repogit, "resolve_branch_tip_sha",
                        lambda rk, branch, token="": {
                            "sha": "", "ref": branch,
                            "source": "api:branch_tip",
                            "error": "target_branch_not_found"})

    body = webhook.A2ABaseShaResolveBody(
        repository="owner/repo", issue_number="7846", pr_number=0,
        target_branch=BRANCH, event_seq=failed_seq)
    resolved = webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)
    assert resolved["ok"] is True
    assert resolved["backfilled"] is True
    assert resolved["event_seq"] == failed_seq
    assert resolved["target_base_sha"] == SHA_TIP
    assert _event_payload(failed_seq)["target_base_sha"] == SHA_TIP


def test_worker_redispatch_route_goes_through_runtime_read_dependency(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.api.deps import get_current_user_or_api_key
    from src.domains.runtime import event_store
    from src.domains.runtime.routes import events as ev

    repo_key = _repo("route")
    own_seq = event_store.append_event(
        repo_key=repo_key, event_type="a2a_event", title="caller",
        issue_id="#7846", source="a2a", agent_type="issue", actor="tester",
        summary="A2A: → issue", payload={"issue_number": "7846"}, status="failed")
    own_task = f"t_7846_route_{uuid.uuid4().hex[:8]}"
    _seed_task(own_task, own_seq, repo_key)
    monkeypatch.setattr(ev, "_audit_admin_action", lambda *a, **k: None)
    monkeypatch.setattr(ev, "_redispatch_event",
                        lambda **kw: {"status": "redispatched",
                                      "task_id": "t_7846_route_target",
                                      "event_seq": own_seq})
    app = FastAPI()
    app.include_router(ev.router)
    worker = {
        "id": 1, "username": "", "token_type": "session_token",
        "auth_type": "session_token", "session_key": own_task,
        "repo_key": repo_key, "agent_type": "issue",
    }
    try:
        app.dependency_overrides[get_current_user_or_api_key] = lambda: worker
        resp = TestClient(app).post(f"/api/events/{own_seq}/redispatch")
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "redispatched"

        takeover = {
            "id": 1, "username": "owner", "auth_type": "takeover",
            "session_key": "takeover:1", "repo_key": repo_key,
        }
        app.dependency_overrides[get_current_user_or_api_key] = lambda: takeover
        resp = TestClient(app).post(f"/api/events/{own_seq}/redispatch")
        assert resp.status_code == 403

        unbound = {**worker, "repo_key": ""}
        app.dependency_overrides[get_current_user_or_api_key] = lambda: unbound
        resp = TestClient(app).post(f"/api/events/{own_seq}/redispatch")
        assert resp.status_code == 403
        assert resp.json()["detail"]["error_code"] == "WORKER_REDISPATCH_REPO_MISSING"

        no_session = {**worker, "session_key": ""}
        app.dependency_overrides[get_current_user_or_api_key] = lambda: no_session
        resp = TestClient(app).post(f"/api/events/{own_seq}/redispatch")
        assert resp.status_code == 403
        assert resp.json()["detail"]["error_code"] == "WORKER_REDISPATCH_FORBIDDEN"
    finally:
        app.dependency_overrides.clear()
        _drop_task(own_task)

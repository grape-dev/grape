
import os

import pytest
from fastapi import HTTPException

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

from src.kernel.repo_key import (
    A2A_TARGET_ACCOUNT_OWNER,
    A2A_TARGET_INVALID_KEY,
    A2A_TARGET_INVALID_PROVIDER,
    A2A_TARGET_NOT_MANAGED,
    A2A_UPSTREAM_NOT_FOUND,
    outbound_repo_key_error,
)
from src.domains.runtime.a2a_repo_scope import (
    RepoKeyResolution,
    outbound_target_error,
    resolve_a2a_repo_key,
    resolve_a2a_repo_scope,
)
from src.kernel.session_manager import db, db_lock

UNMANAGED = "grape_dev_bot/grape-skills"
UNMANAGED_KEY = "gitcode:grape_dev_bot/grape-skills"
REGISTERED_KEY = "gitee:grape-dev/grape-skills"


@pytest.fixture(autouse=True)
def _init_db():
    from src.api.db_setup import init_database
    init_database()
    _cleanup()
    yield
    _cleanup()


def _cleanup():
    keys = (REGISTERED_KEY, UNMANAGED_KEY, "gitcode:grape-dev/grape-skills",
            "gitee:grape-dev/grape-skills")
    with db_lock:
        c = db.cursor()
        for table in ("events", "managed_repos", "event_skipped"):
            for _rk in keys:
                try:
                    c.execute(f"DELETE FROM {table} WHERE repo_key=?", (_rk,))
                except Exception:
                    pass
        db.commit()


def _seed_managed(repo_key: str, bot_username: str = "") -> None:
    owner, _, name = repo_key.split(":", 1)[-1].partition("/")
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, "
            "full_name, bot_username) VALUES (?,?,?,?,?)",
            (repo_key, owner, name, f"{owner}/{name}", bot_username))
        db.commit()


def _event_rows(repo_key: str) -> list[tuple]:
    import json
    with db_lock:
        c = db.cursor()
        c.execute("SELECT seq, status, payload, result FROM events WHERE repo_key=? "
                  "ORDER BY seq DESC", (repo_key,))
        return [(r[0], r[1], json.loads(r[2] or "{}"), r[3] or "") for r in c.fetchall()]



def test_unmanaged_repository_has_no_defaulted_owner():
    res = RepoKeyResolution.resolve(UNMANAGED)
    assert res.resolved is False
    err = res.error()
    assert err is not None
    assert err.code == A2A_TARGET_NOT_MANAGED
    assert UNMANAGED in err.attempted_keys
    assert all(k.endswith(UNMANAGED) for k in err.attempted_keys)
    assert res.probe_key == UNMANAGED_KEY
    assert res.repo_key == ""
    assert err.repo_key == ""
    assert "defaulting to" not in res.failure_warning()
    assert err.code in res.failure_warning()


def test_resolve_a2a_repo_key_returns_empty_when_unmanaged(caplog):
    with caplog.at_level("WARNING"):
        assert resolve_a2a_repo_key(UNMANAGED) == ""
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(A2A_TARGET_NOT_MANAGED in m for m in warnings)
    assert not any("defaulting to" in m for m in warnings)


def test_resolution_source_marks_explicit_and_managed():
    explicit = resolve_a2a_repo_scope("github:grape-dev/grape-skills")
    assert explicit.resolved is True
    assert explicit.resolution_source == "explicit"
    _seed_managed(REGISTERED_KEY)
    managed = resolve_a2a_repo_scope("grape-dev/grape-skills")
    assert managed.resolved is True
    assert managed.repo_key == REGISTERED_KEY
    assert managed.resolution_source == "managed_repos"
    assert resolve_a2a_repo_key("grape-dev/grape-skills") == REGISTERED_KEY


def test_lookup_failure_is_fail_closed(monkeypatch):
    from src.domains.mgmt import public as mgmt_public

    def _boom(_keys):
        raise RuntimeError("db down")

    monkeypatch.setattr(mgmt_public, "repo_key_in_candidates", _boom)
    res = RepoKeyResolution.resolve("acme/lookupboom")
    assert res.resolved is False
    assert res.lookup_failed is True
    err = res.error()
    assert err is not None
    assert err.code == "A2A_MANAGED_LOOKUP_FAILED"
    assert resolve_a2a_repo_key("acme/lookupboom") == ""



def test_outbound_rejects_account_owner():
    assert outbound_repo_key_error(UNMANAGED_KEY,
                                   {"grape_dev_bot"}) == A2A_TARGET_ACCOUNT_OWNER
    assert outbound_repo_key_error(UNMANAGED_KEY, {"grape_dev_bot".upper()}) == \
        A2A_TARGET_ACCOUNT_OWNER
    assert outbound_repo_key_error("gitcode:grape-dev/grape-skills",
                                   {"grape_dev_bot"}) == ""


def test_outbound_rejects_malformed_keys():
    assert outbound_repo_key_error("", ("grape_dev_bot",)) == A2A_TARGET_INVALID_KEY
    assert outbound_repo_key_error("gitcode:owneronly",
                                   ("grape_dev_bot",)) == A2A_TARGET_INVALID_KEY
    assert outbound_repo_key_error("gitcode:own er/repo",
                                   ("grape_dev_bot",)) == A2A_TARGET_INVALID_KEY


def test_outbound_target_error_uses_bot_registry(monkeypatch):
    from src.domains.runtime import a2a_repo_scope

    monkeypatch.setattr(a2a_repo_scope, "bot_account_names", lambda: {"grape_dev_bot"})
    assert outbound_target_error(UNMANAGED_KEY) == A2A_TARGET_ACCOUNT_OWNER
    assert outbound_target_error("gitcode:grape-dev/grape-skills") == ""



def test_managed_account_owner_skips_account_check(monkeypatch):
    from src.domains.runtime import a2a_repo_scope

    monkeypatch.setattr(a2a_repo_scope, "bot_account_names", lambda: {"grape_dev_bot"})
    assert outbound_target_error(UNMANAGED_KEY,
                                 resolution_source="managed_repos") == ""
    assert outbound_repo_key_error(UNMANAGED_KEY, {"grape_dev_bot"},
                                   skip_account_check=True) == ""


def test_unregistered_account_owner_still_rejected(monkeypatch):
    from src.domains.runtime import a2a_repo_scope

    monkeypatch.setattr(a2a_repo_scope, "bot_account_names", lambda: {"grape_dev_bot"})
    assert outbound_target_error(UNMANAGED_KEY) == A2A_TARGET_ACCOUNT_OWNER
    assert outbound_target_error(UNMANAGED_KEY,
                                 resolution_source="") == A2A_TARGET_ACCOUNT_OWNER



def test_managed_repo_skips_provider_whitelist_when_catalog_degraded(monkeypatch):
    import src.kernel.repo_key as repo_key_mod
    from src.domains.runtime import a2a_repo_scope

    monkeypatch.setattr(repo_key_mod, "provider_prefixes", lambda: {"gitcode"})
    monkeypatch.setattr(a2a_repo_scope, "bot_account_names", lambda: set())
    assert outbound_repo_key_error(REGISTERED_KEY, set()) == \
        "A2A_TARGET_INVALID_PROVIDER"
    assert outbound_target_error(REGISTERED_KEY,
                                 resolution_source="managed_repos") == ""
    assert outbound_repo_key_error(REGISTERED_KEY, set(),
                                   skip_provider_check=True) == ""



def test_resolution_failure_does_not_occupy_idempotency_key():
    import json

    from src.domains.runtime.event_store import (
        find_event_by_idempotency_key,
        record_a2a_resolution_failure,
    )

    _ik = "issue-4797-a2a-coding-r1"
    seq = record_a2a_resolution_failure(
        UNMANAGED_KEY,
        error={"error_code": A2A_TARGET_NOT_MANAGED, "repo_key": UNMANAGED_KEY,
               "attempted_keys": [UNMANAGED], "resolution_source": ""},
        repository=UNMANAGED, issue_number="4797", agent_type="coding",
        idempotency_key=_ik, fingerprint="deadbeefdeadbeef")
    assert seq > 0
    assert find_event_by_idempotency_key(UNMANAGED_KEY, _ik) is None
    with db_lock:
        c = db.cursor()
        c.execute("SELECT idempotency_key, payload FROM events WHERE seq=?", (seq,))
        col_key, payload = c.fetchone()
    assert col_key in ("", None)
    assert json.loads(payload)["idempotency_key"] == _ik



def test_endpoint_dispatches_registered_repo_when_catalog_degraded(monkeypatch):
    _seed_managed(REGISTERED_KEY)
    import src.domains.runtime.event_store as event_store
    import src.api.session_store as session_store
    import src.kernel.repo_key as repo_key_mod
    from src.domains.runtime import a2a_repo_scope
    from src.domains.runtime.routes import webhook

    monkeypatch.setattr(repo_key_mod, "provider_prefixes", lambda: {"gitcode"})
    monkeypatch.setattr(a2a_repo_scope, "bot_account_names", lambda: set())
    monkeypatch.setattr(webhook, "_authorize_a2a",
                        lambda request, repo_key: {"user_id": 1, "username": "u"})
    monkeypatch.setattr(webhook, "_issue_exists_in_db",
                        lambda repo_key, issue_number: True)
    monkeypatch.setattr(webhook, "_scene_node_check",
                        lambda repo_key, issue_number, agent_name: {"in_scene": True})
    monkeypatch.setattr(webhook, "run_a2a_dispatch",
                        lambda *a, **kw: {"status": "ok", "seq": 4343, "agent": "coding"})
    monkeypatch.setattr(session_store, "is_agent_enabled", lambda repo_key, agent: True)
    monkeypatch.setattr(event_store, "append_event", lambda **kw: 4343)
    out = _run_endpoint(webhook, REGISTERED_KEY)
    assert out["seq"] == 4343
    assert _event_rows(REGISTERED_KEY) == []


def test_endpoint_dispatches_registered_account_owner(monkeypatch):
    _seed_managed(UNMANAGED_KEY, bot_username="grape_dev_bot")
    import src.api.session_store as session_store
    import src.domains.runtime.event_store as event_store
    from src.domains.runtime import a2a_repo_scope
    from src.domains.runtime.routes import webhook

    monkeypatch.setattr(a2a_repo_scope, "bot_account_names", lambda: {"grape_dev_bot"})
    monkeypatch.setattr(webhook, "_authorize_a2a",
                        lambda request, repo_key: {"user_id": 1, "username": "u"})
    monkeypatch.setattr(webhook, "_issue_exists_in_db",
                        lambda repo_key, issue_number: True)
    monkeypatch.setattr(webhook, "_scene_node_check",
                        lambda repo_key, issue_number, agent_name: {"in_scene": True})
    monkeypatch.setattr(webhook, "run_a2a_dispatch",
                        lambda *a, **kw: {"status": "ok", "seq": 4344, "agent": "coding"})
    monkeypatch.setattr(session_store, "is_agent_enabled", lambda repo_key, agent: True)
    monkeypatch.setattr(event_store, "append_event", lambda **kw: 4344)
    out = _run_endpoint(webhook, UNMANAGED)
    assert out["seq"] == 4344
    assert _event_rows(UNMANAGED_KEY) == []


def test_endpoint_dispatches_backfilled_account_owner(monkeypatch):
    import src.api.session_store as session_store
    import src.domains.runtime.event_store as event_store
    from src.domains.runtime import a2a_repo_scope
    from src.domains.runtime.routes import webhook

    monkeypatch.setattr(a2a_repo_scope, "bot_account_names", lambda: {"grape_dev_bot"})
    monkeypatch.setattr(webhook, "_a2a_repo_fallback_check",
                        lambda repo_key, hint: "ok")
    monkeypatch.setattr(webhook, "_a2a_register_repo", lambda repo_key: None)
    monkeypatch.setattr(webhook, "_authorize_a2a",
                        lambda request, repo_key: {"user_id": 1, "username": "u"})
    monkeypatch.setattr(webhook, "_issue_exists_in_db",
                        lambda repo_key, issue_number: True)
    monkeypatch.setattr(webhook, "_scene_node_check",
                        lambda repo_key, issue_number, agent_name: {"in_scene": True})
    monkeypatch.setattr(webhook, "run_a2a_dispatch",
                        lambda *a, **kw: {"status": "ok", "seq": 4345, "agent": "coding"})
    monkeypatch.setattr(session_store, "is_agent_enabled", lambda repo_key, agent: True)
    monkeypatch.setattr(event_store, "append_event", lambda **kw: 4345)
    out = _run_endpoint(webhook, UNMANAGED)
    assert out["seq"] == 4345



def _stub(token: str = ""):
    from types import SimpleNamespace

    class _Q:
        def get(self, k, default=None):
            return default

    return SimpleNamespace(
        headers={"authorization": f"Bearer {token}" if token else "",
                 "X-Bot-Token": ""},
        query_params=_Q())


def test_authorize_unmanaged_repo_without_token_is_rejected():
    from src.domains.runtime.routes.webhook import _authorize_a2a

    with pytest.raises(HTTPException) as ei:
        _authorize_a2a(_stub("anything"), "gitcode:o/unmanaged4091")
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == A2A_TARGET_NOT_MANAGED



def _patch_endpoint(monkeypatch, verdict: str):
    from src.domains.runtime.routes import webhook
    import src.api.session_store as session_store

    monkeypatch.setattr(webhook, "_authorize_a2a",
                        lambda request, repo_key: {"user_id": 1, "username": "u"})
    monkeypatch.setattr(webhook, "_a2a_repo_fallback_check",
                        lambda repo_key, hint: verdict)
    monkeypatch.setattr(webhook, "_a2a_register_repo", lambda repo_key: None)
    monkeypatch.setattr(session_store, "is_agent_enabled", lambda repo_key, agent: True)
    return webhook


def _run_endpoint(webhook, repository: str, issue_number: str = "4797"):
    import asyncio

    body = webhook.A2AHandoffBody(agent="coding", payload={
        "repository": repository, "issue_number": issue_number,
        "context": "review", "account": "songspace"})
    return asyncio.run(webhook.a2a_endpoint(None, body, None))


def test_upstream_404_records_terminal_failure_event(monkeypatch):
    webhook = _patch_endpoint(monkeypatch, "not_found")
    with pytest.raises(HTTPException) as ei:
        _run_endpoint(webhook, UNMANAGED)
    detail = ei.value.detail
    assert ei.value.status_code == 400
    assert detail["error_code"] == A2A_UPSTREAM_NOT_FOUND
    assert detail["repo_key"] == UNMANAGED_KEY
    assert detail["attempted_keys"]
    assert detail["seq"] > 0

    rows = _event_rows(UNMANAGED_KEY)
    assert rows, "上游 404 必须落事件终态（不得静默 defer）"
    seq, status, payload, result = rows[0]
    assert seq == detail["seq"]
    assert status == "failed"
    assert payload["error_code"] == A2A_UPSTREAM_NOT_FOUND
    assert payload["repo_key"] == UNMANAGED_KEY
    assert payload["resolution_source"] in ("", "managed_repos", "explicit")
    assert UNMANAGED in payload["attempted_keys"]
    assert A2A_UPSTREAM_NOT_FOUND in result


def test_no_evidence_marks_target_not_managed_without_upstream_call(monkeypatch):
    webhook = _patch_endpoint(monkeypatch, "no_token")
    monkeypatch.setattr(webhook, "_authorize_a2a", lambda request, repo_key: None)
    probes: list = []
    monkeypatch.setattr(webhook, "_a2a_repo_fallback_check",
                        lambda repo_key, hint: probes.append(repo_key) or "no_token")
    with pytest.raises(HTTPException) as ei:
        _run_endpoint(webhook, UNMANAGED)
    assert ei.value.detail["error_code"] == A2A_TARGET_NOT_MANAGED
    assert probes == [], "无可信凭据时不得对被拒键发起上游请求"
    rows = _event_rows(UNMANAGED_KEY)
    assert rows and rows[0][1] == "failed"
    assert rows[0][2]["error_code"] == A2A_TARGET_NOT_MANAGED


def test_unsupported_provider_verdict_maps_to_invalid_provider(monkeypatch):
    webhook = _patch_endpoint(monkeypatch, "unsupported")
    monkeypatch.setattr(webhook, "_authorize_a2a",
                        lambda request, repo_key: {"user_id": 1, "username": "u"})
    with pytest.raises(HTTPException) as ei:
        _run_endpoint(webhook, UNMANAGED)
    assert ei.value.status_code == 400
    assert ei.value.detail["error_code"] == A2A_TARGET_INVALID_PROVIDER
    assert ei.value.detail["error_code"] != A2A_TARGET_NOT_MANAGED
    rows = _event_rows(UNMANAGED_KEY)
    assert rows and rows[0][1] == "failed"
    assert rows[0][2]["error_code"] == A2A_TARGET_INVALID_PROVIDER


def test_registered_repo_still_dispatches(monkeypatch):
    _seed_managed(REGISTERED_KEY)
    from src.domains.runtime.routes import webhook
    import src.api.session_store as session_store
    import src.domains.runtime.event_store as event_store

    monkeypatch.setattr(webhook, "_authorize_a2a",
                        lambda request, repo_key: {"user_id": 1, "username": "u"})
    monkeypatch.setattr(webhook, "_issue_exists_in_db",
                        lambda repo_key, issue_number: True)
    monkeypatch.setattr(webhook, "_scene_node_check",
                        lambda repo_key, issue_number, agent_name: {"in_scene": True})
    monkeypatch.setattr(webhook, "run_a2a_dispatch",
                        lambda *a, **kw: {"status": "ok", "seq": 4242, "agent": "coding"})
    monkeypatch.setattr(session_store, "is_agent_enabled", lambda repo_key, agent: True)
    monkeypatch.setattr(event_store, "append_event", lambda **kw: 4242)
    out = _run_endpoint(webhook, "grape-dev/grape-skills")
    assert out["seq"] == 4242
    assert _event_rows(REGISTERED_KEY) == []



def test_skip_response_keeps_idempotency_context_on_409():
    import json

    from src.domains.runtime.routes.webhook import _a2a_skip_response

    resp = _a2a_skip_response(
        "not_in_scene", agent="coding", status="skipped", status_code=409,
        error_code="A2A_AGENT_NOT_IN_SCENE", repo_key=UNMANAGED_KEY,
        resolution_source="explicit", idempotency_key="issue-4797-a2a-coding-r1")
    body = json.loads(resp.body)
    assert resp.status_code == 409
    assert body["error_code"] == "A2A_AGENT_NOT_IN_SCENE"
    assert body["repo_key"] == UNMANAGED_KEY
    assert body["idempotency_key"] == "issue-4797-a2a-coding-r1"
    assert body["resolution_source"] == "explicit"
    assert body["ok"] is False and body["skipped"] == "not_in_scene"


def test_skip_response_omits_unset_context_fields():
    import json

    from src.domains.runtime.routes.webhook import _a2a_skip_response

    body = json.loads(_a2a_skip_response("task_cancelled").body)
    assert "error_code" not in body
    assert "idempotency_key" not in body
    assert "resolution_source" not in body


def test_skip_response_reserved_keys_not_overridden():
    import json

    from src.domains.runtime.routes.webhook import _a2a_skip_response

    body = json.loads(_a2a_skip_response(
        "not_in_scene", error_code="A2A_AGENT_NOT_IN_SCENE", repo_key=REGISTERED_KEY,
        resolution_source="managed_repos", idempotency_key="issue-1:qa",
        extra={"error_code": "evil", "repo_key": "evil",
               "resolution_source": "evil", "idempotency_key": "evil"}).body)
    assert body["error_code"] == "A2A_AGENT_NOT_IN_SCENE"
    assert body["repo_key"] == REGISTERED_KEY
    assert body["resolution_source"] == "managed_repos"
    assert body["idempotency_key"] == "issue-1:qa"

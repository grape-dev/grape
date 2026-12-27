"""Issue #8032: A2A repository validation accepts nested namespaces and provider repo keys."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import HTTPException

from src.domains.runtime.a2a_repo_scope import (
    InvalidRepositoryError,
    normalize_a2a_repository,
)
from src.domains.runtime.routes import webhook
from src.kernel.session_manager import db, db_lock

NESTED_PREFIXED = "gitlab-imom:imom/public/imom-code/test-grape"
NESTED_BARE = "imom/public/imom-code/test-grape"
NESTED_MANAGED_KEY = "gitlab:imom/public/imom-code/test-grape"
ISSUE = "8032"

CARD = {
    "name": "GitLab Imom", "dialect": "gitlab", "host": "gitlab.imom.example.com",
    "webhook_path": "/webhook/gitlab-imom", "event_header": "X-Gitlab-Event",
    "api_base": "https://gitlab.imom.example.com/api/v4",
    "api_auth": "private_token", "webhook_verify": "token_compare",
    "clone_auth": "oauth2", "webhook_dialect": "gitlab_v4",
    "download_base": "https://gitlab.imom.example.com",
}

INVALID_VALUES = (
    "",
    "   ",
    "a",
    "a//b",
    "/a/b",
    "a/b/",
    "a/../b",
    "a/./b",
    "a/..",
    "./a/b",
    "a/ b",
    "a/b c",
    ":a/b",
    "a/b:c",
    "..:a/b",
    ".:a/b",
    "a/b\x00",
    "a/\x1bb",
    "a/b*c",
    "a\\b",
    "a/b|c",
    'a/b"c',
    "a/b?c",
    "a" * 101 + "/b",
    "a/" + "b" * 256,
    "git\x00lab:a/b",
    "a" * 65 + ":a/b",
    "a.b:a/b",
    "a b:a/b",
)

ENDPOINT_INVALID_VALUES = (
    "",
    "a",
    "a//b",
    "/a/b",
    "a/../b",
    "a/ b",
    "a/b\x00",
    "..:a/b",
)
POST_INVALID_VALUES = tuple(
    value for value in ENDPOINT_INVALID_VALUES if value.strip())


@pytest.fixture
def seeded_nested_repo():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (NESTED_MANAGED_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=?", (NESTED_MANAGED_KEY,))
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (NESTED_MANAGED_KEY, "imom/public/imom-code", "test-grape", NESTED_BARE))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (NESTED_MANAGED_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=?", (NESTED_MANAGED_KEY,))
        db.commit()


@pytest.fixture
def gitlab_imom_card():
    from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache

    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (json.dumps({"gitlab-imom": CARD}),))
        db.commit()
    invalidate_platform_card_cache()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
        db.commit()
    invalidate_platform_card_cache()


@pytest.mark.parametrize("value", [
    "a/b",
    NESTED_BARE,
    NESTED_PREFIXED,
    "a/b/c/d/e",
    "小组/子组/项目",
    " gitlab:grp/sub/proj ",
    "GitLab2:grp/sub/proj",
    "1lab:grp/sub/proj",
    "a" * 64 + ":grp/sub/proj",
])
def test_normalize_accepts_nested_namespace(value):
    expected = value.strip()
    assert normalize_a2a_repository(value) == expected


@pytest.mark.parametrize("value", INVALID_VALUES + (None, 123))
def test_normalize_rejects_invalid_values(value):
    with pytest.raises(InvalidRepositoryError) as ei:
        normalize_a2a_repository(value)
    message = str(ei.value)
    assert "at least" in message
    assert "nested namespace allowed" in message


def _post_a2a(repository):
    body = webhook.A2AHandoffBody(agent="coding", payload={
        "repository": repository,
        "account": "alice",
        "issue_number": ISSUE,
        "context": "nested namespace handoff",
    })
    return asyncio.run(webhook.a2a_endpoint(None, body, None))


@pytest.mark.parametrize("repository", POST_INVALID_VALUES)
def test_post_a2a_rejects_invalid_repository(repository):
    with pytest.raises(HTTPException) as ei:
        _post_a2a(repository)
    assert ei.value.status_code == 400
    assert ei.value.detail["reason_code"] == "invalid_repository"
    assert "nested namespace allowed" in ei.value.detail["message"]


@pytest.mark.parametrize("repository,expected_repo_key", [
    (NESTED_PREFIXED, NESTED_PREFIXED),
    (NESTED_BARE, NESTED_MANAGED_KEY),
])
def test_post_a2a_accepts_nested_repository(monkeypatch, seeded_nested_repo,
                                             repository, expected_repo_key):
    seen = {}

    def _authorize(request, repo_key):
        seen["repo_key"] = repo_key
        raise HTTPException(status_code=418, detail={"reached": repo_key})

    monkeypatch.setattr(webhook, "_authorize_a2a", _authorize)
    with pytest.raises(HTTPException) as ei:
        _post_a2a(repository)
    assert ei.value.status_code == 418
    assert seen["repo_key"] == expected_repo_key


@pytest.mark.parametrize("repository", ENDPOINT_INVALID_VALUES)
def test_status_rejects_invalid_repository(repository):
    with pytest.raises(HTTPException) as ei:
        webhook.a2a_status_endpoint(None, repository=repository,
                                    issue_number=ISSUE, user=None)
    assert ei.value.status_code == 400
    assert ei.value.detail["reason_code"] == "invalid_repository"
    assert "nested namespace allowed" in ei.value.detail["message"]


@pytest.mark.parametrize("repository,expected_repo_key", [
    (NESTED_PREFIXED, NESTED_PREFIXED),
    (NESTED_BARE, NESTED_MANAGED_KEY),
])
def test_status_accepts_nested_repository(monkeypatch, seeded_nested_repo,
                                          repository, expected_repo_key):
    seen = {}
    monkeypatch.setattr(webhook, "_authorize_a2a",
                        lambda request, repo_key, _seen=seen: _seen.setdefault("repo_key", repo_key))
    out = webhook.a2a_status_endpoint(None, repository=repository,
                                      issue_number=ISSUE, user=None)
    assert out["found"] is False
    assert out["repository"] == repository.strip()
    assert seen["repo_key"] == expected_repo_key


@pytest.mark.parametrize("repository", ENDPOINT_INVALID_VALUES)
def test_base_sha_resolve_rejects_invalid_repository(repository):
    body = webhook.A2ABaseShaResolveBody(repository=repository, issue_number=ISSUE)
    with pytest.raises(HTTPException) as ei:
        webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)
    assert ei.value.status_code == 400
    assert ei.value.detail["reason_code"] == "invalid_repository"
    assert "nested namespace allowed" in ei.value.detail["message"]


@pytest.mark.parametrize("repository,expected_repo_key", [
    (NESTED_PREFIXED, NESTED_PREFIXED),
    (NESTED_BARE, NESTED_MANAGED_KEY),
])
def test_base_sha_resolve_accepts_nested_repository(monkeypatch, seeded_nested_repo,
                                                    repository, expected_repo_key):
    from src.domains.runtime.engine import a2a_sha_authority

    monkeypatch.setattr(webhook, "_authorize_a2a", lambda request, repo_key: None)
    monkeypatch.setattr(webhook, "_a2a_base_sha_latest_event",
                        lambda *a, **k: {})
    monkeypatch.setattr(
        a2a_sha_authority, "resolve_target_base_sha",
        lambda *a, **k: {"target_base_sha": "a" * 40,
                         "target_base_ref": "weekly-mys",
                         "target_base_sha_source": "api:branch_tip",
                         "target_base_sha_at": "",
                         "target_base_sha_error": "",
                         "target_base_sha_unresolved": False})
    body = webhook.A2ABaseShaResolveBody(
        repository=repository, issue_number=ISSUE, target_branch="weekly-mys")
    out = webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)
    assert out["ok"] is True
    assert out["repository"] == repository.strip()
    assert out["repo_key"] == expected_repo_key


@pytest.mark.parametrize("repository", ("", "   ", "a"))
def test_mutate_event_rejects_repository_without_slash(repository):
    body = webhook.A2ASupersedeBody(repository=repository, issue_number=ISSUE,
                                   agent="coding", seq=1)
    with pytest.raises(HTTPException) as ei:
        webhook._a2a_mutate_event(None, None, body, "cancel")
    assert ei.value.status_code == 400
    assert ei.value.detail["reason_code"] == "invalid_repository"


def test_mutate_event_accepts_nested_repository(monkeypatch, seeded_nested_repo):
    monkeypatch.setattr(webhook, "_authorize_a2a", lambda request, repo_key: None)
    body = webhook.A2ASupersedeBody(repository=NESTED_BARE,
                                   issue_number=ISSUE, agent="coding", seq=1)
    with pytest.raises(HTTPException) as ei:
        webhook._a2a_mutate_event(None, None, body, "cancel")
    assert ei.value.status_code == 404
    assert ei.value.detail["reason_code"] == "event_not_found"


def test_a2a_identity_prefers_explicit_account_and_clamps_namespace_owner(gitlab_imom_card):
    from src.domains.runtime.routes.issues import _a2a_identity

    assert _a2a_identity("gitlab:grp/sub/proj", {"username": "alice"}) == \
        ("grp/sub/proj", "alice")
    assert _a2a_identity("gitlab:grp/sub/proj", None) == \
        ("grp/sub/proj", "grp")
    assert _a2a_identity("gitcode:owner/repo", None) == ("owner/repo", "owner")
    assert _a2a_identity(NESTED_PREFIXED, None) == \
        (NESTED_BARE, "imom")
    assert _a2a_identity(NESTED_PREFIXED, {"username": "alice"}) == \
        (NESTED_BARE, "alice")


def test_account_from_repo_key_clamps_nested_owner(gitlab_imom_card):
    from src.kernel.repo_key import account_from_repo_key

    assert account_from_repo_key(NESTED_PREFIXED) == "imom"
    assert account_from_repo_key("gitlab:grp/sub/proj") == "grp"
    assert account_from_repo_key("gitcode:owner/repo") == "owner"


def test_handoff_issue_dispatches_nested_namespace_identity(monkeypatch,
                                                            gitlab_imom_card):
    from src.api import session_store
    from src.domains.mgmt import pipeline_config as pipeline_config_mod
    from src.domains.runtime import issues_center as issues_center_mod
    from src.domains.runtime.routes import issues as issues_mod

    captured = {}

    async def _fake_endpoint(request, body, user):
        captured["agent"] = body.agent
        captured["payload"] = dict(body.payload)
        return {"status": "ok", "seq": 1}

    monkeypatch.setattr(issues_mod, "_load_issue_repo_scene",
                        lambda iid: (NESTED_PREFIXED, 8032, "source-scene"))
    monkeypatch.setattr(issues_mod, "check_repo_write_access",
                        lambda *a, **k: None)
    monkeypatch.setattr(issues_center_mod, "get_handoff_targets",
                        lambda *a, **k: {"targets": [{"id": "target-scene"}]})
    monkeypatch.setattr(session_store, "get_carried_context", lambda *a, **k: {})
    monkeypatch.setattr(pipeline_config_mod, "get_pipeline_config",
                        lambda *a, **k: {})
    monkeypatch.setattr(webhook, "a2a_endpoint", _fake_endpoint)

    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='issue-handoff:8032'")
        db.commit()
    try:
        res = asyncio.run(issues_mod.handoff_issue(
            8032, issues_mod.IssueHandoffBody(target_scene_id="target-scene"),
            {"id": 1, "username": "", "auth_type": "jwt"}))
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM meta WHERE key='issue-handoff:8032'")
            db.commit()

    assert res["status"] == "ok"
    assert captured["agent"] == "vod"
    assert captured["payload"]["repository"] == NESTED_BARE
    assert captured["payload"]["account"] == "imom"


def test_release_sre_dispatch_uses_single_segment_account(monkeypatch, gitlab_imom_card):
    from src.domains.runtime import issues_center as issues_center_mod

    captured = {}

    async def _fake_endpoint(request, body, user):
        captured["payload"] = dict(body.payload)
        return {"status": "ok", "seq": 9}

    monkeypatch.setattr(webhook, "a2a_endpoint", _fake_endpoint)
    seq = issues_center_mod._dispatch_release_sre(
        NESTED_PREFIXED, 8032, 8033, "a" * 40, "staging", "evidence", approved_by=1)
    assert seq == 9
    assert captured["payload"]["account"] == "imom"


def test_next_hop_uses_single_segment_account(monkeypatch, gitlab_imom_card):
    from src.api import session_store
    from src.domains.mgmt import pipeline_config as pipeline_config_mod
    from src.domains.runtime.engine import service as engine_service
    from src.domains.runtime.routes import tasks as tasks_mod

    captured = {}

    def _fake_create(dispatch_task, hop, scene_id, transition, **kwargs):
        captured["account"] = dispatch_task.get("account")
        captured["hop"] = hop
        return 7

    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **k: ("scene-1",))
    monkeypatch.setattr(pipeline_config_mod, "get_pipeline_transition",
                        lambda *a, **k: {"next_role": "qa", "handoff": "a2a"})
    monkeypatch.setattr(engine_service, "_create_auto_advance_a2a", _fake_create)
    out = tasks_mod._dispatch_next_hop(
        {"repo_key": NESTED_PREFIXED, "issue_id": "#8032", "agent_type": "coding"}, "qa")
    assert out["ok"] is True
    assert captured == {"account": "imom", "hop": "qa"}


def test_a2a_redo_uses_single_segment_account(monkeypatch, gitlab_imom_card):
    from src.domains.mgmt import public
    from src.domains.runtime.routes import events as events_mod
    from src.api import deps

    captured = {}

    async def _fake_endpoint(request, body, user):
        captured["payload"] = dict(body.payload)
        return {"status": "ok"}

    monkeypatch.setattr(events_mod, "_load_event", lambda seq: {
        "status": "completed", "issue_id": "#8032", "repo_key": NESTED_PREFIXED,
        "actor": "", "agent_type": "coding"})
    monkeypatch.setattr(deps, "check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(public, "get_meta_value", lambda *a, **k: "")
    monkeypatch.setattr(public, "set_meta_value", lambda *a, **k: None)
    monkeypatch.setattr(webhook, "a2a_endpoint", _fake_endpoint)
    out = asyncio.run(events_mod.a2a_redo_event(
        1, events_mod.A2ARedoBody(agent="qa"),
        {"id": 1, "username": "tester", "auth_type": "jwt"}))
    assert out["status"] == "ok"
    assert captured["payload"]["account"] == "imom"

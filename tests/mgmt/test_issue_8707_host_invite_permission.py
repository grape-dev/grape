import pytest


def test_invite_permission_dialects_and_thresholds():
    from src.domains.mgmt.user import repo_manager as rm

    assert rm.invite_permission_for("gitee") == "admin"
    assert rm.invite_permission_for("gitee", "Organization") == "admin"
    assert rm.invite_permission_for("gitlab") == "maintainer"
    assert rm.invite_permission_for("github", "Organization") == "maintain"
    assert rm.invite_permission_for("github", "User") == "push"
    with pytest.raises(ValueError):
        rm.invite_permission_for("github")
    with pytest.raises(ValueError):
        rm.invite_permission_for("github", "")
    assert rm._BOT_MAINTAINER_ACCESS_LEVEL == 40
    assert rm.maintainer_roles_for("github", "User") == ("admin", "write", "push")
    assert rm.maintainer_roles_for("github", "Organization") == ("admin", "maintain")
    assert rm.maintainer_roles_for("github", "") == ("admin", "maintain")
    assert rm.maintainer_roles_for("gitee", "") == ("admin", "maintain", "maintainer")
    assert rm.maintainer_roles_for("gitlab", "") == ("admin", "maintain", "maintainer")
    assert rm.maintainer_roles_for("gitcode", "") == ("admin", "maintain", "maintainer")
    from src.domains.runtime.public import get_platform_card as _get_card
    _gh = _get_card("github")
    assert _gh is not None
    assert _gh.invite_permission_by_owner_type == {
        "User": "push", "Organization": "maintain"}
    assert _gh.maintainer_roles_by_owner_type == {
        "User": ("admin", "write", "push"),
        "Organization": ("admin", "maintain"),
    }
    from src.domains.runtime.public import normalize_owner_type as _norm
    assert _norm("org") == "Organization"
    assert _norm("USER") == "User"
    assert _norm("Team") == ""
    assert rm.normalize_owner_type("organization") == "Organization"


def test_maintainer_roles_unknown_owner_type_fail_closed(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm
    from src.domains.runtime import public as _runtime_public

    class _Card:
        name = "Custom"
        maintainer_roles = ("admin", "maintain")
        maintainer_roles_by_owner_type = {"User": ("write", "push")}

    monkeypatch.setattr(_runtime_public, "get_platform_card",
                        lambda _provider: _Card())
    assert rm.maintainer_roles_for("custom", "User") == ("write", "push")
    assert rm.maintainer_roles_for("custom", "Team") == ()


def test_github_maintainer_check_is_owner_type_aware(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    monkeypatch.setattr(rm, "get_github_repo_permissions",
                        lambda *a, **k: {"push": True, "admin": False,
                                         "maintain": False})
    # 个人仓：push/write 是正常维护门槛
    assert rm._gh_bot_is_maintainer("BOT", "alice", "personal",
                                    owner_type="User") is True
    # 组织仓：push 不算维护者，仍要求 admin/maintain
    assert rm._gh_bot_is_maintainer("BOT", "acme", "demo",
                                    owner_type="Organization") is False
    assert rm._gh_bot_is_maintainer("BOT", "acme", "demo") is False
    monkeypatch.setattr(rm, "get_github_repo_permissions",
                        lambda *a, **k: {"push": True, "triage": True,
                                         "admin": False, "maintain": False})
    assert rm._gh_bot_is_maintainer("BOT", "alice", "personal",
                                    owner_type="User") is True
    # 仅 triage/read 不算维护者
    monkeypatch.setattr(rm, "get_github_repo_permissions",
                        lambda *a, **k: {"triage": True, "pull": True,
                                         "push": False, "admin": False,
                                         "maintain": False})
    assert rm._gh_bot_is_maintainer("BOT", "alice", "personal",
                                    owner_type="User") is False
    monkeypatch.setattr(rm, "get_github_repo_permissions",
                        lambda *a, **k: {"maintain": True})
    assert rm._gh_bot_is_maintainer("BOT", "acme", "demo",
                                    owner_type="Organization") is True


def test_gitcode_permission_mapping_unchanged(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    assert rm._PERMISSION_TO_GITCODE.get("maintainer") == "admin"
    seen = []
    monkeypatch.setattr(
        rm, "_req",
        lambda method, url, token="", body=None, with_headers=False:
        seen.append(body) or {})
    ok, err = rm.add_collaborator("OWNER", "acme", "demo", "bot", "maintainer")
    assert ok and err == ""
    assert seen[-1] == {"permission": "admin"}


def _run_ensure(monkeypatch, provider, owner_type, perms, add_result,
                accept_pending=False):
    from src.domains.mgmt.user import repo_manager as rm

    calls = {"add": [], "accept_pending": []}
    perm_iter = iter(perms)

    def _perm(*_a, **_k):
        item = next(perm_iter, perms[-1])
        if isinstance(item, Exception):
            raise item
        return item

    def _add(*a, **_k):
        calls["add"].append(a)
        return add_result

    def _accept_pending(*_a, **_k):
        calls["accept_pending"].append(_a)
        return accept_pending

    monkeypatch.setattr(rm, "vcs_user_permission", _perm)
    monkeypatch.setattr(rm, "get_collaborator_funcs", lambda _p: (_add, None))
    monkeypatch.setattr(rm, "accept_invite_for_repo", _accept_pending)
    out = rm._ensure_bot_maintainer_impl(
        provider, "acme", "demo", "BOT", "bot", "OWNER",
        accept_fn=lambda *_a, **_k: True, owner_type=owner_type)
    return out, calls


@pytest.mark.parametrize("provider,owner_type,permission", [
    ("github", "User", "push"),
    ("github", "Organization", "maintain"),
    ("gitee", "", "admin"),
    ("gitlab", "", "maintainer"),
    ("gitcode", "", "admin"),
])
def test_ensure_bot_maintainer_dispatches_permission(
        monkeypatch, provider, owner_type, permission):
    out, calls = _run_ensure(
        monkeypatch, provider, owner_type,
        perms=[{"is_maintainer": False, "access_level": 0},
               {"is_maintainer": True, "access_level": 50}],
        add_result=(True, ""))
    assert out["ok"] is True
    assert calls["add"][0][4] == permission


def test_github_unknown_owner_type_is_retryable_not_silent_maintain(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    monkeypatch.setattr(
        rm, "get_github_repo_owner_type_status",
        lambda *_a, **_k: {"ok": False, "owner_type": "", "status": 503,
                           "error": "owner_type_probe_failed:UpstreamAPIError"})
    out, calls = _run_ensure(
        monkeypatch, "github", "",
        perms=[{"is_maintainer": False, "access_level": 0}],
        add_result=(True, ""))
    assert out["ok"] is False
    assert out["reason"] == "owner_type_unavailable"
    assert out["retryable"] is True
    assert out["upstream_status"] == 503
    assert calls["add"] == []


def test_existing_maintainer_returns_early_without_invite(monkeypatch):
    out, calls = _run_ensure(
        monkeypatch, "github", "User",
        perms=[{"is_maintainer": True, "role": "admin", "access_level": 0}],
        add_result=(True, ""))
    assert out["ok"] is True
    assert calls["add"] == []


def test_github_personal_write_permission_meets_maintainer_gate(monkeypatch):
    """个人仓邀请后复核得到角色 write（不是 Admin/Maintainer），也必须判定已满足门槛。"""
    out, calls = _run_ensure(
        monkeypatch, "github", "User",
        perms=[{"is_maintainer": False, "role": "", "access_level": 0},
               {"is_maintainer": False, "role": "write", "access_level": 0}],
        add_result=(True, ""))
    assert out["ok"] is True
    assert out["bot_status"] == "ok"
    assert calls["add"][0][4] == "push"


def test_github_org_write_permission_does_not_meet_maintainer_gate(monkeypatch):
    """组织仓复核只有 write 时不能放宽门槛，必须仍判权限不足。"""
    out, calls = _run_ensure(
        monkeypatch, "github", "Organization",
        perms=[{"is_maintainer": False, "role": "", "access_level": 0},
               {"is_maintainer": False, "role": "", "access_level": 0},
               {"is_maintainer": False, "role": "write", "access_level": 0},
               {"is_maintainer": False, "role": "write", "access_level": 0}],
        add_result=(True, ""))
    assert out["ok"] is False
    assert out["reason"] == "insufficient_permission"
    assert calls["add"][0][4] == "maintain"


def test_github_personal_invite_failure_propagates_upstream_reason(monkeypatch):
    out, calls = _run_ensure(
        monkeypatch, "github", "User",
        perms=[{"is_maintainer": False, "access_level": 0}],
        add_result=(False,
                    "Validation Failed: Cannot assign bot permission of push (HTTP 422)"),
        accept_pending=False)
    assert out["ok"] is False
    assert out["reason"] == "invite_invalid"
    assert out["upstream_status"] == 422
    assert "422" in out["detail"]
    assert calls["add"][0][4] == "push"


def test_gitlab_conflict_is_classified_with_upstream_detail(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm
    import src.domains.mgmt.vcs as vcs

    assert rm._classify_invite_failure(
        409, "POST /projects/acme%2Fdemo/members failed (409): member already exists"
    ) == ("invite_member_conflict", False)
    from src.domains.mgmt.vcs.gitlab import GitLabProvider
    assert GitLabProvider._GL_MAINTAINER == 40

    class _Provider:
        def __init__(self):
            self.last_add_error = ""
            self.last_add_status = 0
        def add_collaborator(self, api_token, owner, repo, username,
                             permission="maintainer"):
            self.last_add_error = (
                "POST /projects/acme%2Fdemo/members failed (409): member already exists")
            self.last_add_status = 409
            return False

    monkeypatch.setattr(vcs, "create_provider", lambda _p: _Provider())
    res = rm.add_gitlab_collaborator(
        "OWNER", "acme", "demo", "bot", "maintainer")
    assert isinstance(res, tuple) and res[0] is False
    assert "409" in res[1]
    assert res[1].status_code == 409


def test_bot_permission_409_includes_upstream_message_and_action(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.user import repo_manager as rm
    from src.domains.mgmt.routes import repos as routes

    monkeypatch.setattr(rm, "ensure_bot_maintainer", lambda *a, **k: {
        "ok": False, "bot_status": "invite_failed",
        "reason": "invite_invalid", "access_level": 0,
        "retryable": False, "upstream_status": 422,
        "detail": ("Validation Failed: Cannot assign bot permission of maintain "
                   "https://api.github.com/repos/acme/demo?access_token=SECRET"),
    })
    with pytest.raises(HTTPException) as ei:
        routes._ensure_bot_identity_for_hosting(
            "github:acme/demo", "acme", "demo", "BOT", "bot", "OWNER", "github")
    detail = ei.value.detail
    assert ei.value.status_code == 409
    assert detail["error_code"] == "bot_permission_required"
    assert detail["host_status"] == "bot_missing"
    assert detail["reason"] == "invite_invalid"
    assert detail["upstream_status"] == 422
    assert "Cannot assign" in detail["upstream_message"]
    assert "SECRET" not in detail["upstream_message"]
    assert detail["suggested_action"] == "repos.host.reason.invite_invalid"


def test_try_github_bot_collaborator_forwards_owner_type(monkeypatch):
    from src.domains.mgmt.routes import repos as routes
    from src.domains.mgmt.user import repo_manager as rm

    seen = {}

    def _ensure(provider, owner, repo, bot_token, bot_username, owner_token,
                accept_fn=None, owner_type=""):
        seen.update(owner_type=owner_type)
        return {"ok": True, "access_level": 50}

    monkeypatch.setattr(rm, "ensure_bot_maintainer", _ensure)
    out = routes._try_github_bot_collaborator(
        "OWNER", "BOT", "bot", "acme", "demo", owner_type="User")
    assert out["bot_status"] == "ok"
    assert seen["owner_type"] == "User"


def test_repair_path_b_resolves_github_owner_type(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    seen = {}

    def _ensure(provider, owner, repo, bot_token, bot_username, owner_token,
                accept_fn=None, owner_type=""):
        seen["owner_type"] = owner_type
        return {"ok": True, "access_level": 50}

    monkeypatch.setattr(rm, "_dialect_of", lambda _p: "github_web")
    monkeypatch.setattr(rm, "get_github_repo_owner_type_status",
                        lambda _t, _o, _r: {"ok": True, "owner_type": "User",
                                            "status": 200, "error": ""})
    monkeypatch.setattr(rm, "ensure_bot_maintainer", _ensure)
    row = {"repo_owner": "acme", "repo_name": "demo", "host_user_id": "7"}
    out = rm.repair_path_b_repo_identity(
        "github", row, "BOT", "bot", host_token_getter=lambda _u: "OWNER")
    assert out["ok"] is True
    assert seen["owner_type"] == "User"


def test_ensure_bot_identity_for_hosting_forwards_owner_type(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm
    from src.domains.mgmt.routes import repos as routes

    seen = {}

    def _ensure(provider, owner, repo, bot_token, bot_username, owner_token,
                accept_fn=None, owner_type=""):
        seen["owner_type"] = owner_type
        return {"ok": True, "access_level": 50}

    monkeypatch.setattr(rm, "ensure_bot_maintainer", _ensure)
    monkeypatch.setattr(routes, "_persist_repo_bot_binding",
                        lambda *a, **k: True)
    out = routes._ensure_bot_identity_for_hosting(
        "github:acme/demo", "acme", "demo", "BOT", "bot", "OWNER", "github",
        owner_type="User")
    assert out["identity"] == "bot"
    assert seen["owner_type"] == "User"


def test_github_adapter_preserves_403_and_never_treats_it_as_success(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    def _deny(*_a, **_k):
        raise rm.UpstreamAPIError(
            "PUT", "https://api.github.com/repos/acme/demo/collaborators/bot",
            403, '{"message":"Resource not accessible by integration"}', provider="GitHub")

    monkeypatch.setattr(rm, "_github_req", _deny)
    res = rm.add_github_collaborator("OWNER", "acme", "demo", "bot", "admin")
    assert isinstance(res, tuple) and res[0] is False
    assert "403" in res[1] and "Resource not accessible" in res[1]


def test_gitee_adapter_returns_upstream_error_detail(monkeypatch):
    from src.domains.mgmt.vcs import gitee as gitee_mod
    import src.domains.mgmt.vcs as vcs

    class _VCSHTTPError(RuntimeError):
        status_code = 403

    def _fail(_method, _path, _token, _data=None, form=False):
        raise _VCSHTTPError("PUT /repos/acme/demo/collaborators/bot failed (403): forbidden")

    prov = gitee_mod.GiteeProvider()
    monkeypatch.setattr(prov, "_http", _fail)
    monkeypatch.setattr(vcs, "create_provider", lambda _p: prov)
    ok, detail = prov.add_collaborator("OWNER", "acme", "demo", "bot", "admin")
    assert ok is False
    assert "403" in detail and "forbidden" in detail
    assert "403" in prov.last_add_error and "forbidden" in prov.last_add_error

    from src.domains.mgmt.user import repo_manager as rm
    assert prov.last_add_status == 403
    res = rm.add_gitee_collaborator("OWNER", "acme", "demo", "bot", "admin")
    assert isinstance(res, tuple) and res[0] is False
    assert "403" in res[1]
    assert res[1].status_code == 403


def test_gitlab_conflict_upgrades_member_via_put(monkeypatch):
    from src.domains.mgmt.vcs.gitlab import GitLabProvider

    class _Err(RuntimeError):
        status_code = 409

    calls = []

    def _http(method, path, token, data=None, form=False):
        calls.append((method, path, data))
        if method == "GET":
            return [{"id": 42}]
        if method == "POST":
            raise _Err("POST /projects/acme%2Fdemo/members failed (409): member exists")
        if method == "PUT":
            return {}
        raise AssertionError((method, path))

    prov = GitLabProvider()
    monkeypatch.setattr(prov, "_http", _http)
    ok, detail = prov.add_collaborator("OWNER", "acme", "demo", "bot", "maintainer")
    assert ok is True and detail == ""
    assert prov.last_add_error == ""
    assert ("PUT", "/projects/acme%2Fdemo/members/42", {"access_level": 40}) in calls


def test_user_not_found_is_invite_invalid_not_repo_not_found():
    from src.domains.mgmt.user import repo_manager as rm

    assert rm._invite_http_status("user not found: bot") == 0
    assert rm._classify_invite_failure(0, "user not found: bot") == ("invite_invalid", False)


def test_invite_failure_detail_carries_structured_status():
    from src.domains.mgmt.user import repo_manager as rm

    detail = rm.InviteFailureDetail("opaque upstream failure without keywords", status_code=503)
    status = rm._invite_http_status(detail)
    assert status == 503
    assert rm._classify_invite_failure(status, str(detail)) == ("invite_upstream_error", True)


def test_gitee_and_gitlab_adapters_unify_ok_detail_contract(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm
    import src.domains.mgmt.vcs as vcs

    class _OkProvider:
        last_add_error = ""
        last_add_status = 0

        def add_collaborator(self, api_token, owner, repo, username,
                             permission="maintainer"):
            return True, ""

    monkeypatch.setattr(vcs, "create_provider", lambda _p: _OkProvider())
    assert rm.add_gitee_collaborator("OWNER", "acme", "demo", "bot", "admin") == (True, "")
    assert rm.add_gitlab_collaborator("OWNER", "acme", "demo", "bot", "maintainer") == (True, "")
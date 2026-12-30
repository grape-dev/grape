
import json

from fastapi import APIRouter, FastAPI

from src.api.authz_global import derive


def test_derive_repo_route():
    assert derive("/api/git-repo/developer_ch/grape-auth/issues/9/close", "POST") == (
        "repo.issue.close", "repo")
    assert derive("/api/repos/acme/web/pulls/1/merge", "PUT") == (
        "repo.pull_request.merge", "repo")


def test_derive_org_route():
    assert derive("/api/orgs/7e92/members/9/roles", "POST") == ("org.member.create", "org")


def test_derive_platform_route():
    assert derive("/api/scenes/9/apply", "POST") == ("repo.scene.apply", "repo")
    assert derive("/health", "GET") is None


def _middleware_app() -> FastAPI:
    router = APIRouter()

    @router.get("/orgs/{org_id}/members")
    def _members(org_id: str):
        return {"org_id": org_id}

    app = FastAPI()
    app.include_router(router, prefix="/api")
    return app


def test_install_middleware_shadow_enforce_unavailable(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("GRAPE_AUTHZ_GLOBAL", "shadow")
    allowlist = tmp_path / "allowlist.json"
    allowlist.write_text(json.dumps({"modules": [
        {"module": "org.member", "reason": "先 shadow 观察", "review_on": "2027-03-31"}
    ]}), encoding="utf-8")
    monkeypatch.setenv("GRAPE_AUTHZ_SHADOW_ALLOWLIST", str(allowlist))

    from fastapi.testclient import TestClient

    from src.api import authz_global, authz_pep, deps

    monkeypatch.setattr(deps, "get_current_user_or_api_key_or_admin",
                        lambda request: {"id": "u2", "auth_type": "jwt"})
    verdict: dict = {"check": lambda **_: {"allow": False, "reason": "TIER_INSUFFICIENT"}}
    monkeypatch.setattr(authz_pep, "check", lambda **kw: verdict["check"](**kw))

    app = _middleware_app()
    authz_global.install(app)
    with TestClient(app) as client:
        with caplog.at_level("WARNING"):
            shadow = client.get("/api/orgs/org-1/members")
        assert shadow.status_code == 200
        assert "[AUTHZ_GLOBAL] shadow deny" in caplog.text

        monkeypatch.setenv("GRAPE_AUTHZ_ENFORCE_MODULES", "org.member")
        denied = client.get("/api/orgs/org-1/members")
        assert denied.status_code == 403
        assert denied.json()["detail"] == {
            "code": 403, "error_code": "PERMISSION_DENIED",
            "capability": "org.member.read", "scope": "org:org-1",
            "reason": "TIER_INSUFFICIENT",
        }

        def _unavailable(**_):
            raise authz_pep.AuthzUnavailable("pdp down")

        verdict["check"] = _unavailable
        unavailable = client.get("/api/orgs/org-1/members")
        assert unavailable.status_code == 503
        assert unavailable.json()["detail"]["error_code"] == "AUTHZ_UNAVAILABLE"


def _repo_middleware_app() -> FastAPI:
    router = APIRouter()

    @router.get("/issues/{owner}/{repo}")
    def _issues(owner: str, repo: str):
        from src.api.authz_context import current_capability
        return {"owner": owner, "repo": repo, "capability": current_capability.get()}

    app = FastAPI()
    app.include_router(router, prefix="/api")
    return app


def test_api_key_repo_policy_follows_configured_mode(monkeypatch, caplog):
    from fastapi.testclient import TestClient
    from src.api import authz_global, authz_pep, authz_pep_guard, deps

    monkeypatch.setattr(authz_pep_guard, "resolve_scope",
                        lambda owner, repo: f"org:{owner}/repo:{repo}")
    user = {"id": "key-owner", "auth_type": "api_key", "username": "ci"}
    monkeypatch.setattr(deps, "get_current_user_or_api_key_or_admin", lambda request: user)
    calls: list[dict] = []
    verdict = {"allow": True, "reason": "OK"}

    def _check(**kw):
        calls.append(kw)
        return dict(verdict)

    monkeypatch.setattr(authz_pep, "check", _check)
    app = _repo_middleware_app()
    authz_global.install(app)
    with TestClient(app) as client:
        monkeypatch.setenv("GRAPE_AUTHZ_GLOBAL", "off")
        r = client.get("/api/issues/acme/web")
        assert r.status_code == 200
        assert r.json()["capability"] == "repo.issue.read"
        assert calls == []

        monkeypatch.setenv("GRAPE_AUTHZ_GLOBAL", "shadow")
        verdict.update({"allow": False, "reason": "NO_GRANT"})
        with caplog.at_level("WARNING"):
            shadow = client.get("/api/issues/acme/web")
        assert shadow.status_code == 200
        assert len(calls) == 1
        assert "shadow deny subject=key:key-owner" in caplog.text
        assert "cap=repo.issue.read" in caplog.text

        monkeypatch.setenv("GRAPE_AUTHZ_GLOBAL", "enforce")
        denied = client.get("/api/issues/acme/web")
        assert denied.status_code == 403
        assert denied.json()["detail"]["error_code"] == "PERMISSION_DENIED"

        def _unavailable(**kw):
            raise authz_pep.AuthzUnavailable("pdp down")

        monkeypatch.setattr(authz_pep, "check", _unavailable)
        unavailable = client.get("/api/issues/acme/web")
        assert unavailable.status_code == 503
        assert unavailable.json()["detail"]["error_code"] == "AUTHZ_UNAVAILABLE"



def test_repo_scope_resolves_from_query_repo_param(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api import authz_global, authz_pep, authz_pep_guard, deps

    router = APIRouter()

    @router.get("/scenes/with-pipeline")
    def _scenes_with_pipeline(repo: str = ""):
        from src.api.authz_context import current_capability
        return {"repo": repo, "capability": current_capability.get()}

    app = FastAPI()
    app.include_router(router, prefix="/api")
    monkeypatch.setenv("GRAPE_AUTHZ_GLOBAL", "enforce")
    monkeypatch.setattr(
        authz_pep_guard, "resolve_scope",
        lambda owner, repo: f"org:test-org/repo:{repo}"
        if (owner, repo) == ("changhui922", "hello-blog") else "",
    )
    user = {"id": "u1", "auth_type": "jwt"}
    monkeypatch.setattr(deps, "get_current_user_or_api_key_or_admin",
                        lambda request: user)
    calls: list[dict] = []

    def _check(**kw):
        calls.append(kw)
        return {"allow": True, "reason": "OK"}

    monkeypatch.setattr(authz_pep, "check", _check)
    authz_global.install(app)
    with TestClient(app) as client:
        r = client.get(
            "/api/scenes/with-pipeline?repo=changhui922%2Fhello-blog&page=1&page_size=20"
        )
        assert r.status_code == 200
        assert r.json()["capability"] == "repo.scene.read"
        assert calls[-1]["scope"] == "org:test-org/repo:hello-blog"
        assert calls[-1]["capability"] == "repo.scene.read"

        user.update({"auth_type": "api_key", "username": "ci"})
        r2 = client.get(
            "/api/scenes/with-pipeline?repo=gitcode:changhui922/hello-blog"
        )
        assert r2.status_code == 200
        assert calls[-1]["subject"] == "key:u1"
        assert calls[-1]["scope"] == "org:test-org/repo:hello-blog"


def test_api_key_non_repo_scopes_go_through_pdp_and_strict_write(monkeypatch, caplog):
    from fastapi.testclient import TestClient
    from src.api import authz_global, authz_pep, deps

    router = APIRouter()

    @router.get("/orgs/{org_id}/members")
    def _list(org_id: str):
        return {"org_id": org_id}

    @router.post("/orgs/{org_id}/members")
    def _add(org_id: str):
        return {"org_id": org_id, "added": True}

    app = FastAPI()
    app.include_router(router, prefix="/api")

    user = {"id": "key-owner", "auth_type": "api_key", "username": "ci"}
    monkeypatch.setattr(deps, "get_current_user_or_api_key_or_admin", lambda request: user)
    calls: list[dict] = []

    def _deny(**kw):
        calls.append(kw)
        return {"allow": False, "reason": "NO_GRANT"}

    monkeypatch.setattr(authz_pep, "check", _deny)
    authz_global.install(app)
    with TestClient(app) as client:
        monkeypatch.setenv("GRAPE_AUTHZ_GLOBAL", "shadow")
        with caplog.at_level("WARNING"):
            r = client.get("/api/orgs/org-1/members")
        assert r.status_code == 200
        assert len(calls) == 1 and calls[0]["scope"] == "org:org-1"
        assert calls[0]["capability"] == "org.member.read"
        assert "shadow deny subject=key:key-owner" in caplog.text

        w = client.post("/api/orgs/org-1/members")
        assert w.status_code == 200
        assert len(calls) == 2
        assert "shadow api key write forbidden" in caplog.text

        monkeypatch.setenv("GRAPE_AUTHZ_GLOBAL", "enforce")
        denied = client.get("/api/orgs/org-1/members")
        assert denied.status_code == 403
        assert denied.json()["detail"]["error_code"] == "PERMISSION_DENIED"
        wdenied = client.post("/api/orgs/org-1/members")
        assert wdenied.status_code == 403
        assert wdenied.json()["detail"]["error_code"] == "API_KEY_WRITE_FORBIDDEN"

        monkeypatch.setenv("GRAPE_AUTHZ_GLOBAL", "shadow")
        monkeypatch.setenv("GRAPE_AUTHZ_FAIL_CLOSED_WRITES", "org.member")
        strict_w = client.post("/api/orgs/org-1/members")
        assert strict_w.status_code == 403
        assert strict_w.json()["detail"]["error_code"] == "API_KEY_WRITE_FORBIDDEN"
        strict_r = client.get("/api/orgs/org-1/members")
        assert strict_r.status_code == 200


def test_runtime_settings_routes_are_pep_guarded(monkeypatch):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    from src.api import authz_global, authz_pep, deps

    router = APIRouter()

    @router.get("/settings/agent-runtimes")
    def _list_runtimes():
        return {"ok": True}

    @router.get("/settings/agent-runtimes/{rid}/tags")
    def _tags(rid: int):
        return {"ok": True}

    @router.get("/settings/backend-agents")
    def _backends():
        return {"ok": True}

    @router.post("/settings/agent-runtimes/refresh")
    def _refresh():
        return {"ok": True}

    app = FastAPI()
    app.include_router(router, prefix="/api")
    monkeypatch.setenv("GRAPE_AUTHZ_GLOBAL", "enforce")
    user = {"id": "u1", "username": "ci", "auth_type": "api_key", "api_token_id": "k1"}
    monkeypatch.setattr(deps, "get_current_user_or_api_key_or_admin", lambda request: user)
    calls = []

    def _check(**kw):
        calls.append(kw)
        return {"allow": False, "reason": "NO_GRANT"}

    monkeypatch.setattr(authz_pep, "check", _check)
    authz_global.install(app)
    with TestClient(app) as client:
        for method, path, capability in (
            ("GET", "/api/settings/agent-runtimes", "self.runtime.read"),
            ("GET", "/api/settings/agent-runtimes/7/tags", "self.runtime.read"),
            ("GET", "/api/settings/backend-agents", "self.runtime.read"),
            ("POST", "/api/settings/agent-runtimes/refresh", "self.runtime.write"),
        ):
            r = client.request(method, path)
            assert r.status_code == 403, (path, r.text)
            detail = r.json()["detail"]
            assert detail["capability"] == capability
            assert detail["scope"] == "self:u1"
    assert [c["capability"] for c in calls] == [
        "self.runtime.read",
        "self.runtime.read",
        "self.runtime.read",
        "self.runtime.write",
    ]
